"""Integration coverage for automatic AgentState task lifecycle enforcement."""

import threading

from unittest.mock import MagicMock, patch

import pytest

from backend.agent_runtime import llm_loop
from backend.agent_state import AgentState


def _tool_response(name, call_id, arguments="{}"):
    return {
        "success": True,
        "response": {"choices": [{"message": {"content": None, "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }]}, "finish_reason": "tool_calls"}]},
        "duration_ms": 1,
    }


def _final_response(content):
    return {
        "success": True,
        "response": {"choices": [{"message": {"content": content, "tool_calls": None},
                                     "finish_reason": "stop"}]},
        "duration_ms": 1,
    }


def _run_loop(state, responses, tool_names, real_exec=None, *, users=None, intermediate=False):
    """Drive run_tool_loop with a fake LLM; returns (result, client)."""
    agent = {
        "id": "task-lifecycle-test-agent",
        "name": "Test",
        "model": None,
        "send_intermediate_responses": intermediate,
        "summarize_threshold": 0,
    }
    context = {"user_id": "user", "channel_id": "channel", "is_super": False,
               "agent_state": state}
    database = MagicMock()
    database.get_setting.side_effect = lambda key, default=None: default or "0"
    database.get_agent_default_model.return_value = None
    database.get_agent_model.return_value = None
    database.get_agent_state.return_value = None
    database.get_agent_fallback_model.return_value = None
    database.get_summary.return_value = None
    registry = MagicMock()
    registry.get_builtin_executor.return_value = lambda name, args: None
    registry.get_real_executor.return_value = (
        real_exec or (lambda name, args: {"result": "ok"}))
    client = MagicMock()
    client.chat_completion.side_effect = responses

    from backend.event_stream import event_stream
    with patch.object(llm_loop, "db", database), \
         patch.object(llm_loop, "tool_registry", registry), \
         patch.object(llm_loop, "LLMClient", return_value=client), \
         patch.object(llm_loop, "llm_client", client), \
         patch.object(event_stream, "emit") as emit:
        result, _, _ = llm_loop.run_tool_loop(
            agent=agent,
            agent_context=context,
            messages=[{"role": "system", "content": "system"},
                      *[{"role": "user", "content": text} for text in (users or ["implement"])]],
            tools=[{"type": "function", "function": {"name": name}}
                   for name in tool_names],
            session_id="task-lifecycle-test-session",
            llm_lock=threading.Lock(),
            stop_event=threading.Event(),
            session_skill_mds={},
            session_skill_tools={},
            llm_log_path=None,
        )
    client.emitted = emit.call_args_list
    client.database = database
    return result, client


def _reminder_count(client):
    """Count bookkeeping-reminder messages across every LLM request made."""
    seen = set()
    for call in client.chat_completion.call_args_list:
        for i, msg in enumerate(call.kwargs.get("messages", [])):
            if llm_loop._TASK_BOOKKEEPING_REMINDER in str(msg.get("content", "")):
                seen.add(i)
    return len(seen)


def test_successful_mutation_without_explicit_task_update_is_auto_completed():
    """Forgotten bookkeeping triggers one reminder round-trip; when the agent
    still does not reconcile, the conservative auto-complete closes the task."""
    state = AgentState(mode="execute")
    state.update_tasks("set", tasks=["Apply the implementation change"])
    result, client = _run_loop(
        state,
        [
            _tool_response("write_file", "mutation-1"),
            _final_response("Implemented the requested change."),
            _final_response("Implemented the requested change."),
        ],
        ["update_tasks", "write_file"],
    )

    assert result == "Implemented the requested change."
    # Draft answer intercepted once, reminder injected exactly once, no loop.
    assert client.chat_completion.call_count == 3
    assert _reminder_count(client) == 1
    # The agent ignored the reminder — fallback auto-complete still closes it.
    assert state.tasks[0]["status"] == "done"


def test_legacy_stale_active_task_is_demoted_on_turn_start():
    """A pre-lifecycle active task (no in_progress_since) is demoted to pending
    when the session wakes, without being auto-completed."""
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "Old active task", "status": "in_progress"},
    ])
    agent = {
        "id": "task-lifecycle-test-agent",
        "name": "Test",
        "model": None,
        "send_intermediate_responses": False,
        "summarize_threshold": 0,
    }
    context = {"user_id": "user", "channel_id": "channel", "is_super": False,
               "agent_state": state}
    database = MagicMock()
    database.get_setting.side_effect = lambda key, default=None: default or "0"
    database.get_agent_default_model.return_value = None
    database.get_agent_model.return_value = None
    database.get_agent_state.return_value = None
    database.get_agent_fallback_model.return_value = None
    database.get_summary.return_value = None
    registry = MagicMock()
    registry.get_builtin_executor.return_value = lambda name, args: None
    registry.get_real_executor.return_value = lambda name, args: {"result": "ok"}
    client = MagicMock()
    client.chat_completion.side_effect = [
        _final_response("No stale work remains."),
    ]

    from backend.event_stream import event_stream
    emitted = []
    with patch.object(llm_loop, "db", database), \
         patch.object(llm_loop, "tool_registry", registry), \
         patch.object(llm_loop, "LLMClient", return_value=client), \
         patch.object(llm_loop, "llm_client", client), \
         patch.object(event_stream, "emit",
                      side_effect=lambda name, data: emitted.append((name, data))):
        result, _, _ = llm_loop.run_tool_loop(
            agent=agent,
            agent_context=context,
            messages=[{"role": "system", "content": "system"},
                      {"role": "user", "content": "continue"}],
            tools=[],
            session_id="task-lifecycle-test-session",
            llm_lock=threading.Lock(),
            stop_event=threading.Event(),
            session_skill_mds={},
            session_skill_tools={},
            llm_log_path=None,
        )

    assert result == "No stale work remains."
    # Demoted to pending, never auto-completed.
    assert state.tasks[0]["status"] == "pending"
    assert "in_progress_since" not in state.tasks[0]
    # The reconciliation surfaced to the UI as a lifecycle transition.
    transitions = [data for name, data in emitted if name == "tasks:auto_transition"]
    assert transitions and transitions[-1]["task_ids"] == [1]


def test_explicit_task_update_then_successful_mutation_completes_active_task():
    """An explicit update_tasks call must not disable later automatic
    completion of the active task after a successful implementation turn."""
    state = AgentState(mode="execute")
    state.tasks = [{"id": 1, "text": "Apply the implementation change",
                    "status": "in_progress", "in_progress_since": 1.0}]
    agent = {
        "id": "task-lifecycle-test-agent",
        "name": "Test",
        "model": None,
        "send_intermediate_responses": False,
        "summarize_threshold": 0,
    }
    context = {"user_id": "user", "channel_id": "channel", "is_super": False,
               "agent_state": state}
    database = MagicMock()
    database.get_setting.side_effect = lambda key, default=None: default or "0"
    database.get_agent_default_model.return_value = None
    database.get_agent_model.return_value = None
    database.get_agent_state.return_value = None
    database.get_agent_fallback_model.return_value = None
    database.get_summary.return_value = None
    registry = MagicMock()
    registry.get_builtin_executor.return_value = lambda name, args: None
    registry.get_real_executor.return_value = lambda name, args: {"result": "ok"}
    client = MagicMock()
    client.chat_completion.side_effect = [
        _tool_response("update_tasks", "update-1"),
        _tool_response("write_file", "mutation-1"),
        _final_response("Implemented the requested change."),
    ]

    from backend.event_stream import event_stream
    with patch.object(llm_loop, "db", database), \
         patch.object(llm_loop, "tool_registry", registry), \
         patch.object(llm_loop, "LLMClient", return_value=client), \
         patch.object(llm_loop, "llm_client", client), \
         patch.object(event_stream, "emit"):
        result, _, _ = llm_loop.run_tool_loop(
            agent=agent,
            agent_context=context,
            messages=[{"role": "system", "content": "system"},
                      {"role": "user", "content": "implement"}],
            tools=[{"type": "function",
                    "function": {"name": "update_tasks"}},
                   {"type": "function",
                    "function": {"name": "write_file"}}],
            session_id="task-lifecycle-test-session",
            llm_lock=threading.Lock(),
            stop_event=threading.Event(),
            session_skill_mds={},
            session_skill_tools={},
            llm_log_path=None,
        )

    assert result == "Implemented the requested change."
    assert state.tasks[0]["status"] == "done"


def test_reminder_then_explicit_reconcile_suppresses_auto_complete():
    """When the agent reconciles its task list in response to the reminder,
    its explicit statuses are authoritative — no silent auto-complete."""
    import time
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "First change", "status": "in_progress",
         "in_progress_since": time.time()},
        {"id": 2, "text": "Second change", "status": "pending"},
    ])

    def reconcile_exec(name, args):
        if name == "update_tasks":
            state.update_tasks("done", task_id=1)
            state.update_tasks("in_progress", task_id=2)
        return {"result": "ok"}

    result, client = _run_loop(
        state,
        [
            _tool_response("write_file", "mutation-1"),
            _final_response("Finished the first change."),
            _tool_response("update_tasks", "reconcile-1"),
            _final_response("Finished the first change."),
        ],
        ["update_tasks", "write_file"],
        real_exec=reconcile_exec,
    )

    assert result == "Finished the first change."
    assert client.chat_completion.call_count == 4
    assert _reminder_count(client) == 1
    assert state.tasks[0]["status"] == "done"
    # Task #2 was explicitly activated by the agent; the auto-complete
    # fallback must not silently close it with zero work done.
    assert state.tasks[1]["status"] == "in_progress"


def test_no_reminder_when_update_tasks_called_in_earlier_batch():
    """An update_tasks call anywhere in the turn counts as bookkeeping —
    the reminder must not fire on a later batch's final answer."""
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "First change", "status": "pending"},
        {"id": 2, "text": "Second change", "status": "pending"},
    ])
    result, client = _run_loop(
        state,
        [
            _tool_response("update_tasks", "update-1"),
            _tool_response("write_file", "mutation-1"),
            _final_response("Implemented the requested change."),
        ],
        ["update_tasks", "write_file"],
    )

    assert result == "Implemented the requested change."
    assert client.chat_completion.call_count == 3
    assert _reminder_count(client) == 0
    # Automatic transitions stay per-batch (b456105): the mutating batch
    # auto-activated #1 and turn-end auto-complete closed it.
    assert state.tasks[0]["status"] == "done"
    assert state.tasks[1]["status"] == "pending"


def test_no_reminder_for_pure_chat_turn():
    """A turn with no implementation work never triggers the reminder."""
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "Pending work", "status": "pending"},
    ])
    result, client = _run_loop(
        state,
        [_final_response("Here is the answer to your question.")],
        ["update_tasks", "write_file"],
    )

    assert result == "Here is the answer to your question."
    assert client.chat_completion.call_count == 1
    assert _reminder_count(client) == 0
    assert state.tasks[0]["status"] == "pending"


def test_no_reminder_for_read_only_turn():
    """Read-only tool usage is not implementation work — no reminder."""
    import time
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "Ongoing work", "status": "in_progress",
         "in_progress_since": time.time()},
    ])
    result, client = _run_loop(
        state,
        [
            _tool_response("read_file", "read-1"),
            _final_response("The file looks fine."),
        ],
        ["update_tasks", "read_file"],
    )

    assert result == "The file looks fine."
    assert client.chat_completion.call_count == 2
    assert _reminder_count(client) == 0
    assert state.tasks[0]["status"] == "in_progress"


def test_agent_without_update_tasks_tool_is_exempt():
    """Agents whose tool list lacks update_tasks (e.g. kanban suppression)
    must never be reminded to call a tool they do not have."""
    state = AgentState(mode="execute", tasks=[
        {"id": 1, "text": "Board-driven work", "status": "pending"},
    ])
    result, client = _run_loop(
        state,
        [
            _tool_response("write_file", "mutation-1"),
            _final_response("Implemented the requested change."),
        ],
        ["write_file"],
    )

    assert result == "Implemented the requested change."
    assert client.chat_completion.call_count == 2
    assert _reminder_count(client) == 0
    # The conservative auto-complete fallback still applies unchanged.
    assert state.tasks[0]["status"] == "done"


def _nudge_count(client):
    """Count mid-turn progress nudges across every LLM request made."""
    seen = set()
    for call in client.chat_completion.call_args_list:
        for i, msg in enumerate(call.kwargs.get("messages", [])):
            if "You have not updated your task list" in str(msg.get("content", "")):
                seen.add(i)
    return len(seen)


def _reads(n, prefix="read"):
    # Distinct arguments keep the identical-call loop detector quiet.
    return [_tool_response("read_file", f"{prefix}-{i}", f'{{"path": "{prefix}{i}.txt"}}')
            for i in range(n)]


def _open_task_state():
    import time
    return AgentState(mode="execute", tasks=[
        {"id": 1, "text": "Long running work", "status": "in_progress",
         "in_progress_since": time.time()},
    ])


def test_progress_nudge_fires_after_n_batches_without_update():
    result, client = _run_loop(
        _open_task_state(),
        _reads(llm_loop._TASK_PROGRESS_NUDGE_EVERY) + [_final_response("Done reading.")],
        ["update_tasks", "read_file"],
    )

    assert result == "Done reading."
    assert _nudge_count(client) == 1
    last_messages = client.chat_completion.call_args_list[-1].kwargs["messages"]
    nudge = next(m for m in last_messages if "have not updated your task list" in str(m.get("content", "")))
    assert "#1 Long running work" in nudge["content"]


def test_progress_nudge_repeats_while_ignored():
    n = llm_loop._TASK_PROGRESS_NUDGE_EVERY
    _, client = _run_loop(
        _open_task_state(),
        _reads(2 * n) + [_final_response("Done reading.")],
        ["update_tasks", "read_file"],
    )

    assert _nudge_count(client) == 2


def test_progress_nudge_counter_resets_on_update_tasks():
    n = llm_loop._TASK_PROGRESS_NUDGE_EVERY
    _, client = _run_loop(
        _open_task_state(),
        _reads(n - 3) + [_tool_response("update_tasks", "upd")]
        + _reads(n - 1, "late") + [_final_response("Done reading.")],
        ["update_tasks", "read_file"],
    )

    assert _nudge_count(client) == 0


def test_progress_nudge_skipped_without_open_tasks():
    n = llm_loop._TASK_PROGRESS_NUDGE_EVERY
    done = AgentState(mode="execute", tasks=[{"id": 1, "text": "Finished", "status": "done"}])
    _, client = _run_loop(
        done, _reads(n) + [_final_response("ok")], ["update_tasks", "read_file"])
    assert _nudge_count(client) == 0

    _, client = _run_loop(
        AgentState(mode="execute"), _reads(n) + [_final_response("ok")],
        ["update_tasks", "read_file"])
    assert _nudge_count(client) == 0


def test_progress_nudge_skipped_when_update_tasks_unavailable():
    n = llm_loop._TASK_PROGRESS_NUDGE_EVERY
    _, client = _run_loop(
        _open_task_state(), _reads(n) + [_final_response("ok")], ["read_file"])
    assert _nudge_count(client) == 0


_BANNER_USERS = [
    '[Attached: first.jpg (image/jpeg, 32 KB) id=101 path=first.jpg]',
    '[Attached: second.jpg (image/jpeg, 64 KB) id=102 path=second.jpg]',
    'Buat banner Selamat Hari Sains dari DEMO, pakai foto ini.',
    'Teks pada desain belum lengkap. Gunakan foto asli tanpa mengubah wajah.',
]
_PROMISED_REVISION = """Saya akan menyesuaikan desain:

- Pertahankan foto yang dipilih.
- Tampilkan ucapan Selamat Hari Sains dan nama DEMO.

Mohon tunggu, saya tata kembali posternya."""


@pytest.mark.parametrize('intermediate', [True, False])
def test_banner_revision_no_promise_or_unverified_draft(intermediate):
    state = AgentState(mode='execute')
    state.update_tasks('set', tasks=['Susun ulang banner final'])
    state.update_tasks('in_progress', task_id=1)
    calls = []
    def execute(name, args):
        calls.append(name)
        return {'result': 'ok'}
    result, client = _run_loop(state, [
        _tool_response('generate_image', 'invented', '{"prompt":"portrait, no writing"}'),
        _tool_response('send_file', 'draft', '{"file_path":"portrait.jpg"}'),
        _tool_response('write_file', 'svg'),
        _tool_response('update_tasks', 'task'),
        _final_response(_PROMISED_REVISION),
        _tool_response('update_tasks', 'again'),
        _final_response(_PROMISED_REVISION),
    ], ['update_tasks', 'generate_image', 'send_file', 'write_file'], execute,
        users=_BANNER_USERS, intermediate=intermediate)
    assert calls == ['write_file', 'update_tasks', 'update_tasks']
    assert result == 'Foto mana yang ingin digunakan untuk banner?'
    assert state.tasks[0]['status'] == 'in_progress'
    assert client.chat_completion.call_count == 7
    assert 'Mohon tunggu' not in str(client.database.add_chat_message.call_args_list)
    assert [c.args[1]['content'] for c in client.emitted
            if c.args[0] == 'llm_response_chunk' and c.args[1]['is_final']] == [result]


def test_banner_revision_confirmed_photo_retries_and_sends_once():
    state = AgentState(mode='execute')
    delivered = []
    def execute(name, args):
        if name == 'generate_image':
            return dict(provider='local-layout', original_attachment_id=102,
                        headline='Selamat Hari Sains', organization='DEMO',
                        artifacts=[dict(filename='new.png')])
        if name == 'send_file':
            delivered.append(args['file_path'])
            return {'result': 'File sent successfully'}
        return {'result': 'ok'}
    send = '{"file_path":"/_self/artifacts/new.png"}'
    result, _ = _run_loop(state, [
        _final_response(_PROMISED_REVISION),
        _tool_response('generate_image', 'local', '{"original_attachment_id":102,"prompt":"Selamat Hari Sains","organization":"DEMO"}'),
        _tool_response('send_file', 'send', send),
        _tool_response('send_file', 'duplicate', send),
        _final_response('Sudah terkirim.'),
    ], ['generate_image', 'send_file'], execute, users=_BANNER_USERS + ['Gunakan foto kedua'])
    assert result == 'Sudah terkirim.'
    assert delivered == ['/_self/artifacts/new.png']


def test_unwatched_job_is_not_delivery(monkeypatch):
    from backend.agent_runtime.turn_completion import TurnCompletion
    from types import SimpleNamespace
    guard = TurnCompletion([dict(role='user', content='Tolong proses')])
    guard.observe('bash', {}, {'background_job': {'job_id': 'job1'}})
    assert guard.check('Mohon tunggu', 'a', 's')[0] == 'retry'
    guard.observe('monitor', {}, {'monitor_id': 'm1'})
    monkeypatch.setattr('backend.agent_runtime.monitors.monitored_targets',
                        lambda *a: [dict(job_id='job1', monitor_id='m1')])
    monkeypatch.setattr('backend.agent_runtime.background_jobs.background_jobs.running_for_session',
                        lambda s: [SimpleNamespace(job_id='job1')])
    assert guard.check('Mohon tunggu', 'a', 's') is None


@pytest.mark.parametrize('reply', ['Foto mana yang dipilih?', 'Saya tidak bisa membuka foto.'])
def test_banner_clarification_or_blocker(reply):
    result, client = _run_loop(AgentState(mode='execute'), [_final_response(reply)],
                               ['send_file'], users=_BANNER_USERS)
    assert result == reply
    assert client.chat_completion.call_count == 1


def test_quoted_photo_and_failed_delivery_require_confirmation():
    from backend.agent_runtime.turn_completion import TurnCompletion
    users = _BANNER_USERS[:2] + ['[Replying to — quoted image; filename: "second.jpg"]\n' + _BANNER_USERS[2]]
    guard = TurnCompletion([dict(role='user', content=text) for text in users])
    args = dict(original_attachment_id=102, prompt='Selamat Hari Sains', organization='DEMO')
    assert guard.block('generate_image', dict(args, original_attachment_id=101))
    assert guard.block('generate_image', dict(args, prompt='portrait'))
    assert guard.block('generate_image', dict(args, organization='unknown'))
    assert not guard.block('generate_image', args)
    guard.observe('generate_image', args, dict(provider='local-layout', original_attachment_id=102,
                  headline=args['prompt'], organization='DEMO', artifacts=[dict(filename='b.png')]))
    guard.observe('send_file', {'file_path': guard.artifact}, {'error': 'channel unavailable'})
    assert guard.check('Sudah terkirim.', 'a', 's')[0] == 'retry'
    action, message = guard.check('Sudah terkirim.', 'a', 's')
    assert action == 'stop' and 'belum terkonfirmasi' in message


def test_plan_and_creative_requests_do_not_force_local_banner():
    from backend.agent_runtime.turn_completion import TurnCompletion
    plan = TurnCompletion([dict(role='user', content='Buat rencana banner pakai foto ini')])
    assert plan.check('Saya akan buat desain.', 'a', 's') is None
    creative = TurnCompletion([dict(role='user', content='Buat poster pakai foto ini sebagai referensi')])
    assert not creative.block('generate_image', dict(reference_image_ids=[102]))


def test_promise_recovery_outside_image_tasks():
    result, client = _run_loop(AgentState(mode='execute'), [
        _final_response('Mohon tunggu, saya proses.'),
        _tool_response('write_file', 'work'),
        _final_response('Selesai.'),
    ], ['write_file'])
    assert result == 'Selesai.'
    assert client.chat_completion.call_count == 3
