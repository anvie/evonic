"""Clear an agent's open task list when the user's new message has moved on.

The list is rendered into every LLM call and auto-activated by write tools, so
a plan left over from unrelated work misdirects the next turn.  The
``agent.task_relevance`` Decision Profile judges the new message against the
open tasks; any missing or unusable answer keeps the tasks, as before.
"""
from __future__ import annotations

import logging

_LOG = logging.getLogger(__name__)
PROFILE_KEY = "agent.task_relevance"
# Too short to express a new subject ("ok", "coba lagi"): never worth a clear.
_SHORT_MSG_MAX_WORDS = 2
_OPEN_STATUSES = {"pending", "in_progress"}


def maybe_clear_stale_tasks(ms, user_text: str, *, cmp_switched: bool = False,
                            is_approval: bool = False) -> int:
    """Clear ``ms.tasks`` when the decision model says the new message moved on.

    Returns the number of tasks removed (0 when kept or on any failure).  Only
    an execute-mode list with open tasks is judged: a plan-mode list is still
    being drafted, an active ``/goal`` owns its tasks, and a CMP branch/return
    already gave the turn its own list.
    """
    text = (user_text or "").strip()
    if (ms is None or cmp_switched or is_approval or ms.mode != "execute" or ms.active_goal
            or not any(t.get("status") in _OPEN_STATUSES for t in ms.tasks)
            or len(text.split()) <= _SHORT_MSG_MAX_WORDS or text.startswith("[System/Task]")):
        return 0
    try:
        from backend.agent_decisions import get_builtin_decision_runner, task_relevance_input
        path = ((ms.cmp or {}).get("paths") or {}).get((ms.cmp or {}).get("active_id")) or {}
        verdict = get_builtin_decision_runner().decide(
            PROFILE_KEY, task_relevance_input(text, ms.tasks, path.get("title"), path.get("goal")))
    except Exception:
        _LOG.debug("task relevance profile unavailable; keeping tasks", exc_info=True)
        return 0
    if not verdict or verdict.get("action") != "clear":
        return 0
    removed = ms.clear_tasks()
    _LOG.info("task_relevance: cleared %d stale task(s)", removed)
    return removed
