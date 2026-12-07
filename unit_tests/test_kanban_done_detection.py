"""Regression tests for kanban DONE detection (task #1010).

The old ``RE_DONE`` matched bare completion keywords, so it fired on sentences
that were still waiting for a build, planning the next step, or explicitly
saying the task was NOT done. Every false trigger injected a reminder telling
the agent to close the task, which produced the ``airman2`` polling loop
(session ``airman2-3b2f3474``, archive_id 1415). These tests pin the narrowed
trigger behaviour and the once-per-turn dedup.
"""

from unittest.mock import patch

import pytest

from plugins.kanban import handler

AGENT = 'done-test-agent'
SESS = 'done-test-sess'
TASK = '1004'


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


# Sentences recorded in the incident. All triggered the old reminder and all
# are false positives: the agent was waiting, planning, or saying "not done".
WAIT_SENTENCES = [
    'Build/test sedang berjalan di tmux (session `vlt1004`) dengan monitor '
    'terpasang — saya akan lanjut begitu selesai.',
    'Menunggu build/test selesai (monitor `mon-850e1580` akan memberi tahu).',
    'Monitor akan memberi tahu saat selesai; lalu saya perbaiki warning '
    'clippy dan jalankan ulang gate.',
    'Masih berjalan — menunggu monitor. Task belum selesai (gate belum hijau, '
    'belum commit), jadi status kanban tetap in-progress.',
]

# Descriptions of an action that still has to be taken — not a result.
ACTION_SENTENCES = [
    'Saya akan menandai task done setelah gate hijau.',
    'Next step: mark task done via kanban_update_status.',
    'Tandai selesai setelah build lulus.',
    'Saya akan update status ke done setelah commit.',
    'Set status to done after the commit lands.',
]

# Explicit negations in Indonesian and English.
NEGATION_SENTENCES = [
    'Task belum selesai.',
    'Gate belum hijau, jadi pekerjaan belum beres.',
    'Not done yet — the gate is still red.',
    'The build is not complete.',
    'The task is not complete.',
]

# Plans that happen to contain the word "complete" as a verb.
PLAN_SENTENCES = [
    'Next step is to complete the migration.',
    'The task will be complete once CI passes.',
]

# Plain statements of fact that really do announce completion.
DONE_SENTENCES = [
    'Task #1004 selesai',
    'Pekerjaan selesai, semua gate hijau',
    'All done — committed 6060444',
    'Sudah selesai. Gate hijau, commit 6060444.',
    'The work is finished; all tests pass.',
    'Task completed and tests green.',
    'Task is complete.',
    'The work has been complete since noon.',
    'Selesai.',
]


def _inject(content, messages):
    """Call the real interceptor builder with autopilot pinned ON (no DB reads)."""
    with patch.object(handler, '_is_autopilot', return_value=True):
        return handler._build_injection(AGENT, content, messages, session_id=SESS)


# ── detector unit tests ─────────────────────────────────────────────────────

@pytest.mark.parametrize('text', WAIT_SENTENCES)
def test_recorded_wait_sentences_do_not_match(text):
    assert handler.is_done_statement(text) is False


@pytest.mark.parametrize('text', ACTION_SENTENCES)
def test_pending_action_sentences_do_not_match(text):
    assert handler.is_done_statement(text) is False


@pytest.mark.parametrize('text', NEGATION_SENTENCES)
def test_negation_sentences_do_not_match(text):
    assert handler.is_done_statement(text) is False


@pytest.mark.parametrize('text', PLAN_SENTENCES)
def test_plan_sentences_do_not_match(text):
    assert handler.is_done_statement(text) is False


@pytest.mark.parametrize('text', DONE_SENTENCES)
def test_genuine_completion_sentences_match(text):
    assert handler.is_done_statement(text) is True


def test_earlier_wait_clause_does_not_veto_a_later_completion():
    # Clause-scoped guard: a guarded keyword must not hide a plain one.
    assert handler.is_done_statement(
        'Build selesai. Masih menunggu test integrasi.') is True


def test_empty_and_non_string_input_is_safe():
    assert handler.is_done_statement(None) is False
    assert handler.is_done_statement('') is False


# ── injection path tests ────────────────────────────────────────────────────

@pytest.mark.parametrize(
    'text',
    WAIT_SENTENCES + ACTION_SENTENCES + NEGATION_SENTENCES + PLAN_SENTENCES)
def test_false_positive_sentences_do_not_inject(active_task, text):
    assert _inject(text, []) is None


def test_reminder_wording_is_unchanged(active_task):
    result = _inject('Task #1004 selesai', [])
    assert result == {
        'inject': (
            "[SYSTEM REMINDER] You indicated the work is done. You MUST:\n"
            f"1. Call kanban_update_status(task_id='{TASK}', status='done')\n"
            f"2. Call state('kanban:finish', {{'task_id': '{TASK}'}})\n"
            "Do this NOW before sending your final response."
        )
    }


def test_done_reminder_is_injected_at_most_once_per_turn(active_task):
    messages = []
    first = _inject('Task #1004 selesai', messages)
    assert first and 'kanban_update_status' in first['inject']

    # The runtime appends the candidate answer and the injected reminder to the
    # live ``messages`` list (reminders are not persisted). A second call in the
    # same turn must not inject again.
    messages.append({'role': 'assistant', 'content': 'Task #1004 selesai'})
    messages.append({'role': 'user', 'content': first['inject']})

    assert _inject('Task #1004 selesai', messages) is None
    assert _inject('Semua selesai, gate hijau.', messages) is None


def test_done_reminder_can_fire_again_in_a_new_turn(active_task):
    # A new turn rebuilds ``messages`` from chat history, so the previous
    # turn's ephemeral reminder is gone and exactly one nudge is allowed.
    assert _inject('All done — committed 6060444', []) is not None
    assert _inject('All done — committed 6060444', []) is not None
