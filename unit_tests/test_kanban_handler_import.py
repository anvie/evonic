"""Smoke test: every kanban hook must run on every branch without raising.

A refactor once left ``key`` undefined in several hooks. The old suite never
executed those branches, so the NameError only surfaced in the live server and
turned into a false interactive prompt during autopilot. This module (1) checks
the handler source statically for undefined names and (2) calls each hook for
each label/branch with minimal fixtures.
"""

import ast
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from plugins.kanban import handler

AGENT = 'smoke-agent'
SESS = 'smoke-sess'
TASK = '77'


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


@pytest.fixture
def kdb():
    """A kanban DB double whose task is assigned, todo and dependency-free."""
    db = MagicMock()
    db.get_unmet_dependencies.return_value = []
    db.get.return_value = {'id': TASK, 'title': 'Smoke', 'status': 'todo',
                           'assignee': AGENT, 'priority': 'low',
                           'description': 'd', 'archived_at': None}
    db.get_active_task_for_agent.return_value = None
    with patch('plugins.kanban.db.kanban_db', db):
        yield db


def _state(label, autopilot=True, data=None):
    data = {'task_id': TASK} if data is None else data
    with patch.object(handler, '_is_autopilot', return_value=autopilot), \
            patch.object(handler, '_load_config', return_value={}):
        return handler._state_handler(AGENT, SESS, None, label, data)


# -- static check ------------------------------------------------------------

def test_handler_has_no_undefined_names():
    pyflakes = pytest.importorskip('pyflakes.checker')
    path = handler.__file__
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read(), path)
    bad = [m for m in pyflakes.Checker(tree, filename=path).messages
           if type(m).__name__ in ('UndefinedName', 'UndefinedLocal')]
    assert not bad, [f'{m.lineno}: {m.message % m.message_args}' for m in bad]


# -- _state_handler ----------------------------------------------------------

@pytest.mark.parametrize('autopilot', [True, False])
def test_pick_reports_autopilot_flag(kdb, autopilot):
    result = _state('kanban:pick', autopilot=autopilot)

    assert result['result'] == 'success'
    assert result['data']['autopilot'] is autopilot
    assert handler._pending_tasks[handler._k(AGENT, SESS)] == TASK


def test_pick_without_task_id_is_an_error(kdb):
    assert _state('kanban:pick', data={})['result'] == 'error'


def test_pick_with_unmet_dependencies_is_an_error(kdb):
    kdb.get_unmet_dependencies.return_value = [{'id': 1, 'title': 'first'}]

    assert _state('kanban:pick')['result'] == 'error'


def test_pick_while_another_task_is_active_is_an_error(kdb):
    handler._active_tasks[handler._k(AGENT, SESS)] = '5'

    assert _state('kanban:pick')['result'] == 'error'


def test_activate_with_autopilot_succeeds(kdb):
    result = _state('kanban:activate', autopilot=True)

    assert result['result'] == 'success'
    assert handler._active_tasks[handler._k(AGENT, SESS)] == TASK


def test_activate_without_approval_is_refused(kdb):
    with patch('models.db.db', MagicMock(get_session_messages=lambda *a, **k: [])):
        result = _state('kanban:activate', autopilot=False)

    assert result['result'] == 'error'
    assert handler._k(AGENT, SESS) not in handler._active_tasks


def test_activate_with_recorded_approval_succeeds(kdb):
    handler._approval_granted[handler._k(AGENT, SESS)] = TASK

    assert _state('kanban:activate', autopilot=False)['result'] == 'success'


def test_finish_clears_the_session_state(kdb):
    kdb.get.return_value = {'id': TASK, 'status': 'done'}
    handler._active_tasks[handler._k(AGENT, SESS)] = TASK

    result = _state('kanban:finish')

    assert result['result'] == 'success'
    assert handler._k(AGENT, SESS) not in handler._active_tasks


def test_finish_before_done_is_an_error(kdb):
    kdb.get.return_value = {'id': TASK, 'status': 'in-progress'}

    assert _state('kanban:finish')['result'] == 'error'


def test_pause_then_resume_round_trip(kdb):
    key = handler._k(AGENT, SESS)
    handler._active_tasks[key] = TASK

    assert _state('kanban:pause')['result'] == 'success'
    assert handler._paused_tasks[key] == TASK and key not in handler._active_tasks

    assert _state('kanban:resume')['result'] == 'success'
    assert handler._active_tasks[key] == TASK and key not in handler._paused_tasks


def test_pause_and_resume_require_matching_state(kdb):
    assert _state('kanban:pause')['result'] == 'error'
    assert _state('kanban:resume')['result'] == 'error'


def test_postpone_clears_pending(kdb):
    key = handler._k(AGENT, SESS)
    handler._pending_tasks[key] = TASK

    assert _state('kanban:postpone')['result'] == 'success'
    assert key not in handler._pending_tasks
    assert _state('kanban:postpone')['result'] == 'error'


@pytest.mark.parametrize('label', ['kanban:pick', 'kanban:activate', 'kanban:finish',
                                   'kanban:pause', 'kanban:resume', 'kanban:postpone'])
def test_every_label_without_task_id_does_not_raise(kdb, label):
    assert _state(label, data={})['result'] == 'error'


def test_unknown_label_is_not_handled(kdb):
    assert _state('kanban:nope') is None


# -- _ask_user_suppressor ----------------------------------------------------

def _suppress(tool='ask_user', autopilot=True, durable=None, session=SESS):
    with patch.object(handler, '_is_autopilot', return_value=autopilot), \
            patch.object(handler, '_durable_task_for_session', return_value=durable):
        return handler._ask_user_suppressor(AGENT, tool, session_id=session)


def test_suppressor_ignores_other_tools():
    handler._active_tasks[handler._k(AGENT, SESS)] = TASK

    assert _suppress(tool='bash') is None


def test_suppressor_allows_questions_when_autopilot_is_off():
    handler._active_tasks[handler._k(AGENT, SESS)] = TASK

    assert _suppress(autopilot=False) is None


def test_suppressor_allows_questions_without_a_task():
    assert _suppress() is None


@pytest.mark.parametrize('store', ['_active_tasks', '_pending_tasks'])
def test_suppressor_hides_ask_user_for_a_live_task(store):
    getattr(handler, store)[handler._k(AGENT, SESS)] = TASK

    assert TASK in _suppress()


def test_suppressor_uses_the_durable_session_slot_after_a_restart():
    assert '31' in _suppress(durable='31')


# -- _tool_guard -------------------------------------------------------------

def _guard(tool='bash', autopilot=True, session=SESS):
    with patch.object(handler, '_is_autopilot', return_value=autopilot):
        return handler._tool_guard(AGENT, tool, {}, {'session_id': session})


def test_guard_is_open_without_state(kdb):
    assert _guard() is None


def test_guard_blocks_while_paused(kdb):
    handler._paused_tasks[handler._k(AGENT, SESS)] = TASK

    assert _guard()['block']


@pytest.mark.parametrize('autopilot', [True, False])
def test_guard_runs_for_a_pending_task(kdb, autopilot):
    handler._pending_tasks[handler._k(AGENT, SESS)] = TASK

    result = _guard(autopilot=autopilot)

    assert result is None or isinstance(result, dict)
    assert _guard(tool='state', autopilot=autopilot) is None


def test_guard_runs_for_an_active_task(kdb):
    handler._active_tasks[handler._k(AGENT, SESS)] = TASK

    assert _guard() is None


# -- on_tool_executed --------------------------------------------------------

def _executed(tool, result=None, agent=AGENT, session=SESS):
    event = {'agent_id': agent, 'session_id': session, 'tool_name': tool}
    if result is not None:
        event['tool_result'] = json.dumps(result)
    with patch.object(handler, '_load_config', return_value={'TASK_FLASH_ENABLED': False}), \
            patch.object(handler.threading, 'Timer', MagicMock()):
        handler.on_tool_executed(event, MagicMock())


def _status(status):
    return {'task': {'id': int(TASK), 'status': status}}


def test_executed_without_agent_id_is_ignored():
    _executed('bash', agent='')


def test_executed_comment_discharges_the_progress_reminder():
    # A successful comment is the acknowledgement the reminder asks for, so it
    # must clear the flag rather than arm another reminder (task #1013).
    key = handler._k(AGENT, SESS)
    handler._progress_reminder_armed[key] = True
    _executed('kanban_add_comment', {'status': 'success'})

    assert handler._progress_reminder_armed[key] is False


def test_executed_status_changes_drive_the_state_machine():
    key = handler._k(AGENT, SESS)

    _executed('kanban_update_status', _status('in-progress'))
    assert handler._active_tasks[key] == TASK

    _executed('kanban_update_status', _status('paused'))
    assert handler._paused_tasks[key] == TASK and key not in handler._active_tasks

    _executed('kanban_update_status', _status('in-progress'))
    _executed('kanban_update_status', _status('done'))
    assert key not in handler._active_tasks
    assert handler._recently_completed[key] == TASK


def test_executed_unrelated_tool_does_not_raise():
    _executed('bash', {'ok': True})
    _executed('kanban_update_task', _status('in-progress'))


# -- _message_interceptor / _on_final_answer ----------------------------------

@pytest.mark.parametrize('autopilot', [True, False])
def test_interceptor_runs_for_each_workflow_state(autopilot):
    key = handler._k(AGENT, SESS)
    with patch.object(handler, '_is_autopilot', return_value=autopilot):
        assert handler._message_interceptor(AGENT, '', [], session_id=SESS) is None
        for store in (handler._pending_tasks, handler._active_tasks, handler._paused_tasks):
            store[key] = TASK
            result = handler._message_interceptor(AGENT, 'plan: step 1, step 2', [],
                                                  session_id=SESS)
            assert result is None or isinstance(result, dict)
            store.pop(key)


def test_final_answer_for_a_completed_task_comments_once(kdb):
    handler._recently_completed[handler._k(AGENT, SESS)] = TASK
    answer = 'x' * 100

    handler._on_final_answer({'agent_id': AGENT, 'session_id': SESS, 'answer': answer})
    handler._on_final_answer({'agent_id': AGENT, 'session_id': SESS, 'answer': answer})

    assert handler._k(AGENT, SESS) not in handler._recently_completed
