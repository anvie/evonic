"""Exercise the real ingestion paths with tiny, offline HTTP streams."""
import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image

from backend.channels import attachment_protection as protection
from backend.channels.discord import DiscordChannel
from backend.channels.telegram import _ingest_non_photo_attachment, _ingest_photo
from backend.channels.whatsapp import WhatsAppChannel
from models.db import db


AGENT = 'attachment-protection'
TG = 'https://api.telegram.org/file/example/voice.ogg'
DC = 'https://cdn.discordapp.com/attachments/123/456/file'


class TinyStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read_count = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def channels(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.create_agent({'id': AGENT, 'name': 'Files', 'attachments_enabled': True, 'vision_enabled': True})
    streams = []
    responses = {}
    def serve(request):
        chunks, headers = responses[str(request.url)]
        stream = TinyStream(chunks)
        streams.append(stream)
        return httpx.Response(200, stream=stream, headers=headers)

    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', lambda: httpx.MockTransport(serve))
    config = {'mode': 'open'}
    def create(kind, cls):
        cid = db.create_channel({'type': kind, 'name': kind, 'agent_id': AGENT, 'config': config})
        return cls(cid, AGENT, config)
    return NS(wa=create('whatsapp', WhatsAppChannel), discord=create('discord', DiscordChannel),
              streams=streams, responses=responses)


def discord_file(size=None, mime='application/pdf', url=DC):
    return NS(url=url, filename='sample', size=size, content_type=mime)


def discord_ingest(channels, *files):
    return channels.discord._ingest_attachments(NS(attachments=files), AGENT, 'session', 'user',
                                                channels.discord.channel_id, db)


def telegram(size=None, mime='application/pdf', caption='Keep me'):
    doc = NS(file_id='123', file_size=size, file_name='test', mime_type=mime)
    msg = NS(document=doc, photo=[], caption=caption, reply_text=AsyncMock())
    ctx = NS(bot=NS(get_file=AsyncMock(return_value=NS(file_path=TG, file_size=size))))
    return msg, ctx


def telegram_ingest(msg, ctx, photo=False):
    fn = _ingest_photo if photo else _ingest_non_photo_attachment
    return fn(msg, ctx, AGENT, 'session', 'user', 'tg', db)


def test_migration_is_idempotent_and_keeps_new_settings():
    db.set_setting('whatsapp_media_document_mb', '3')
    db.set_setting('whatsapp_media_retention_days', '15')
    db.set_setting('attachment_document_mb', '7')
    db._init_tables()
    limits = protection.media_limits(db)
    assert limits['attachment_document_mb'] == 7
    assert limits['attachment_retention_days'] == 15
    assert limits['attachment_message_mb'] == 40
    db.set_setting('attachment_retention_days', '4')
    db._init_tables()
    assert protection.media_limits(db)['attachment_retention_days'] == 4


@pytest.mark.parametrize('enabled', [True, False])
def test_vision_rejects_declared_oversize_before_lookup_or_read(channels, enabled):
    db.update_agent(AGENT, {'attachments_enabled': enabled, 'vision_enabled': True})
    msg, ctx = telegram(1_000_000_000, 'image/png')
    assert asyncio.run(telegram_ingest(msg, ctx, True)) == (None, None)
    ctx.bot.get_file.assert_not_awaited()
    assert asyncio.run(discord_ingest(channels, discord_file(1_000_000_000, 'image/png'))) == (None, [])
    assert channels.streams == []


@pytest.mark.parametrize('channel', ['discord', 'telegram'])
def test_vision_and_persistence_share_one_stream(channels, channel):
    buf = BytesIO()
    Image.new('RGB', (2, 2)).save(buf, 'PNG')
    data = buf.getvalue()
    channels.responses[DC if channel == 'discord' else TG] = ([data], {})
    if channel == 'discord':
        url, lines = asyncio.run(discord_ingest(channels, discord_file(len(data), 'image/png')))
        assert len(lines) == 1
    else:
        url, line = asyncio.run(telegram_ingest(*telegram(len(data), 'image/png'), photo=True))
        assert line and '[Attached:' in line
    assert url.startswith('data:image/jpeg;base64,')
    assert len(channels.streams) == 1 and channels.streams[0].closed
    row, = db.list_session_attachments('session', AGENT)
    assert row['channel_type'] == channel
    assert row['size_bytes'] == len(data)
    assert Path(row['file_path']).read_bytes() == data


@pytest.mark.parametrize('size,headers,reads', [
    (None, {}, 2), (1, {}, 1), (None, {'Content-Length': '1'}, 1),
    (None, {'Content-Length': '1000000000'}, 0),
])
def test_stream_closes_immediately_on_overflow(channels, size, headers, reads):
    channels.responses[DC] = ([b'abc', b'de', b'f'], headers)
    budget = protection.MessageBudget(protection.media_limits(db))
    with pytest.raises(protection.AttachmentSkipped):
        asyncio.run(protection.stream_file(DC, 'discord', 4, size, budget))
    stream, = channels.streams
    assert stream.closed and stream.read_count == reads


def test_telegram_animation_uses_video_limit_even_with_document(channels):
    db.set_setting('attachment_video_mb', '1')
    msg, ctx = telegram(protection.MIB + 1, 'video/mp4')
    msg.animation = msg.document
    assert asyncio.run(telegram_ingest(msg, ctx)) == (None, False)
    ctx.bot.get_file.assert_not_awaited()


def test_stale_bridge_slot_expires_without_releasing_active_bot(monkeypatch):
    slots = protection.DownloadSlots()
    limits = {'attachment_global_concurrency': 2, 'attachment_concurrency': 1}
    clock = NS(monotonic=Mock(return_value=0))
    monkeypatch.setattr(protection, 'time', clock)
    assert slots.acquire('whatsapp', limits, bridge=True)
    assert slots.acquire('telegram', limits)
    assert not slots.acquire('discord', limits)
    clock.monotonic.return_value = 181
    assert slots.acquire('discord', limits)
    assert not slots.acquire('whatsapp', limits, bridge=True)


def test_mismatch_or_failed_storage_never_leaves_a_file(channels, monkeypatch):
    channels.responses[TG] = ([b'abcd'], {})
    assert asyncio.run(telegram_ingest(*telegram(1))) == (None, False)
    channels.responses[DC] = ([b'abcd'], {})
    monkeypatch.setattr(db, 'save_attachment', Mock(side_effect=OSError('insert failed')))
    assert asyncio.run(discord_ingest(channels, discord_file(4))) == (None, [])
    db.save_attachment.assert_called_once()
    assert not [p for p in Path('data').rglob('*') if p.is_file()]


def test_discord_budget_uses_actual_bytes_and_skips_oversized_files(channels, monkeypatch):
    # Reduce only the unit used to calculate the per-message budget.
    monkeypatch.setattr(protection, 'MIB', 1)
    db.set_setting('attachment_message_mb', '6')
    channels.responses[DC] = ([b'ab', b'c'], {})
    _, lines = asyncio.run(discord_ingest(channels, discord_file(), discord_file(4),
                                          discord_file(3), discord_file(1)))
    assert len(lines) == len(channels.streams) == 2
    assert db.attachment_usage_bytes(AGENT) == 6


def test_oversize_files_keep_text_and_never_reach_download(channels, monkeypatch):
    from backend.agent_runtime import agent_runtime
    msg, ctx = telegram(1_000_000_000)
    assert asyncio.run(telegram_ingest(msg, ctx)) == (None, False)
    ctx.bot.get_file.assert_not_awaited()
    msg.reply_text.assert_not_awaited()

    handler = Mock(return_value={'buffered': True})
    monkeypatch.setattr(agent_runtime, 'handle_message', handler)
    message = NS(id=1, author=NS(id=42, name='Tester'), channel=NS(), content=msg.caption,
                 attachments=[discord_file(1_000_000_000, 'video/mp4')])
    asyncio.run(channels.discord._handle_message(message, True))
    assert handler.call_args.args[2] == msg.caption
    assert channels.streams == []


def test_all_three_channels_share_remaining_quota(channels):
    db.set_setting('attachment_quota_mb', '1')
    db.save_attachment(AGENT, 'old', 'test', 'unused', size_bytes=protection.MIB - 6)
    channels.responses[DC] = ([b'a', b'b'], {})
    channels.responses[TG] = ([b'cd'], {})
    assert channels.wa._save_audio_attachment('session', 'user', b'ef', 'audio/ogg')
    assert asyncio.run(discord_ingest(channels, discord_file()))[1]
    assert asyncio.run(telegram_ingest(*telegram()))[0]
    assert db.attachment_usage_bytes(AGENT) == protection.MIB
    assert not channels.wa._save_audio_attachment('session', 'user', b'0', 'audio/ogg')
    assert asyncio.run(discord_ingest(channels, discord_file())) == (None, [])
    msg, ctx = telegram()
    assert asyncio.run(telegram_ingest(msg, ctx)) == (None, False)
    ctx.bot.get_file.assert_not_awaited()
    assert len(channels.streams) == 2


def test_space_reserve_stops_telegram_and_discord_before_transfer(channels, monkeypatch):
    monkeypatch.setattr(protection.shutil, 'disk_usage', lambda path: NS(free=2048 * protection.MIB))
    msg, ctx = telegram(1)
    assert asyncio.run(telegram_ingest(msg, ctx)) == (None, False)
    ctx.bot.get_file.assert_not_awaited()
    assert asyncio.run(discord_ingest(channels, discord_file(1))) == (None, [])
    assert not channels.streams


def test_whatsapp_slots_and_python_downloads_share_one_pool(channels, monkeypatch):
    from app import app
    from backend.channels.registry import channel_manager
    wa = channels.wa
    monkeypatch.setattr(channel_manager, 'get_channel_instance', lambda cid: wa)
    db.set_setting('attachment_concurrency', '1')
    db.set_setting('attachment_global_concurrency', '2')
    client = app.test_client()
    endpoint = f'/api/channels/whatsapp-bridge/{wa.channel_id}/callback'
    headers = {'Authorization': 'Bearer ' + wa._callback_secret}
    reserve = {'event': 'media_preflight', 'reserve': True, 'kind': 'document',
               'from': '111', 'jid': '111@s.whatsapp.net'}
    def post(body):
        return client.post(endpoint, headers=headers, json=body).get_json()

    async def run():
        limits = protection.media_limits(db)
        async with protection.downloads.hold('telegram', limits):
            assert not protection.downloads.acquire('telegram', limits)
            token = post(reserve)['slot']
            try:
                assert post(reserve)['busy']
                assert not protection.downloads.acquire('discord', limits)
                protection.downloads.release('unrelated', token)
                assert not protection.downloads.acquire('discord', limits)
            finally:
                assert post({'event': 'media_release', 'slot': token})['ok']
            async with protection.downloads.hold('discord', limits):
                assert post(reserve)['busy']
    asyncio.run(run())
