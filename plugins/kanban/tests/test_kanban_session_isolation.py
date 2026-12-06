"""Regression coverage: kanban workflow state must not leak across sessions.

One agent can run several chat sessions at once. A task picked in session A must
never inject reminders, block tools, hide ask_user or change the execute mode of
session B of the same agent.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from plugins.kanban import handler

AGENT = 'agent-a'
SESS_A = 'sess-a'
SESS_B = 'sess-b'


@pytest.fixture(autouse=True)
def clean_state():
    def _clear():
        with handler._state_lock:
            for name in ('_active_tasks', '_pending_tasks', '_paused_tasks',
                         '_task_state_since', '_progress_reminder_armed',
                         '_approval_granted', '_recently_completed'):
                getattr(handler, name).clear()
            handler._awaiting_approval.clear()
    _clear()
    yield
    _clear()


def _tool_turn(tool_name='bash'):
    """Messages of one LLM iteration in which a real (non-kanban) tool succeeded."""
    return [
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'c1', 'function': {'name': tool_name, 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': '{}'},
    ]


def _inject_text(result):
    return (result or {}).get('inject') or ''


# ── tool guard ────────────────────────────────────────────────────────────────

def test_pending_task_blocks_tools_only_in_owning_session():
    handler._pending_tasks[handler._k(AGENT, SESS_A)] = '969'
    kanban_db = MagicMock()
    kanban_db.get.return_value = {'status': 'todo', 'assignee': AGENT}

    with patch.object(handler, '_is_autopilot', return_value=False), \
            patch('plugins.kanban.db.kanban_db', kanban_db):
        blocked = handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_A})
        free = handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_B})
        no_session = handler._tool_guard(AGENT, 'bash', {}, {})

    assert blocked and blocked['block']
    assert free is None
    assert no_session is None


def test_paused_task_locks_only_its_session():
    handler._paused_tasks[handler._k(AGENT, SESS_A)] = '969'

    assert handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_A})['block']
    assert handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_B}) is None


def test_finishing_a_task_in_one_session_does_not_unlock_the_other():
    handler._paused_tasks[handler._k(AGENT, SESS_A)] = '1'
    handler._paused_tasks[handler._k(AGENT, SESS_B)] = '2'

    handler._paused_tasks.pop(handler._k(AGENT, SESS_A))

    assert handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_A}) is None
    assert handler._tool_guard(AGENT, 'bash', {}, {'session_id': SESS_B})['block']


# ── ask_user suppression ──────────────────────────────────────────────────────

def test_ask_user_is_suppressed_only_in_the_session_that_owns_the_task():
    handler._active_tasks[handler._k(AGENT, SESS_A)] = '969'

    with patch.object(handler, '_is_autopilot', return_value=True), \
            patch.object(handler, '_durable_task_for_session', return_value=None):
        in_a = handler._ask_user_suppressor(AGENT, 'ask_user', session_id=SESS_A)
        in_b = handler._ask_user_suppressor(AGENT, 'ask_user', session_id=SESS_B)

    assert in_a and '#969' in in_a
    assert in_b is None


# ── message interceptor (reminders / nudges) ──────────────────────────────────

def test_progress_reminder_is_not_injected_into_another_session():
    handler._active_tasks[handler._k(AGENT, SESS_A)] = '969'

    with patch.object(handler, '_is_autopilot', return_value=False):
        for_a = handler._message_interceptor(
            AGENT, '', _tool_turn(), session_id=SESS_A)
        for_b = handler._message_interceptor(
            AGENT, '', _tool_turn(), session_id=SESS_B)

    assert "'969'" in _inject_text(for_a)
    assert for_b is None


def test_parallel_sessions_get_reminders_for_their_own_task_only():
    handler._active_tasks[handler._k(AGENT, SESS_A)] = '101'
    handler._active_tasks[handler._k(AGENT, SESS_B)] = '202'

    with patch.object(handler, '_is_autopilot', return_value=False):
        for_a = _inject_text(handler._message_interceptor(
            AGENT, '', _tool_turn(), session_id=SESS_A))
        for_b = _inject_text(handler._message_interceptor(
            AGENT, '', _tool_turn(), session_id=SESS_B))

    assert "'101'" in for_a and '202' not in for_a
    assert "'202'" in for_b and '101' not in for_b


def test_autopilot_plan_nudge_does_not_leak_into_another_session():
    handler._active_tasks[handler._k(AGENT, SESS_A)] = '969'
    plan_text = 'Here is my plan: step 1, step 2'

    with patch.object(handler, '_is_autopilot', return_value=True):
        for_a = handler._message_interceptor(
            AGENT, plan_text, [], session_id=SESS_A)
        for_b = handler._message_interceptor(
            AGENT, plan_text, [], session_id=SESS_B)

    if for_a is not None:  # only meaningful when the plan regex fired in A
        assert '969' in _inject_text(for_a)
    assert for_b is None


def test_pending_nudge_does_not_leak_into_another_session():
    handler._pending_tasks[handler._k(AGENT, SESS_A)] = '969'

    with patch.object(handler, '_is_autopilot', return_value=True):
        for_a = handler._message_interceptor(AGENT, '', [], session_id=SESS_A)
        for_b = handler._message_interceptor(AGENT, '', [], session_id=SESS_B)

    assert "'969'" in _inject_text(for_a)
    assert for_b is None


def test_legacy_interceptor_call_without_session_matches_no_session():
    handler._active_tasks[handler._k(AGENT, SESS_A)] = '969'

    with patch.object(handler, '_is_autopilot', return_value=False):
        assert handler._message_interceptor(AGENT, '', _tool_turn()) is None


# ── tool_executed events ──────────────────────────────────────────────────────

def _status_event(session_id, task_id, status):
    return {
        'agent_id': AGENT, 'session_id': session_id,
        'tool_name': 'kanban_update_status',
        'tool_result': json.dumps({'task': {'id': task_id, 'status': status}}),
    }


def test_tool_executed_events_update_only_their_own_session():
    with patch.object(handler, '_load_config',
                      return_value={'TASK_FLASH_ENABLED': False}), \
            patch.object(handler.threading, 'Timer', MagicMock()):
        handler.on_tool_executed(_status_event(SESS_A, 101, 'in-progress'), MagicMock())
        handler.on_tool_executed(_status_event(SESS_B, 202, 'in-progress'), MagicMock())

        assert handler._active_tasks[handler._k(AGENT, SESS_A)] == '101'
        assert handler._active_tasks[handler._k(AGENT, SESS_B)] == '202'

        # Finishing A leaves B untouched.
        handler.on_tool_executed(_status_event(SESS_A, 101, 'done'), MagicMock())

    assert handler._k(AGENT, SESS_A) not in handler._active_tasks
    assert handler._active_tasks[handler._k(AGENT, SESS_B)] == '202'


def test_pausing_in_one_session_does_not_pause_the_other():
    with patch.object(handler, '_load_config',
                      return_value={'TASK_FLASH_ENABLED': False}):
        handler.on_tool_executed(_status_event(SESS_A, 101, 'in-progress'), MagicMock())
        handler.on_tool_executed(_status_event(SESS_B, 202, 'in-progress'), MagicMock())
        handler.on_tool_executed(_status_event(SESS_A, 101, 'paused'), MagicMock())

    assert handler._paused_tasks[handler._k(AGENT, SESS_A)] == '101'
    assert handler._k(AGENT, SESS_B) not in handler._paused_tasks
    assert handler._active_tasks[handler._k(AGENT, SESS_B)] == '202'


# ── autopilot mode pre-set ────────────────────────────────────────────────────

def test_autopilot_preset_writes_session_state_not_agent_state(tmp_path):
    model_db = MagicMock()
    model_db.get_session_state.return_value = json.dumps({'states': {'x': 1}})
    task = {'id': 969, 'title': 'Fix leak', 'description': 'desc'}

    with patch.object(handler, '_is_autopilot', return_value=True), \
            patch.object(handler, 'PLUGIN_DIR', str(tmp_path / 'plugins' / 'kanban')), \
            patch('models.db.db', model_db):
        assert handler._pre_set_execute_mode(AGENT, task, session_id=SESS_A) is True

    model_db.upsert_agent_state.assert_not_called()
    sid, payload = model_db.upsert_session_state.call_args.args
    assert sid == SESS_A
    saved = json.loads(payload)
    assert saved['mode'] == 'execute'
    assert saved['plan_file'] == 'plan/kanban-task-969.md'
    assert saved['states'] == {'x': 1}  # existing session keys are preserved


def test_autopilot_preset_without_session_changes_nothing():
    model_db = MagicMock()
    task = {'id': 969, 'title': 'Fix leak'}

    with patch.object(handler, '_is_autopilot', return_value=True), \
            patch('models.db.db', model_db):
        assert handler._pre_set_execute_mode(AGENT, task, session_id=None) is False

    model_db.upsert_agent_state.assert_not_called()
    model_db.upsert_session_state.assert_not_called()


# ── hook plumbing ─────────────────────────────────────────────────────────────

def test_plugin_hooks_forward_session_id_only_to_hooks_that_accept_it():
    from backend import plugin_hooks

    seen = {}

    def new_style(agent_id, content, messages, session_id=None):
        seen['new'] = session_id

    def legacy(agent_id, content, messages):
        seen['legacy'] = True

    saved = list(plugin_hooks._message_interceptors)
    plugin_hooks._message_interceptors[:] = [new_style, legacy]
    try:
        plugin_hooks.run_message_interceptors(AGENT, '', [], session_id=SESS_A)
    finally:
        plugin_hooks._message_interceptors[:] = saved

    assert seen == {'new': SESS_A, 'legacy': True}


def test_tool_suppressors_receive_session_id():
    from backend import plugin_hooks

    def suppressor(agent_id, tool_name, session_id=None):
        return 'hidden' if session_id == SESS_A else None

    saved = list(plugin_hooks._tool_suppressors)
    plugin_hooks._tool_suppressors[:] = [suppressor]
    try:
        assert plugin_hooks.suppressed_tool_reason(
            AGENT, 'ask_user', session_id=SESS_A) == 'hidden'
        assert plugin_hooks.suppressed_tool_reason(
            AGENT, 'ask_user', session_id=SESS_B) is None
    finally:
        plugin_hooks._tool_suppressors[:] = saved
