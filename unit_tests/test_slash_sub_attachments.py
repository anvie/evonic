"""Task #939 — slash commands sent together with attachments, and /sub forwarding."""

import os
from unittest import mock

import pytest

from backend import slash_commands as sc
from backend.slash_commands import (
    CommandContext,
    command_registry,
    execute_command,
    leading_attachment_marker_ids,
    parse_command,
    strip_leading_attachment_markers,
)
from models.db import db


def _marker(aid=42, name='shot.png', mime='image/png', path='data/attachments/a/s/1_shot.png'):
    return f"[Attached: {name} ({mime}, 51.2 KB) id={aid} path={path}]"


# ---------------------------------------------------------------- parsing

def test_marker_prefixed_sub_is_parsed():
    assert parse_command(_marker() + "\n\n/sub analyse this") == ("sub", "analyse this")


def test_marker_single_newline_is_parsed():
    # Telegram joins the marker and caption with a single newline.
    assert parse_command(_marker() + "\n/sub analyse this") == ("sub", "analyse this")


def test_two_stacked_markers_are_parsed():
    text = _marker(1) + "\n" + _marker(2) + "\n\n/sub two images"
    assert parse_command(text) == ("sub", "two images")
    assert leading_attachment_marker_ids(text) == [1, 2]


def test_audio_hint_line_is_skipped():
    text = (_marker(mime='audio/ogg') + "\nUse the `transcribe_audio` tool to listen to this audio."
            "\n/sub transcribe")
    assert parse_command(text) == ("sub", "transcribe")


def test_colon_sub_syntax_unchanged_by_marker():
    assert parse_command(_marker() + "\n\n/panel:build foo") == ("panel", "build foo")


def test_args_never_contain_marker_text():
    _, args = parse_command(_marker() + "\n\n/sub line1\nline2")
    assert args == "line1\nline2"
    assert "[Attached:" not in args


@pytest.mark.parametrize("text", [
    _marker() + "\n\nhello /sub",
    _marker(),
    _marker() + "\n\nextracted pdf text\n\n/sub x",
    "[Attached: whatever]\n/sub x",
])
def test_marker_without_command_is_plain_chat(text):
    assert parse_command(text) is None
    assert strip_leading_attachment_markers(text) == text
    assert leading_attachment_marker_ids(text) == []


def test_marker_not_at_start_is_untouched():
    text = "hello\n" + _marker() + "\n/sub x"
    assert parse_command(text) is None
    assert strip_leading_attachment_markers(text) == text


def test_plain_command_unchanged():
    assert parse_command("/sub do this") == ("sub", "do this")
    assert parse_command("hello") is None


# ---------------------------------------------------------------- dispatch

@pytest.fixture
def temp_commands():
    names = []

    def register(name, handler):
        command_registry.register(name, handler, "test")
        names.append(name)

    yield register
    for name in names:
        command_registry._commands.pop(name, None)


def test_ctx_handler_receives_attachments(temp_commands):
    seen = {}

    def modern(session_id, agent_id, external_user_id, channel_id, args, ctx=None):
        seen['ctx'] = ctx
        return "ok"

    temp_commands("zz-modern", modern)
    with mock.patch.object(sc, '_command_disabled_for_agent', return_value=False):
        result = execute_command(
            "zz-modern", "a", "s", "ag", "u", "ch",
            attachments=[{'attachment_id': 1}, "junk"], image_url="data:x",
            raw_message="raw",
        )
    assert result == "ok"
    ctx = seen['ctx']
    assert isinstance(ctx, CommandContext)
    assert ctx.attachments == [{'attachment_id': 1}]
    assert ctx.image_url == "data:x"
    assert ctx.raw_message == "raw"
    assert (ctx.session_id, ctx.agent_id, ctx.channel_id) == ("s", "ag", "ch")


def test_legacy_handler_called_with_five_positional_args(temp_commands):
    handler = mock.Mock(return_value="L")

    def legacy(session_id, agent_id, external_user_id, channel_id, args):
        return handler(session_id, agent_id, external_user_id, channel_id, args)

    temp_commands("zz-legacy", legacy)
    with mock.patch.object(sc, '_command_disabled_for_agent', return_value=False):
        assert execute_command("zz-legacy", "a", "s", "ag", "u", "ch",
                               attachments=[{'attachment_id': 1}]) == "L"
    handler.assert_called_once_with("s", "ag", "u", "ch", "a")
    assert command_registry.get("zz-legacy").accepts_context is False


def test_legacy_builtins_do_not_opt_into_context():
    # /sub itself may be wrapped by a plugin guard, so only assert the legacy ones.
    for name in ("clear", "model", "help"):
        assert command_registry.get(name).accepts_context is False


def test_positional_wrapper_still_gets_context(temp_commands):
    seen = {}

    def modern(session_id, agent_id, external_user_id, channel_id, args, ctx=None):
        seen['ctx'] = ctx or sc.current_command_context()
        return "ok"

    def guarded(session_id, agent_id, *rest):  # plugin-style wrapper, drops kwargs
        return modern(session_id, agent_id, *rest)

    temp_commands("zz-wrapped", guarded)
    with mock.patch.object(sc, '_command_disabled_for_agent', return_value=False):
        assert execute_command("zz-wrapped", "a", "s", "ag", "u",
                               attachments=[{'attachment_id': 5}]) == "ok"
    assert seen['ctx'].attachments == [{'attachment_id': 5}]
    assert sc.current_command_context() is None


def test_handler_swapped_after_cache_is_rechecked(temp_commands):
    def modern(session_id, agent_id, external_user_id, channel_id, args, ctx=None):
        return "modern"

    temp_commands("zz-swap", modern)
    cmd = command_registry.get("zz-swap")
    assert cmd.accepts_context is True
    cmd.handler = lambda session_id, agent_id, *rest: "guarded"
    assert cmd.accepts_context is False
    with mock.patch.object(sc, '_command_disabled_for_agent', return_value=False):
        assert execute_command("zz-swap", "", "s", "ag", "u") == "guarded"


# ---------------------------------------------------------------- /sub forwarding

PARENT = 'par_agent'
SUB = 'par_agent_sub_1'
SUB_SESSION = 'sub-session-1'


def _store_parent_attachment(name='shot.png', mime='image/png', body=b'\x89PNG fake',
                             session='s1', agent=PARENT):
    target_dir = os.path.join('data', 'attachments', agent, session)
    os.makedirs(target_dir, exist_ok=True)
    path = os.path.join(target_dir, f"1_{name}")
    with open(path, 'wb') as f:
        f.write(body)
    aid = db.save_attachment(
        agent_id=agent, session_id=session, filename=os.path.basename(path),
        file_path=path, original_filename=name, mime_type=mime,
        file_type='photo' if mime.startswith('image/') else 'document',
        size_bytes=len(body), channel_type='web',
    )
    return aid, path


@pytest.fixture
def sub_env(tmp_path, monkeypatch):
    """Real temp DB + files; sub-agent spawn and notification are mocked."""
    monkeypatch.chdir(tmp_path)
    db.create_agent({'id': PARENT, 'name': PARENT, 'system_prompt': ''})
    import backend.agent_runtime.notifier  # noqa: F401  (make patch targets importable)
    import backend.agent_report_to  # noqa: F401
    from backend.subagent_manager import subagent_manager

    notify = mock.Mock(return_value={'success': True})
    spawn = mock.Mock(return_value=SUB)
    with mock.patch.object(subagent_manager, 'spawn', spawn), \
         mock.patch.object(subagent_manager, 'get', return_value={'id': SUB}), \
         mock.patch('backend.agent_report_to.resolve_report_to_for_subagent_spawn',
                    return_value=(None, None, None)), \
         mock.patch('backend.agent_runtime.notifier.notify_agent', notify), \
         mock.patch.object(db, 'get_agent_skills', return_value=['subagent']), \
         mock.patch.object(db, 'get_or_create_session', return_value=SUB_SESSION), \
         mock.patch.object(sc, '_command_disabled_for_agent', return_value=False):
        yield {'notify': notify, 'spawn': spawn}


def _run_sub(args, raw, attachments=None, image_url=None, session='s1'):
    return execute_command('sub', args, session, PARENT, 'user-1', None,
                           attachments=attachments or [], image_url=image_url,
                           raw_message=raw)


def test_sub_clones_marker_attachment_for_subagent(sub_env):
    aid, path = _store_parent_attachment()
    parent_before = db.get_attachment(aid)
    raw = _marker(aid, path=path) + "\n\n/sub describe it"

    reply = _run_sub("describe it", raw)

    assert "1 attachment forwarded" in reply
    clones = db.list_session_attachments(SUB_SESSION, SUB)
    assert len(clones) == 1
    clone = clones[0]
    assert clone['id'] != aid
    assert clone['file_path'] != path
    assert clone['file_path'].startswith(os.path.join('data', 'attachments', SUB, SUB_SESSION))
    assert os.path.isfile(clone['file_path'])
    # Parent row and file are untouched.
    assert db.get_attachment(aid) == parent_before
    assert os.path.isfile(path)

    kwargs = sub_env['notify'].call_args.kwargs
    assert kwargs['agent_id'] == SUB
    assert kwargs['session_id'] == SUB_SESSION
    assert "describe it" in kwargs['message']
    assert f"id={clone['id']} path=" in kwargs['message']
    infos = kwargs['metadata']['attachment_infos']
    assert [i['attachment_id'] for i in infos] == [clone['id']]


def test_sub_uses_metadata_attachment_info(sub_env):
    aid, path = _store_parent_attachment()
    info = {'attachment_id': aid, 'filename': 'shot.png', 'mime_type': 'image/png',
            'size_bytes': 9, 'file_path': path}
    reply = _run_sub("look", _marker(aid, path=path) + "\n\n/sub look", attachments=[info])
    assert "1 attachment forwarded" in reply
    assert len(db.list_session_attachments(SUB_SESSION, SUB)) == 1


def test_sub_forwards_documents(sub_env):
    aid, path = _store_parent_attachment('doc.pdf', 'application/pdf', b'%PDF-1.4')
    reply = _run_sub("summarise", _marker(aid, 'doc.pdf', 'application/pdf', path) + "\n\n/sub summarise")
    assert "1 attachment forwarded" in reply
    [clone] = db.list_session_attachments(SUB_SESSION, SUB)
    assert clone['mime_type'] == 'application/pdf'


def test_sub_caps_images_at_native_budget(sub_env):
    from backend.agent_runtime.native_images import MAX_IMAGES
    markers = []
    for i in range(MAX_IMAGES + 1):
        aid, path = _store_parent_attachment(f'img{i}.png')
        markers.append(_marker(aid, f'img{i}.png', path=path))
    reply = _run_sub("compare", "\n".join(markers) + "\n\n/sub compare")
    assert f"{MAX_IMAGES} attachments forwarded" in reply
    assert "1 image(s) not forwarded" in reply
    assert len(db.list_session_attachments(SUB_SESSION, SUB)) == MAX_IMAGES


def test_sub_rejects_foreign_attachment_ids(sub_env):
    db.create_agent({'id': 'other_agent', 'name': 'other', 'system_prompt': ''})
    foreign, fpath = _store_parent_attachment(agent='other_agent')
    other_session, opath = _store_parent_attachment('x.png', session='s2')
    raw = _marker(foreign, path=fpath) + "\n" + _marker(other_session, path=opath) + "\n\n/sub steal"
    reply = _run_sub("steal", raw)
    assert "2 attachment(s) not found in this session" in reply
    assert db.list_session_attachments(SUB_SESSION, SUB) == []
    assert 'attachment_infos' not in sub_env['notify'].call_args.kwargs['metadata']


def test_sub_attachment_without_task_does_not_spawn(sub_env):
    aid, path = _store_parent_attachment()
    reply = _run_sub("", _marker(aid, path=path) + "\n\n/sub")
    assert reply.startswith("Usage: /sub <task description>")
    assert "attachment was received" in reply
    sub_env['spawn'].assert_not_called()
    sub_env['notify'].assert_not_called()


def test_sub_without_attachment_is_unchanged(sub_env):
    reply = _run_sub("do this", "/sub do this")
    assert reply == f"Sub-agent spawned: **{SUB}** — task sent."
    kwargs = sub_env['notify'].call_args.kwargs
    assert kwargs['session_id'] is None
    assert 'attachment_infos' not in kwargs['metadata']
    assert kwargs['message'].endswith("--- USER TASK ---\ndo this")
    assert execute_command('sub', '', 's1', PARENT, 'u') == "Usage: /sub <task description>"


def test_sub_requires_subagent_skill(sub_env):
    with mock.patch.object(db, 'get_agent_skills', return_value=[]), \
         mock.patch.object(db, 'get_super_agent', return_value=None):
        reply = _run_sub("x", "/sub x")
    assert "requires the `subagent` skill" in reply
    sub_env['spawn'].assert_not_called()


def test_sub_forwards_attachment_through_positional_wrapper(sub_env):
    cmd = command_registry.get('sub')
    original = cmd.handler
    cmd.handler = lambda session_id, agent_id, *rest: original(session_id, agent_id, *rest)
    try:
        aid, path = _store_parent_attachment()
        reply = _run_sub("x", _marker(aid, path=path) + "\n\n/sub x")
    finally:
        cmd.handler = original
    assert "1 attachment forwarded" in reply
    assert len(db.list_session_attachments(SUB_SESSION, SUB)) == 1


# ---------------------------------------------------------------- access + cleanup

def test_subagent_can_read_clone_but_not_parent(sub_env):
    from backend.tools import read_attachment as ra
    aid, path = _store_parent_attachment('note.txt', 'text/plain', b'hello clone\n')
    _run_sub("read", _marker(aid, 'note.txt', 'text/plain', path) + "\n\n/sub read")
    [clone] = db.list_session_attachments(SUB_SESSION, SUB)

    ok = ra.execute({'id': SUB}, {'attachment_id': clone['id']})
    assert 'result' in ok and 'hello clone' in ok['result']
    denied = ra.execute({'id': SUB}, {'attachment_id': aid})
    assert 'different agent' in denied.get('error', '')


def test_destroy_removes_cloned_attachments_only(sub_env):
    from backend.subagent_manager import SubAgent, subagent_manager
    aid, path = _store_parent_attachment()
    _run_sub("x", _marker(aid, path=path) + "\n\n/sub x")
    [clone] = db.list_session_attachments(SUB_SESSION, SUB)

    with subagent_manager._lock:
        subagent_manager._subagents[SUB] = SubAgent(SUB, PARENT, {'id': SUB, 'parent_id': PARENT})
    assert subagent_manager.destroy(SUB) is True

    assert db.get_attachment(clone['id']) is None
    assert not os.path.exists(clone['file_path'])
    assert db.get_attachment(aid) is not None
    assert os.path.isfile(path)


# ---------------------------------------------------------------- runtime call sites

@pytest.fixture
def runtime_env(monkeypatch):
    from backend.agent_runtime import runtime as ar_runtime
    from backend.agent_runtime.runtime import AgentRuntime

    monkeypatch.setattr(ar_runtime.db, 'get_agent', lambda agent_id: {
        'id': agent_id, 'name': 'Agent A', 'enabled': True, 'message_buffer_seconds': 0})
    monkeypatch.setattr(ar_runtime.db, 'is_user_blocked_by_external_id', lambda uid: False)
    monkeypatch.setattr(ar_runtime.db, 'get_or_create_session',
                        lambda agent_id, uid, channel_id=None, db_agent_id=None: 'web-session')
    monkeypatch.setattr(ar_runtime.db, 'get_session_with_details', lambda sid: {
        'agent_id': 'agent-a', 'external_user_id': 'human', 'channel_id': None})
    monkeypatch.setattr(ar_runtime.db, 'add_chat_message', lambda *a, **k: 1)
    fake_cl = mock.MagicMock()
    monkeypatch.setattr(ar_runtime.chatlog_manager, 'get', lambda agent_id, session_id: fake_cl)
    monkeypatch.setattr(ar_runtime.event_stream, 'emit', mock.Mock())
    execute = mock.Mock(return_value="Sub-agent spawned")
    monkeypatch.setattr(ar_runtime, 'execute_command', execute)

    runtime = AgentRuntime()
    runtime._llm_serializer._concurrency_mgr.is_agent_at_capacity = mock.Mock(return_value=False)
    runtime._put_task = mock.Mock(side_effect=AssertionError("command must not reach the LLM"))
    return runtime, execute


def _upload_meta():
    return {'attachment_info': {'attachment_id': 42, 'filename': 'shot.png',
                                'mime_type': 'image/png', 'size_bytes': 10,
                                'file_path': 'data/attachments/a/s/1_shot.png'}}


def test_handle_message_dispatches_marker_prefixed_sub(runtime_env):
    runtime, execute = runtime_env
    text = _marker() + "\n\n/sub analyse this"
    runtime.handle_message('agent-a', 'human', text, image_url='data:image/png;base64,x',
                           metadata=_upload_meta())
    execute.assert_called_once()
    args, kwargs = execute.call_args
    assert args[:2] == ('sub', 'analyse this')
    assert kwargs['attachments'][0]['attachment_id'] == 42
    assert kwargs['image_url'] == 'data:image/png;base64,x'
    assert kwargs['raw_message'] == text
    runtime._put_task.assert_not_called()


def test_send_as_user_dispatches_marker_prefixed_sub(runtime_env):
    runtime, execute = runtime_env
    text = _marker() + "\n\n/sub analyse this"
    runtime.send_as_user('web-session', text, image_url='data:image/png;base64,x',
                         metadata=_upload_meta())
    execute.assert_called_once()
    args, kwargs = execute.call_args
    assert args[:2] == ('sub', 'analyse this')
    assert kwargs['attachments'][0]['attachment_id'] == 42
    assert kwargs['raw_message'] == text
    runtime._put_task.assert_not_called()
