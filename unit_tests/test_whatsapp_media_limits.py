"""Bounded WhatsApp intake. All byte payloads here are tiny fixtures."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import app
from backend.channels.whatsapp import WhatsAppChannel, _decode_media_bytes
from backend.channels.attachment_protection import MEDIA_LIMITS, MIB, media_limits
from backend.channels.whatsapp_shared import SharedWhatsAppChannel
from models.db import db


AGENT = 'wa-limit-test'
CHECK = {'event': 'media_preflight', 'kind': 'document', 'from': '111', 'jid': '111@s.whatsapp.net'}


@pytest.fixture
def client():
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
    return client


@pytest.fixture
def channel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.create_agent({'id': AGENT, 'name': 'Support', 'attachments_enabled': True})
    config = {'mode': 'restricted', 'allowed_users': ['111', '222']}
    cid = db.create_channel({'type': 'whatsapp', 'agent_id': AGENT, 'name': 'Support', 'config': config})
    return WhatsAppChannel(cid, AGENT, config)


@pytest.fixture
def shared(channel):
    config = {'mode': 'open', 'routes': {'111': AGENT, '222': AGENT}}
    cid = db.create_channel({'type': 'whatsapp_shared', 'agent_id': None, 'name': 'Shared', 'config': config})
    return SharedWhatsAppChannel(cid, None, config)


def test_settings_defaults_validation_and_rendering(client):
    settings = client.get('/api/settings/general').get_json()
    assert {k: settings[k] for k in MEDIA_LIMITS} == {
        'attachment_document_mb': 20, 'attachment_audio_mb': 20,
        'attachment_video_mb': 20, 'attachment_image_mb': 10,
        'attachment_quota_mb': 1024, 'attachment_reserve_mb': 2048,
        'attachment_retention_days': 7, 'attachment_concurrency': 2,
        'attachment_message_mb': 40, 'attachment_global_concurrency': 4,
    }
    html = client.get('/system').get_data(as_text=True)
    for key in MEDIA_LIMITS:
        assert f'data-setting-key="{key}"' in html

    values = {k: spec.minimum for k, spec in MEDIA_LIMITS.items()}
    result = client.post('/api/settings/batch', json={'settings': values}).get_json()
    assert result['results'] == values
    invalid = {k: spec.maximum + 1 for k, spec in MEDIA_LIMITS.items()}
    invalid.update(attachment_concurrency=True, attachment_audio_mb=1.5,
                   attachment_document_mb=-1, attachment_quota_mb=0)
    result = client.post('/api/settings/batch', json={'settings': invalid}).get_json()
    assert len(result['errors']) == len(values)
    assert media_limits(db) == values
    db.set_setting('attachment_concurrency', 'broken')
    assert media_limits(db)['attachment_concurrency'] == 2


def test_preflight_is_authenticated_and_picks_up_live_settings(channel, monkeypatch):
    from backend.channels.registry import channel_manager
    monkeypatch.setattr(channel_manager, 'get_channel_instance', lambda cid: channel)
    url = f'/api/channels/whatsapp-bridge/{channel.channel_id}/callback'
    client = app.test_client()
    assert client.post(url, json=CHECK).status_code == 401
    headers = {'Authorization': 'Bearer ' + channel._callback_secret}
    assert client.post(url, headers=headers, json=CHECK).get_json() == {
        'max_bytes': 20 * MIB, 'concurrency': 2}
    db.set_setting('attachment_document_mb', '9')
    db.set_setting('attachment_concurrency', '1')
    assert client.post(url, headers=headers, json=CHECK).get_json() == {
        'max_bytes': 9 * MIB, 'concurrency': 1}
    db.update_agent(AGENT, {'attachment_max_size_mb': 3})
    assert channel.media_preflight(CHECK)['max_bytes'] == 3 * MIB
    db.update_agent(AGENT, {'attachments_enabled': False, 'vision_enabled': True})
    assert channel.media_preflight(CHECK)['max_bytes'] == 0
    assert channel.media_preflight({**CHECK, 'kind': 'image'})['max_bytes'] == 3 * MIB


def test_preflight_does_not_pair_or_capture_unknown_senders(channel, shared):
    group = {**CHECK, 'is_group': True, 'jid': '222@g.us'}
    for ch in (channel, shared):
        assert ch.media_preflight(group)['max_bytes'] == 0
        assert ch.media_preflight({**group, 'quoted_is_bot': True})['max_bytes'] > 0
        assert ch.media_preflight({**group, 'bot_mentioned': True, 'jid': '333@g.us'})['max_bytes'] == 0
        assert ch.media_preflight({**CHECK, 'from': '999', 'jid': '999@lid'})['max_bytes'] == 0
        cfg = db.get_channel(ch.channel_id)['config']
        db.update_channel(ch.channel_id, {'config': {**cfg, 'group_require_mention_or_reply': False}})
        assert ch.media_preflight(group)['max_bytes'] > 0
    assert db.get_pending_approvals(channel.channel_id) == []
    assert db.get_inbox(shared.channel_id) == []
    assert shared.media_preflight({**CHECK, 'from': '999', 'jid': '999@lid',
                                   'alt_sender': '111'})['max_bytes'] > 0
    db.update_agent(AGENT, {'dm_only': True})
    for ch in (channel, shared):
        assert ch.media_preflight(group)['max_bytes'] == 0


def test_concurrent_channels_share_agent_quota(channel, shared):
    # Account for existing files using metadata only. Exactly four bytes remain.
    db.set_setting('attachment_quota_mb', '1')
    db.save_attachment(AGENT, 'older', 'x', 'unused', channel_type='telegram', size_bytes=MIB - 4)
    assert shared.media_preflight(CHECK)['max_bytes'] == 4

    def write(ch):
        try:
            return ch._save_document_attachment('s', '111', b'data', 'text/plain', 'x.txt', AGENT)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, [channel, shared]))
    assert sum(bool(result) for result in results) == 1
    assert db.attachment_usage_bytes(AGENT) == MIB
    assert channel.media_preflight(CHECK)['max_bytes'] == 0
    assert len(list(Path('data').rglob('*.txt'))) == 1


def test_reserve_rechecked_at_write_for_all_media(channel, monkeypatch):
    import backend.channels.attachment_protection as limits
    db.set_setting('attachment_reserve_mb', '128')
    usage = SimpleNamespace(free=128 * MIB + 4)
    monkeypatch.setattr(limits.shutil, 'disk_usage', lambda _: usage)
    assert channel.media_preflight(CHECK)['max_bytes'] == 4
    usage.free -= 1
    assert not channel._save_image_attachment('s', '111', b'data', 'image/png')
    assert not channel._save_audio_attachment('s', '111', b'data', 'audio/ogg')
    assert not channel._save_document_attachment('s', '111', b'data', 'video/mp4', 'x.mp4', file_type='video')
    assert not channel._save_document_attachment('s', '111', b'data', 'text/plain', 'x.txt')
    assert db.attachment_usage_bytes(AGENT) == 0
    assert not list(Path('data').rglob('*.*'))


def test_write_failure_removes_untracked_file(channel, monkeypatch):
    monkeypatch.setattr(db, 'save_attachment', Mock(side_effect=OSError('write failed')))
    assert not channel._save_audio_attachment('s', '111', b'data', 'audio/ogg')
    assert not list(Path('data').rglob('*.ogg'))


def test_decode_limits_before_and_after_base64(monkeypatch):
    assert _decode_media_bytes({'base64': 'YWJj'}, 3) == b'abc'
    assert _decode_media_bytes({'base64': 'YWJj'}, 2) is None
    decode = Mock(side_effect=AssertionError('must reject before decoding'))
    monkeypatch.setattr('backend.channels.whatsapp.base64.b64decode', decode)
    assert _decode_media_bytes({'base64': 'YWJjYWJj'}, 3) is None
    decode.assert_not_called()


def test_rejected_media_delivers_caption_once(channel, monkeypatch):
    from backend.agent_runtime import agent_runtime
    handle = Mock(return_value={'buffered': True})
    monkeypatch.setattr(agent_runtime, 'handle_message', handle)
    channel.handle_callback({'from': '111', 'jid': CHECK['jid'], 'text': 'Keep this caption',
                             'media_download_failed': ['document'], 'document_download_failed': True})
    handle.assert_called_once()
    assert handle.call_args.args[2] == 'Keep this caption'
    assert 'attachment_info' not in handle.call_args.kwargs['metadata']
    assert db.attachment_usage_bytes(AGENT) == 0


@pytest.mark.parametrize('days,age,remaining', [
    (2, 4, ['web']), (14, 9, ['discord', 'telegram', 'whatsapp', 'whatsapp_shared'])
])
def test_nightly_retention_only_applies_to_managed_channels(channel, days, age, remaining):
    from backend.scheduler import Scheduler
    db.set_setting('attachment_retention_days', str(days))
    kinds = ('whatsapp', 'whatsapp_shared', 'telegram', 'discord', 'web')
    for kind in kinds:
        Path(kind).write_bytes(b'abc')
        db.save_attachment(AGENT, 'old', kind, kind, channel_type=kind, size_bytes=3)
    with db._connect() as conn:
        conn.execute("UPDATE attachments SET created_at = datetime('now', ?)", (f'-{age} days',))
    Scheduler()._cleanup_expired_attachments()
    assert sorted(row['channel_type'] for row in db.list_session_attachments('old', AGENT)) == remaining
    assert sorted(kind for kind in kinds if Path(kind).is_file()) == remaining
