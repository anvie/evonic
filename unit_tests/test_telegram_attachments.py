"""Tests for the Telegram channel attachment-ingestion path.

These tests call the production ingestion helpers without spinning up the full
python-telegram-bot Application.
"""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.channels.telegram import (
    _detect_non_photo_attachment,
    _ingest_non_photo_attachment,
    _human_size,
    _ingest_photo,
    _sanitize_filename,
    _TG_FILE_TYPE_DEFAULT_MIME,
)
from models.db import db


def _set_agent_vision(agent_id: str, enabled: int = 1) -> None:
    """Flip the agent's vision_enabled flag directly in SQLite."""
    with db._connect() as conn:
        conn.execute(
            "UPDATE agents SET vision_enabled = ? WHERE id = ?",
            (enabled, agent_id),
        )


def _make_jpeg_bytes(size=(4, 4), color=(255, 0, 0)) -> bytes:
    """Produce a tiny but valid JPEG payload PIL can decode."""
    from io import BytesIO
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


def _msg_with_photo(file_id='tg_photo_1', file_size=2048):
    photo_size = SimpleNamespace(file_id=file_id, file_size=file_size)
    return SimpleNamespace(
        document=None, audio=None, voice=None, video=None,
        video_note=None, animation=None, sticker=None,
        photo=[photo_size],
    )


def _make_agent(agent_id='tg_agent', enabled=1, max_mb=20):
    db.create_agent({
        'id': agent_id, 'name': agent_id, 'system_prompt': '',
    })
    model_id = f'model_for_{agent_id}'
    db.create_model({
        'id': model_id, 'name': model_id, 'type': 'openai',
        'provider': 'openai', 'model_name': model_id,
    })
    with db._connect() as conn:
        conn.execute(
            "UPDATE agents SET attachments_enabled=?, attachment_max_size_mb=?, "
            "model_id=? WHERE id=?",
            (enabled, max_mb, model_id, agent_id),
        )
    return agent_id


def _msg_with_document(file_name='invoice.pdf', mime_type='application/pdf',
                       file_size=1024, file_id='tg_doc_1'):
    doc = SimpleNamespace(
        file_id=file_id, file_name=file_name,
        mime_type=mime_type, file_size=file_size,
    )
    return SimpleNamespace(
        document=doc, audio=None, voice=None, video=None,
        video_note=None, animation=None, sticker=None, photo=[],
    )


def _msg_with_voice(file_size=2048, file_id='tg_voice_1'):
    voice = SimpleNamespace(
        file_id=file_id, file_name=None, mime_type=None, file_size=file_size,
    )
    return SimpleNamespace(
        document=None, audio=None, voice=voice, video=None,
        video_note=None, animation=None, sticker=None, photo=[],
    )


# ---------------------------------------------------------------------------
# Helper-level tests
# ---------------------------------------------------------------------------

def test_sanitize_filename_strips_unsafe():
    # forward slashes are replaced; dots are preserved (allowed char).
    assert _sanitize_filename("../../etc/passwd") == ".._.._etc_passwd"
    assert _sanitize_filename("hello world.pdf") == "hello_world.pdf"
    assert _sanitize_filename("") == 'file'
    # non-ASCII letters are replaced with '_'
    assert _sanitize_filename("ünicode.txt").startswith('_')


def test_sanitize_filename_caps_length():
    name = 'x' * 500 + '.pdf'
    assert len(_sanitize_filename(name)) == 120


def test_human_size_formats():
    assert _human_size(0) == '0B'
    assert _human_size(None) == '0B'
    assert _human_size(-1) == '0B'
    assert _human_size(500) == '500B'
    assert _human_size(2048) == '2.0KB'
    assert _human_size(5 * 1024 * 1024) == '5.0MB'


def test_telegram_default_mime_keys_match_candidates():
    """The default-mime dict must only contain keys reachable via
    `_detect_non_photo_attachment`'s candidate list. In particular, 'photo'
    must not be present — photos have a dedicated branch."""
    non_photo_candidates = {
        'document', 'audio', 'voice', 'video', 'video_note',
        'animation', 'sticker',
    }
    assert 'photo' not in _TG_FILE_TYPE_DEFAULT_MIME
    assert set(_TG_FILE_TYPE_DEFAULT_MIME.keys()).issubset(non_photo_candidates)


def test_detect_non_photo_attachment_document():
    msg = _msg_with_document()
    result = _detect_non_photo_attachment(msg)
    assert result is not None
    file_id, name, mime, size, ftype = result
    assert file_id == 'tg_doc_1'
    assert name == 'invoice.pdf'
    assert mime == 'application/pdf'
    assert size == 1024
    assert ftype == 'document'


def test_detect_non_photo_attachment_voice_uses_mime_fallback():
    msg = _msg_with_voice()
    result = _detect_non_photo_attachment(msg)
    assert result is not None
    file_id, name, mime, size, ftype = result
    assert ftype == 'voice'
    assert mime == 'audio/ogg'  # fallback when Telegram leaves mime None
    assert name == 'voice.ogg'  # synthesized name


def test_detect_non_photo_attachment_none_for_text_only():
    msg = SimpleNamespace(document=None, audio=None, voice=None, video=None,
                          video_note=None, animation=None, sticker=None, photo=[])
    assert _detect_non_photo_attachment(msg) is None


# ---------------------------------------------------------------------------
# Handler-branch behaviour (DB + filesystem + reply path)
# ---------------------------------------------------------------------------

def _make_context_bot(body: bytes = b'PDF-DATA'):
    tg_file = SimpleNamespace(file_size=len(body), file_path='https://api.telegram.org/file/test')
    return SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)), body=body)


async def _run_attachment_branch(message, agent_id, session_id, user_id,
                                 channel_id, context, text=''):
    message.reply_text = AsyncMock()
    message.caption = text
    with patch('backend.channels.attachment_protection.stream_file', return_value=context.body):
        line, rejected = await _ingest_non_photo_attachment(
            message, context, agent_id, session_id, user_id, channel_id, db)
    replies = [call.args[0] for call in message.reply_text.await_args_list]
    if rejected:
        return {'rejected': True, 'replies': replies}
    rows = db.list_session_attachments(session_id, agent_id)
    return {'accepted': bool(line), 'attachment_id': rows[0]['id'],
            'target_path': rows[0]['file_path'], 'text': line + '\n' + text}


def _aio_run(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


def test_handler_branch_accepts_document(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_doc_ok', enabled=1, max_mb=5)
    msg = _msg_with_document(file_size=4)
    ctx = _make_context_bot(b'BODY')
    out = _aio_run(_run_attachment_branch(
        msg, agent_id='tg_doc_ok', session_id='s1',
        user_id='42', channel_id='tg_ch', context=ctx, text='hello',
    ))
    assert out.get('accepted') is True
    assert out['text'].startswith('[Attached: invoice.pdf')
    assert out['text'].endswith('hello')
    assert os.path.isfile(out['target_path'])
    row = db.get_attachment(out['attachment_id'])
    assert row is not None
    assert row['mime_type'] == 'application/pdf'
    ctx.bot.get_file.assert_awaited_once()


def test_handler_branch_rejects_when_disabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_doc_off', enabled=0)
    msg = _msg_with_document()
    ctx = _make_context_bot()
    out = _aio_run(_run_attachment_branch(
        msg, agent_id='tg_doc_off', session_id='s1',
        user_id='1', channel_id='tg', context=ctx, text='',
    ))
    assert out.get('rejected') is True
    assert any('not enabled' in r for r in out['replies'])
    ctx.bot.get_file.assert_not_awaited()
    # No attachment row should be persisted.
    assert db.list_session_attachments('s1', 'tg_doc_off') == []


def test_handler_branch_rejects_oversize(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_doc_big', enabled=1, max_mb=1)
    msg = _msg_with_document(file_size=5 * 1024 * 1024)
    ctx = _make_context_bot()
    out = _aio_run(_run_attachment_branch(
        msg, agent_id='tg_doc_big', session_id='s1',
        user_id='1', channel_id='tg', context=ctx, text='',
    ))
    assert out.get('rejected') is True
    assert any('File too large' in r for r in out['replies'])
    ctx.bot.get_file.assert_not_awaited()
    assert db.list_session_attachments('s1', 'tg_doc_big') == []


def test_handler_branch_rejects_when_disabled_alt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_doc_nosup', enabled=0)
    msg = _msg_with_document()
    ctx = _make_context_bot()
    out = _aio_run(_run_attachment_branch(
        msg, agent_id='tg_doc_nosup', session_id='s1',
        user_id='1', channel_id='tg', context=ctx, text='',
    ))
    assert out.get('rejected') is True
    ctx.bot.get_file.assert_not_awaited()


# ---------------------------------------------------------------------------
# Photo dual-handling: single `[Attached: …]` emission contract
# ---------------------------------------------------------------------------


def _make_photo_context(body, monkeypatch):
    monkeypatch.setattr('backend.channels.attachment_protection.stream_file', AsyncMock(return_value=body))
    return _make_context_bot(body)


def test_photo_with_vision_and_attachments_emits_single_attached_line(
        tmp_path, monkeypatch):
    """Photo + vision_enabled + attachments_enabled must produce
    exactly one `[Attached:` substring when the handler composes the final
    text — never two (the old dual-handling bug)."""
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_photo_dual', enabled=1, max_mb=5)
    _set_agent_vision('tg_photo_dual', 1)
    body = _make_jpeg_bytes()
    msg = _msg_with_photo(file_size=len(body))
    ctx = _make_photo_context(body, monkeypatch)

    image_url, info_line = _aio_run(_ingest_photo(
        msg, ctx, agent_id='tg_photo_dual', session_id='sP',
        user_id='42', channel_id='tg_ch', db=db,
    ))
    # Vision branch produced an `image_url` AND attachment branch produced
    # exactly one info_line.
    assert image_url is not None
    assert image_url.startswith('data:image/jpeg;base64,')
    assert info_line is not None
    assert info_line.count('[Attached:') == 1

    # When the handler composes the final text, the result must contain the
    # `[Attached:` substring exactly once — never twice.
    composed_text = info_line + "\ncaption text"
    assert composed_text.count('[Attached:') == 1
    assert composed_text.endswith('caption text')
    # An attachment row was persisted.
    rows = db.list_session_attachments('sP', 'tg_photo_dual')
    assert len(rows) == 1
    assert rows[0]['file_type'] == 'photo'


def test_photo_with_vision_only_emits_no_attached_line(tmp_path, monkeypatch):
    """Regression guard: photo + vision_enabled + attachments DISABLED must
    produce an `image_url` but zero `[Attached:` lines (the old block would
    accidentally synthesize an extra one)."""
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_photo_vision_only', enabled=0)
    _set_agent_vision('tg_photo_vision_only', 1)
    body = _make_jpeg_bytes()
    msg = _msg_with_photo(file_size=len(body))
    ctx = _make_photo_context(body, monkeypatch)

    image_url, info_line = _aio_run(_ingest_photo(
        msg, ctx, agent_id='tg_photo_vision_only', session_id='sV',
        user_id='1', channel_id='tg_ch', db=db,
    ))
    assert image_url is not None
    # Crucial: no `info_line` when attachments are disabled.
    assert info_line is None
    # Composed text would carry exactly zero `[Attached:` substrings.
    composed_text = (info_line or '') + 'caption'
    assert '[Attached:' not in composed_text
    # And nothing was persisted to the attachments table.
    assert db.list_session_attachments('sV', 'tg_photo_vision_only') == []


def test_photo_with_attachments_only_emits_single_attached_line(
        tmp_path, monkeypatch):
    """Photo + vision DISABLED + attachments enabled must persist the photo
    via the fallback download path and emit exactly one `[Attached:` line."""
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_photo_att_only', enabled=1, max_mb=5)
    _set_agent_vision('tg_photo_att_only', 0)
    body = _make_jpeg_bytes()
    msg = _msg_with_photo(file_size=len(body))
    ctx = _make_photo_context(body, monkeypatch)

    image_url, info_line = _aio_run(_ingest_photo(
        msg, ctx, agent_id='tg_photo_att_only', session_id='sA',
        user_id='1', channel_id='tg_ch', db=db,
    ))
    # No vision conversion happened, but the attachment row was written.
    assert image_url is None
    assert info_line is not None
    assert info_line.count('[Attached:') == 1
    rows = db.list_session_attachments('sA', 'tg_photo_att_only')
    assert len(rows) == 1


def test_ingest_photo_short_circuits_for_text_only_message(monkeypatch, tmp_path):
    """`_ingest_photo` must be a no-op when the message has neither photo nor
    image-document — the handler still calls it unconditionally in the new
    linear pipeline, and we lock in `(None, None)` as the contract."""
    monkeypatch.chdir(tmp_path)
    _make_agent('tg_text_only', enabled=1)
    _set_agent_vision('tg_text_only', 1)
    text_only_msg = SimpleNamespace(
        document=None, audio=None, voice=None, video=None,
        video_note=None, animation=None, sticker=None, photo=[],
    )
    ctx = _make_photo_context(b'', monkeypatch)

    image_url, info_line = _aio_run(_ingest_photo(
        text_only_msg, ctx, agent_id='tg_text_only', session_id='sT',
        user_id='1', channel_id='tg_ch', db=db,
    ))
    assert image_url is None
    assert info_line is None
    # No download or save happened.
    ctx.bot.get_file.assert_not_awaited()
