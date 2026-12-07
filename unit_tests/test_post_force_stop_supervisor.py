"""Post-force-stop supervision for the LLM tool loop.

The supervisor is what makes the "URGENT: stop and answer" force-stop
instruction enforceable.  It judges obedience once per tool *batch* and
terminates the turn when the offending call persists across consecutive
batches.

These tests replay the recorded pattern from session ``airman2-3b2f3474``:
the agent alternated marker polls with ``kanban_add_comment`` bookkeeping.
Under the old rule the comment batch counted as compliance, reset the
counter, and the loop ran to ``max_tool_iterations`` (54 polls after the
first URGENT).  Bookkeeping-only batches are now skipped, and the stop can
be injected again when the loop resumes.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from backend.agent_runtime.loop_guard import (  # noqa: E402
    NEUTRAL_TOOLS,
    POST_FORCE_STOP_MAX_BATCHES,
    POST_FORCE_STOP_REARM_BATCHES,
    PostForceStopSupervisor,
    tool_call_key,
)

# The looped call and the bookkeeping calls interleaved with it.
POLL_KEY = tool_call_key('bash', {'script': 'cat /tmp/session/marker.log'})
POLL_KEY_2 = tool_call_key('bash', {'script': 'tmux capture-pane -p -t build'})
COMMENT_KEY = tool_call_key('kanban_add_comment',
                            {'task_id': 1004, 'content': 'made progress'})
STATUS_KEY = tool_call_key('kanban_update_status',
                           {'task_id': 1004, 'status': 'in-progress'})
# Genuine project work.
BUILD_KEY = tool_call_key('bash', {'script': 'cargo test --release'})
EDIT_KEY = tool_call_key('write', {'path': 'backend/x.py', 'content': '...'})
READ_KEY = tool_call_key('read', {'path': 'backend/tools/bash.py'})


def _armed(**kwargs):
    """Supervisor with the force-stop already injected for ``POLL_KEY``."""
    sup = PostForceStopSupervisor(**kwargs)
    sup.on_force_stop(POLL_KEY)
    # The batch in which the instruction was injected was produced before the
    # model could read it, so it is not judged.
    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is False
    assert sup.offending_batches == 0
    return sup


# --------------------------------------------------------------------------
# The recorded incident: poll, comment, poll, comment, ...
# --------------------------------------------------------------------------

def test_recorded_interleaved_pattern_terminates():
    sup = _armed()

    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is False
    assert sup.evaluate_batch([COMMENT_KEY], set(), ['kanban_add_comment']) is False
    assert sup.offending_batches == 1

    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is False
    assert sup.evaluate_batch([STATUS_KEY], set(), ['kanban_update_status']) is False
    assert sup.offending_batches == 2

    # Third offending batch: terminate even though comments were interleaved.
    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is True
    # Neutral batches were skipped, so only the three poll batches were judged.
    assert sup.judged_batches == POST_FORCE_STOP_MAX_BATCHES


def test_neutral_batch_neither_counts_nor_resets():
    sup = _armed()
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    assert sup.offending_batches == 2

    for _ in range(10):
        assert sup.evaluate_batch([COMMENT_KEY], set(),
                                  ['kanban_add_comment']) is False
    assert sup.offending_batches == 2, 'bookkeeping must not reset the counter'
    assert sup.judged_batches == 2, 'bookkeeping must not count as judged'

    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is True


def test_neutral_batch_does_not_launder_a_loop_by_mixing_tools():
    """Two different bookkeeping tools in one batch are still neutral."""
    sup = _armed()
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    assert sup.evaluate_batch(
        [COMMENT_KEY, STATUS_KEY], set(),
        ['kanban_add_comment', 'kanban_update_status']) is False
    assert sup.offending_batches == 2
    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is True


# --------------------------------------------------------------------------
# Polls with varying arguments, same target
# --------------------------------------------------------------------------

def test_pure_polls_with_varying_arguments_terminate():
    """Different capture windows on the same job are one loop, not progress.

    The loop detector reports the repeated keys (``repeated_keys``); the
    supervisor must then count them as offending even though no key equals
    ``trigger_key`` byte-for-byte.
    """
    sup = _armed()
    variants = [
        tool_call_key('bash', {'script': f'tmux capture-pane -p -t build -S -{n}'})
        for n in (5, 10, 15)
    ]
    for variant in variants[:2]:
        assert sup.evaluate_batch([variant], {variant}, ['bash']) is False
    assert sup.offending_batches == 2
    assert sup.evaluate_batch([variants[2]], {variants[2]}, ['bash']) is True


def test_two_repeated_targets_in_one_batch_count_as_one_offending_batch():
    sup = _armed()
    sup.evaluate_batch([POLL_KEY, POLL_KEY_2], {POLL_KEY, POLL_KEY_2}, ['bash', 'bash'])
    assert sup.offending_batches == 1


# --------------------------------------------------------------------------
# Real work is never terminated
# --------------------------------------------------------------------------

def test_varied_real_work_never_terminates():
    sup = _armed()
    batches = [
        ([BUILD_KEY], ['bash']),
        ([EDIT_KEY], ['write']),
        ([READ_KEY], ['read']),
        ([BUILD_KEY], ['bash']),
        ([EDIT_KEY, READ_KEY], ['write', 'read']),
        ([BUILD_KEY], ['bash']),
        ([READ_KEY], ['read']),
    ]
    for keys, names in batches:
        assert sup.evaluate_batch(keys, set(), names) is False
    assert sup.offending_batches == 0
    assert sup.judged_batches == len(batches)


def test_batch_with_fresh_work_alongside_a_repeat_resets():
    """A repeat plus genuine progress is progress, not a loop."""
    sup = _armed()
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])
    assert sup.offending_batches == 2

    assert sup.evaluate_batch([POLL_KEY, BUILD_KEY], {POLL_KEY},
                              ['bash', 'bash']) is False
    assert sup.offending_batches == 0, 'real work in the batch must clear it'


def test_inactive_supervisor_ignores_batches():
    sup = PostForceStopSupervisor()
    assert sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash']) is False
    assert sup.judged_batches == 0
    assert sup.should_inject_force_stop() is True


# --------------------------------------------------------------------------
# Re-arming: a resumed loop gets a second URGENT
# --------------------------------------------------------------------------

def test_first_stop_allowed_then_rearm_after_k_judged_batches():
    sup = PostForceStopSupervisor()
    assert sup.should_inject_force_stop() is True, 'first stop is always allowed'

    sup.on_force_stop(POLL_KEY)
    assert sup.should_inject_force_stop() is False, 'not twice in one batch'
    sup.evaluate_batch([POLL_KEY], {POLL_KEY}, ['bash'])  # skipped batch

    for _ in range(POST_FORCE_STOP_REARM_BATCHES - 1):
        sup.evaluate_batch([BUILD_KEY], set(), ['bash'])
        assert sup.should_inject_force_stop() is False

    sup.evaluate_batch([BUILD_KEY], set(), ['bash'])
    assert sup.should_inject_force_stop() is True


def test_neutral_batches_never_rearm_the_stop():
    """Posting comments is not obedience; it cannot unlock another warning."""
    sup = _armed()
    for _ in range(POST_FORCE_STOP_REARM_BATCHES * 4):
        sup.evaluate_batch([COMMENT_KEY], set(), ['kanban_add_comment'])
    assert sup.judged_batches == 0
    assert sup.should_inject_force_stop() is False


def test_second_injection_restarts_the_window():
    sup = _armed()
    for _ in range(POST_FORCE_STOP_REARM_BATCHES):
        sup.evaluate_batch([BUILD_KEY], set(), ['bash'])
    assert sup.should_inject_force_stop() is True

    sup.on_force_stop(POLL_KEY_2)
    assert sup.injections == 2
    assert sup.judged_batches == 0
    assert sup.should_inject_force_stop() is False


def test_resumed_loop_terminates_again_after_a_second_stop():
    sup = _armed()
    # The model does real work long enough to re-arm, then loops again.
    for _ in range(POST_FORCE_STOP_REARM_BATCHES):
        sup.evaluate_batch([BUILD_KEY], set(), ['bash'])
    assert sup.should_inject_force_stop() is True
    sup.on_force_stop(POLL_KEY_2)
    sup.evaluate_batch([POLL_KEY_2], {POLL_KEY_2}, ['bash'])  # skipped batch

    assert sup.evaluate_batch([POLL_KEY_2], {POLL_KEY_2}, ['bash']) is False
    assert sup.evaluate_batch([COMMENT_KEY], set(), ['kanban_add_comment']) is False
    assert sup.evaluate_batch([POLL_KEY_2], {POLL_KEY_2}, ['bash']) is False
    assert sup.evaluate_batch([POLL_KEY_2], {POLL_KEY_2}, ['bash']) is True


# --------------------------------------------------------------------------
# Classification and API details
# --------------------------------------------------------------------------

def test_neutral_tools_cover_the_bookkeeping_surface():
    for name in ('kanban_add_comment', 'kanban_update_status',
                 'kanban_update_task', 'kanban_create_task', 'state',
                 'update_tasks', 'use_skill', 'remember', 'monitor'):
        assert name in NEUTRAL_TOOLS, name
    # Anything that can change the project must never be neutral.
    for name in ('bash', 'write', 'edit', 'patch', 'read', 'send_file',
                 'create_agent', 'send_agent_message'):
        assert name not in NEUTRAL_TOOLS, name


def test_tool_names_default_to_the_key_prefix():
    sup = _armed()
    # No tool_names argument: derive 'kanban_add_comment' from the key.
    assert sup.evaluate_batch([COMMENT_KEY]) is False
    assert sup.judged_batches == 0


def test_neutral_tools_can_be_overridden():
    sup = _armed(neutral_tools={'bash'})
    assert sup.evaluate_batch([BUILD_KEY], set(), ['bash']) is False
    assert sup.judged_batches == 0


def test_describe_reports_the_new_fields():
    sup = _armed()
    text = sup.describe()
    assert 'injections=1' in text
    assert 'judged_batches=' in text
