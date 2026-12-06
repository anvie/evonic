"""SSH read guard: the decision model complements HMADS/DMSS for bash and runpy."""
from unittest.mock import MagicMock, patch

import pytest

from backend.tools.lib.safety_pipeline import SafetyPipeline, verdict_provenance

# No literal ".ssh" or key filename, so HMADS alone rates it safe.
INDIRECT_READ = "cd ~ && cat .ss[h]/conf*"


def _runner(value):
    runner = MagicMock()
    runner.decide.return_value = value
    return patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner), runner


def _check(code, tool_type="bash"):
    return SafetyPipeline().check(code, tool_type)


def test_hmads_alone_misses_the_indirect_read():
    assert _check(INDIRECT_READ)["level"] == "safe"


@pytest.mark.parametrize("tool_type", ["bash", "python"])
def test_decision_model_raises_an_indirect_ssh_read_to_approval(tool_type):
    patched, runner = _runner({"reads_ssh": True})
    with patched:
        result = _check(INDIRECT_READ, tool_type)

    assert runner.decide.call_args[0][0] == "safety.ssh_read"
    assert result["level"] == "requires_approval" and result["requires_approval"] is True
    assert "ssh_access" in result["blocked_patterns"]
    assert result["approval_info"]["risk_level"] == "high"
    assert result["decision_source"] == "ssh_read_guard"
    provenance = verdict_provenance(result)
    assert (provenance["source"], provenance["level"]) == ("dmss", "requires_approval")


@pytest.mark.parametrize("answer", [None, {"reads_ssh": False}])
def test_no_decision_model_or_a_negative_answer_leaves_the_verdict_alone(answer):
    patched, _ = _runner(answer)
    with patched:
        assert _check(INDIRECT_READ)["level"] == "safe"


def test_a_failing_guard_never_blocks_the_command():
    runner = MagicMock()
    runner.decide.side_effect = RuntimeError("boom")
    with patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner):
        assert _check(INDIRECT_READ)["level"] == "safe"


def test_stricter_verdicts_skip_the_model_call():
    patched, runner = _runner({"reads_ssh": True})
    with patched:
        result = _check("cat ~/.ssh/id_rsa")
    assert result["level"] in {"requires_approval", "dangerous"}
    runner.decide.assert_not_called()


def test_other_tool_types_are_out_of_scope():
    patched, runner = _runner({"reads_ssh": True})
    with patched:
        assert _check(INDIRECT_READ, "read_file")["level"] == "safe"
    runner.decide.assert_not_called()


def test_profile_is_seeded_active_without_a_model():
    from models.db import db
    db._init_tables()
    profile = db.get_decision_profile("safety.ssh_read")
    assert profile["enabled"] and profile["mode"] == "enforce" and profile["primary_model_id"] == ""
