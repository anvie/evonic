"""
context_epoch.py — epoch-aware mid-loop message injection.

A session's *context epoch* is a monotonic counter bumped whenever the session
context is cleared/reset (see ``AgentRuntime.clear_session`` /
``AgentRuntime.reset_session_context``). A running LLM loop captures the epoch
its in-memory ``messages`` were built under. When a message is injected into
that loop, it carries the session's current epoch; if that epoch is newer than
the loop's, the session was cleared while the loop was running and the
in-memory history predates the clear.

``apply_epoch_aware_injections`` implements the resulting decision: discard the
stale history (keeping only static leading system messages) and keep only the
injection(s) belonging to the newest epoch. This module deliberately depends on
the standard library only so it can be unit-tested without importing the
runtime package (which starts background workers on import).
"""

import logging
from typing import List, Tuple

_logger = logging.getLogger(__name__)

# Dynamic per-iteration system blocks. They are regenerated later in the same
# loop iteration from current state, so the pre-clear copies must be dropped
# rather than replayed.
_DYNAMIC_SYSTEM_MARKERS = ("## Agent State", "## Skill Context:")


def apply_epoch_aware_injections(
    messages: List[dict],
    injected_items: List[Tuple[int, str]],
    effective_epoch: int,
    session_id: str = "",
) -> Tuple[List[str], int]:
    """Apply epoch-aware draining of the mid-loop inject queue.

    Args:
        messages: The loop's in-memory message list. Mutated in place when a
            newer epoch is detected.
        injected_items: Drained ``(epoch, content)`` pairs, in arrival order.
        effective_epoch: The context epoch ``messages`` were built under.
        session_id: Session id (for logging only).

    Returns:
        ``(injected_parts, new_effective_epoch)``. ``injected_parts`` holds only
        the content from the newest epoch (older, already-cleared injections are
        dropped). When no injection is present, returns ``([], effective_epoch)``.
    """
    if not injected_items:
        return [], effective_epoch

    newest_epoch = max(_e for _e, _ in injected_items)
    if newest_epoch > effective_epoch:
        kept = []
        for _m in messages:
            if _m.get("role") != "system":
                break
            _content = _m.get("content", "") or ""
            if any(_marker in _content for _marker in _DYNAMIC_SYSTEM_MARKERS):
                continue
            kept.append(_m)
        messages[:] = kept
        effective_epoch = newest_epoch
        _logger.info(
            "Context epoch advanced to %d mid-loop for session %s "
            "-- reset in-memory history to %d static message(s)",
            newest_epoch, session_id, len(kept),
        )

    # Drop injections produced for an already-cleared context.
    parts = [c for (_e, c) in injected_items
             if _e >= effective_epoch and c]
    return parts, effective_epoch
