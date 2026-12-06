"""Clearing an execute-mode task list when the user's new message moved on."""
from unittest.mock import MagicMock, patch

import pytest

from backend.agent_runtime.task_relevance import maybe_clear_stale_tasks
from backend.agent_state import AgentState

MESSAGE = "please write a poem about autumn leaves"


def _ms(mode="execute", tasks=("add upload tests", "update api docs")):
    ms = AgentState(mode=mode)
    ms.update_tasks("set", tasks=list(tasks))
    return ms


def _runner(value):
    runner = MagicMock()
    runner.decide.return_value = value
    return patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner), runner


def test_clear_verdict_empties_the_task_list():
    ms = _ms()
    patched, runner = _runner({"action": "clear"})
    with patched:
        assert maybe_clear_stale_tasks(ms, MESSAGE) == 2
    assert ms.tasks == []
    key, context = runner.decide.call_args[0]
    assert key == "agent.task_relevance" and context["user_text"] == MESSAGE
    assert context["task_status"] == ["pending: add upload tests", "pending: update api docs"]


@pytest.mark.parametrize("answer", [{"action": "keep"}, None])
def test_keep_or_no_model_leaves_the_tasks(answer):
    ms = _ms()
    patched, _ = _runner(answer)
    with patched:
        assert maybe_clear_stale_tasks(ms, MESSAGE) == 0
    assert len(ms.tasks) == 2


def test_a_failing_profile_keeps_the_tasks():
    runner = MagicMock()
    runner.decide.side_effect = RuntimeError("boom")
    ms = _ms()
    with patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner):
        assert maybe_clear_stale_tasks(ms, MESSAGE) == 0
    assert len(ms.tasks) == 2


def _goal_ms():
    ms = _ms()
    ms.active_goal = {"id": "g", "title": "Ship it"}
    return ms


def _done_ms():
    ms = _ms()
    ms.update_tasks("set", tasks=[{"text": "finished work", "status": "done"}])
    return ms


@pytest.mark.parametrize("ms,text,kwargs", [
    (_ms(mode="plan"), MESSAGE, {}),                       # plan-mode list is mid-draft
    (_done_ms(), MESSAGE, {}),                             # nothing open
    (AgentState(mode="execute"), MESSAGE, {}),             # no tasks at all
    (_goal_ms(), MESSAGE, {}),                             # a /goal owns its tasks
    (_ms(), MESSAGE, {"cmp_switched": True}),              # CMP already gave the turn its own list
    (_ms(), MESSAGE, {"is_approval": True}),
    (_ms(), "coba lagi", {}),                              # too short to carry a new subject
    (_ms(), "[System/Task] run the nightly report now", {}),
    (_ms(), "", {}),
])
def test_ineligible_turns_never_consult_the_model(ms, text, kwargs):
    patched, runner = _runner({"action": "clear"})
    before = list(ms.tasks)
    with patched:
        assert maybe_clear_stale_tasks(ms, text, **kwargs) == 0
    runner.decide.assert_not_called()
    assert ms.tasks == before
