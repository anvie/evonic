"""Post-force-stop supervision for the LLM tool loop.

Background
----------
The tool loop detects a repeating ``tool|args`` pair and injects a force-stop
instruction telling the model to stop and answer.  The old implementation then
counted *individual tool calls* and hard-terminated the turn after the third
one.  Because tool batches routinely contain 2-4 parallel calls, an agent that
had clearly obeyed (stopped repeating and started doing real work) was killed
two calls later -- a false positive.

This module evaluates obedience once per **tool batch** and requires the
offending ``tool|args`` key to persist across several consecutive batches
before the turn is terminated.  A batch that contains genuine work resets the
counter, so a single compliant batch is enough to clear the suspicion.

Neutral (bookkeeping) batches
-----------------------------
Bookkeeping calls do not advance the project: posting a Kanban progress
comment, updating task state, loading a skill, remembering a fact, or
attaching/detaching a monitor.  An agent that interleaves such calls with a
polling loop is still looping, but the old rule counted each bookkeeping
batch as compliance and reset the counter, so the loop was never terminated
(observed in session ``airman2-3b2f3474``: poll, comment, poll, comment ...).
A batch made up *entirely* of neutral tools is therefore skipped: it neither
counts as offending nor resets ``offending_batches``, and it does not count
as a judged batch.  Any batch that contains real work (build/test/edit, file
reads, delegation, ...) still resets the counter, which keeps the original
false-positive protection intact.

Re-arming
---------
The force-stop instruction used to be injectable only once per turn, so a
loop that resumed after the stop could run to ``max_tool_iterations``
without a second warning.  ``should_inject_force_stop()`` allows a new
injection once ``POST_FORCE_STOP_REARM_BATCHES`` judged batches have passed
since the previous one; ``judged_batches`` restarts at every injection, and
the supervisor is created per turn, so the count resets when the turn ends.
"""

from __future__ import annotations

import json
from typing import Iterable, Optional, Sequence

#: How many consecutive batches may still contain the offending key before the
#: turn is hard-terminated.
POST_FORCE_STOP_MAX_BATCHES = 3

#: How many judged batches may pass after a force-stop before the loop may
#: inject a second (or later) force-stop instruction.
POST_FORCE_STOP_REARM_BATCHES = 5

#: Tools that only do bookkeeping. A batch consisting solely of these is
#: skipped by the supervisor: it cannot advance the work, so it must neither
#: prove compliance nor count as a repeat. Anything that can change the
#: project (bash, write/edit/patch, read, send_file, agent messaging, ...)
#: is deliberately absent.
NEUTRAL_TOOLS = frozenset({
    # Kanban task bookkeeping
    'kanban_add_comment',
    'kanban_update_status',
    'kanban_update_task',
    'kanban_create_task',
    'kanban_bulk_create_tasks',
    'kanban_search_tasks',
    'kanban_get_task',
    'kanban_get_comments',
    'kanban_delete_task',
    # Workflow / memory bookkeeping
    'state',
    'update_tasks',
    'save_plan',
    'use_skill',
    'remember',
    'recall',
    'recall_sessions',
    'forget_memory',
    # A monitor attach/detach/list only inspects a background job
    'monitor',
})


class PostForceStopSupervisor:
    """Batch-granularity supervisor for post-force-stop tool batches."""

    def __init__(self, max_offending_batches: int = POST_FORCE_STOP_MAX_BATCHES,
                 rearm_batches: int = POST_FORCE_STOP_REARM_BATCHES,
                 neutral_tools: Optional[Iterable[str]] = None) -> None:
        self.max_offending_batches = max(1, int(max_offending_batches))
        self.rearm_batches = max(1, int(rearm_batches))
        self.neutral_tools = frozenset(
            NEUTRAL_TOOLS if neutral_tools is None else neutral_tools)
        self.trigger_key: Optional[str] = None
        self.offending_batches = 0
        self.judged_batches = 0
        self.injections = 0
        # The batch during which the stop was injected is not judged: the model
        # produced it before it could read the instruction.
        self._skip_next_batch = False
        self.active = False

    # -- lifecycle -------------------------------------------------------
    def on_force_stop(self, trigger_key: Optional[str]) -> None:
        """Record the offending ``tool|args`` key and (re-)arm supervision.

        ``judged_batches`` restarts here, so the next injection becomes
        possible only after ``rearm_batches`` further judged batches.
        """
        self.trigger_key = trigger_key
        self.offending_batches = 0
        self.judged_batches = 0
        self.injections += 1
        self._skip_next_batch = True
        self.active = True

    def should_inject_force_stop(self) -> bool:
        """True when a force-stop instruction may be injected now.

        The first stop is always allowed. Afterwards the loop must judge at
        least ``rearm_batches`` batches (neutral bookkeeping batches do not
        count) before a second instruction can be injected, so a loop that
        resumes after the stop is warned again instead of running silently to
        ``max_tool_iterations``.
        """
        if not self.active:
            return True
        return self.judged_batches >= self.rearm_batches

    # -- evaluation ------------------------------------------------------
    def evaluate_batch(self, batch_keys: Sequence[str],
                       repeated_keys: Iterable[str] = (),
                       tool_names: Optional[Sequence[str]] = None) -> bool:
        """Judge one completed tool batch.

        Args:
            batch_keys:    ``tool|args`` keys issued in this batch.
            repeated_keys: keys already known to repeat (window count at or above
                the loop detector's threshold). A model that swaps to a *new*
                repeated pattern after the stop is still looping, so it counts as
                offending even though it no longer matches ``trigger_key``. This
                preserves the old protection against "loop on something else"
                without killing genuinely varied work.
            tool_names:    tool name per batch entry. When omitted, names are
                derived from the keys (``"tool|args"``). An all-neutral batch
                is skipped: it neither counts nor resets, because bookkeeping
                calls cannot advance the work and must not launder a loop.

        A batch counts as offending only when *every* call in it is part of
        the loop (the trigger key or a key that is already repeating). A batch
        that mixes a repeat with a fresh call -- real work -- resets the
        counter: the agent is making progress, and killing it there is the
        false positive this supervisor exists to avoid.

        Returns ``True`` when the turn must be terminated.
        """
        if not self.active:
            return False

        if self._skip_next_batch:
            # Batch during which the stop was injected -- not the model's answer.
            self._skip_next_batch = False
            return False

        keys = list(batch_keys or ())
        if tool_names is None:
            names = [key.split('|', 1)[0] for key in keys]
        else:
            names = list(tool_names)
        if names and all(name in self.neutral_tools for name in names):
            # Bookkeeping only: cannot advance the work, so it is neither
            # compliance nor a repeat. Skip without judging.
            return False

        self.judged_batches += 1
        repeated = set(repeated_keys or ())
        offending_keys = {
            key for key in keys
            if key == self.trigger_key or key in repeated
        }
        if offending_keys and offending_keys >= set(keys):
            self.offending_batches += 1
        else:
            # Behaviour changed, or a repeat arrived alongside fresh work:
            # the agent is progressing, so the suspicion is cleared.
            self.offending_batches = 0

        return self.offending_batches >= self.max_offending_batches

    # -- diagnostics -----------------------------------------------------
    def describe(self) -> str:
        return (
            f"offending_batches={self.offending_batches}"
            f"/{self.max_offending_batches}"
            f" judged_batches={self.judged_batches}"
            f" injections={self.injections}"
        )


def tool_call_key(fn_name: str, args) -> str:
    """Stable ``tool|args`` key, matching the loop detector's format."""
    if args is None:
        return f"{fn_name}|"
    try:
        return f"{fn_name}|{json.dumps(args, sort_keys=True, default=str)}"
    except (TypeError, ValueError):
        return f"{fn_name}|"


def batch_keys_from_records(records: Iterable[Sequence]) -> list[str]:
    """Build ``tool|args`` keys from ``(tc, fn_name, args, pt)`` records."""
    keys: list[str] = []
    for rec in records:
        try:
            fn_name, args = rec[1], rec[2]
        except (IndexError, TypeError):
            continue
        keys.append(tool_call_key(fn_name, args))
    return keys
