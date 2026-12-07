"""Regression tests for the kanban progress reminder (task #1013).

The old ``on_tool_executed`` branch for ``kanban_add_comment`` re-armed
``_progress_reminder_armed`` after every successful comment. Because the
reminder asks the agent to *post a comment*, doing what the reminder asked
immediately armed another reminder, and only a successful non-kanban tool could
discharge it. In the ``airman2`` session (``airman2-3b2f3474``, archive_id 1415)
that produced 102 comments and 209 progress reminders in one turn.

These tests pin the contract:

* one reminder per real work batch, discharged by the comment it asked for;
* a comment on its own never arms the reminder;
* the bookkeeping side effects of a comment are still executed.
"""

import json
from unittest.mock import patch

import pytest

from plugins.kanban import handler

AGENT = 'progress-test-agent'
SESS = 'progress-test-sess'
TASK = '1013'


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
def active_task():
    with handler._state_lock:
        handler._active_tasks[handler._k(AGENT, SESS)] = TASK
    return TASK


# ── helpers ───────────────────────────────────────────────────────────────────

def _event(tool_name: str, status: str = 'success', has_error: bool = False):
    return {
        'tool_name': tool_name,
        'agent_id': AGENT,
        'session_id': SESS,
        'tool_result': {'status': status, 'task': {'id': TASK}},
        'has_error': has_error,
    }


def _execute(event):
    """Run the real event handler with board flashing stubbed out."""
    with patch.object(handler, '_emit_task_activity') as flash:
        handler.on_tool_executed(event, None)
    return flash


def _armed() -> bool:
    with handler._state_lock:
        return handler._progress_reminder_armed.get(handler._k(AGENT, SESS), False)


def _assistant_msg(tool_name: str, tc_id: str = 'call_1', args: dict = None):
    return {
        'role': 'assistant',
        'content': '',
        'tool_calls': [{
            'id': tc_id,
            'type': 'function',
            'function': {'name': tool_name, 'arguments': json.dumps(args or {})},
        }],
    }


def _tool_msg(tc_id: str = 'call_1'):
    return {'role': 'tool', 'tool_call_id': tc_id, 'content': '{}'}


def _batched(tool_name: str):
    """Messages for an iteration in which exactly one tool was called."""
    return [_assistant_msg(tool_name), _tool_msg()]


def _inject(content: str, messages: list):
    """Run the real interceptor builder with autopilot pinned ON (no DB reads)."""
    with patch.object(handler, '_is_autopilot', return_value=True):
        return handler._build_injection(AGENT, content, messages, session_id=SESS)


# ── tests ─────────────────────────────────────────────────────────────────────

def test_work_then_comment_produces_exactly_one_reminder(active_task):
    # A real (non-kanban) tool call arms the reminder...
    _execute(_event('bash', has_error=False))
    assert _armed() is True

    # ...and the interceptor injects it once, consuming the flag.
    first = _inject('', _batched('bash'))
    assert first is not None
    assert 'kanban_add_comment' in first['inject']
    assert _armed() is False

    # The agent obeys the reminder and logs progress.
    flash = _execute(_event('kanban_add_comment'))
    assert flash.called, 'comment bookkeeping (activity flash) must still run'
    assert _armed() is False, 'a comment must not re-arm the progress reminder'

    # The iteration after the comment must not get the reminder again — neither
    # in the comment-only batch nor on the final answer with no tool calls.
    assert _inject('', _batched('kanban_add_comment')) is None
    assert _inject('Writing it up now.', [{'role': 'assistant',
                                           'content': 'Writing it up now.'}]) is None


def test_comment_alone_does_not_arm_the_reminder(active_task):
    # No prior real tool call: a comment on its own must leave the flag cleared.
    _execute(_event('kanban_add_comment'))
    assert _armed() is False
    assert _inject('', []) is None
    assert _inject('', _batched('kanban_add_comment')) is None


def test_late_work_event_cannot_survive_a_comment(active_task):
    # Interceptor already consumed the reminder, then the async bash event
    # arrives late and re-arms it. The later comment event must clear it again.
    _execute(_event('bash', has_error=False))
    assert _armed() is True
    _execute(_event('kanban_add_comment'))
    assert _armed() is False
    assert _inject('', []) is None


def test_failed_comment_does_not_arm_the_reminder(active_task):
    _execute(_event('kanban_add_comment', status='error'))
    assert _armed() is False
    assert _inject('', []) is None


def test_string_tool_result_is_parsed(active_task):
    event = _event('kanban_add_comment')
    event['tool_result'] = json.dumps({'status': 'success'})
    _execute(event)
    assert _armed() is False
