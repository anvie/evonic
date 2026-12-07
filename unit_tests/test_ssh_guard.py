"""The safety.ssh_guard profile inside the parallel HMADS / DMSS vote."""
import time
from unittest.mock import MagicMock, patch

import pytest

from backend.agent_decisions import BuiltinDecision
from backend.tools.lib.decim_safety import DecimDecision, DecimResolution, DecimSettings
from backend.tools.lib.safety_pipeline import SafetyPipeline, verdict_provenance

# No literal ".ssh" or key filename, so HMADS alone rates it safe.
INDIRECT = "cd ~ && cat .ss[h]/conf*"
# HMADS alone rates a bare path mention dangerous (any .ssh path matches).
PATH_ONLY = "echo ~/.ssh/id_ed25519"


def _guard(reads=False, overwrite=False, confidence=0.98):
    runner = MagicMock()
    runner.decide_detailed.return_value = BuiltinDecision(
        {"reads_ssh": reads, "overwrite_ssh": overwrite}, confidence)
    return patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner), runner


def _pipeline():
    pipeline = SafetyPipeline()
    pipeline._safety_command_profile = lambda: None  # isolate from the dev database
    pipeline._record = lambda *a, **k: None
    return pipeline


OFF = DecimSettings(enabled=False)


def _check(code, tool_type="bash", pipeline=None, settings=OFF):
    return (pipeline or _pipeline()).check(code, tool_type, decim_settings=settings)


def test_hmads_alone_misses_the_indirect_read_and_flags_a_bare_path():
    patched, _ = _guard()
    with patched:
        assert _check(INDIRECT)["level"] == "safe"
    none = MagicMock()
    none.decide_detailed.return_value = None
    with patch("backend.agent_decisions.get_builtin_decision_runner", return_value=none):
        assert _check(PATH_ONLY)["level"] == "dangerous"


@pytest.mark.parametrize("tool_type", ["bash", "python"])
@pytest.mark.parametrize("confidence", [0.98, 0.4])
def test_a_read_raises_to_approval_at_any_confidence(tool_type, confidence):
    patched, runner = _guard(reads=True, confidence=confidence)
    with patched:
        result = _check(INDIRECT, tool_type)

    assert runner.decide_detailed.call_args[0][0] == "safety.ssh_guard"
    assert runner.decide_detailed.call_args.kwargs["confidence_floor"] == 0.0
    assert result["level"] == "requires_approval" and result["requires_approval"] is True
    assert result["decision_source"] == "ssh_guard"
    assert "read" in result["reasons"][-1]
    provenance = verdict_provenance(result)
    assert (provenance["source"], provenance["level"]) == ("guard", "requires_approval")


def test_an_overwrite_raises_to_approval():
    patched, _ = _guard(overwrite=True)
    with patched:
        result = _check(INDIRECT)
    assert result["level"] == "requires_approval"
    assert "overwrite" in result["reasons"][-1]


def test_a_confident_negative_outvotes_the_hmads_ssh_match():
    patched, _ = _guard(confidence=0.98)
    with patched:
        result = _check(PATH_ONLY)
    assert result["level"] == "safe"
    assert result["ssh_matches_dropped"] == ["ssh_access", "ssh_key"]


def test_a_hesitant_negative_leaves_hmads_in_charge():
    patched, _ = _guard(confidence=0.6)
    with patched:
        assert _check(PATH_ONLY)["level"] == "dangerous"


def test_a_confident_negative_never_touches_non_ssh_findings():
    patched, _ = _guard(confidence=0.98)
    with patched:
        result = _check("echo ~/.ssh/id_rsa; sudo rm -rf /tmp/build")
    assert result["level"] != "safe"
    assert "ssh_access" not in result["blocked_patterns"]
    assert "privilege_escalation" in result["blocked_patterns"]


def test_a_failing_guard_abstains():
    runner = MagicMock()
    runner.decide_detailed.side_effect = RuntimeError("boom")
    with patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner):
        assert _check(INDIRECT)["level"] == "safe"
        assert _check(PATH_ONLY)["level"] == "dangerous"


def test_a_verdict_that_is_already_stricter_is_not_lowered_or_relabelled():
    patched, _ = _guard(reads=True)
    with patched:
        result = _check("sudo rm -rf /")
    assert result["level"] == "dangerous"
    assert result["decision_source"] != "ssh_guard"


def test_other_tool_types_are_out_of_scope():
    patched, runner = _guard(reads=True)
    with patched:
        assert _check(INDIRECT, "read_file")["level"] == "safe"
    runner.decide_detailed.assert_not_called()


class _Resolver:
    """A legacy DMSS provider that answers after a delay."""

    def __init__(self, decision, confidence, delay=0.0):
        self.args = (decision, confidence, delay)

    def resolve(self, code, tool_type, agent_context, settings):
        decision, confidence, delay = self.args
        time.sleep(delay)
        return DecimResolution(True, DecimDecision(decision, confidence, "m", "systemone", "decim-v1", "c", 5),
                               confident=confidence >= settings.minimum_confidence)


def test_a_flagged_guard_raises_even_a_confident_dmss_allow():
    pipeline = _pipeline()
    pipeline._decim_resolver = _Resolver("allow", 0.99)
    patched, _ = _guard(reads=True)
    with patched:
        result = _check(INDIRECT, pipeline=pipeline, settings=DecimSettings(enabled=True, mode="enforce"))
    assert result["level"] == "requires_approval"


def test_hmads_dmss_and_the_guard_run_in_parallel():
    pipeline = _pipeline()
    pipeline._decim_resolver = _Resolver("allow", 0.99, delay=0.3)
    runner = MagicMock()

    def slow(*args, **kwargs):
        time.sleep(0.3)
        return BuiltinDecision({"reads_ssh": False, "overwrite_ssh": False}, 0.98)
    runner.decide_detailed.side_effect = slow
    started = time.perf_counter()
    with patch("backend.agent_decisions.get_builtin_decision_runner", return_value=runner):
        _check("echo hi", pipeline=pipeline, settings=DecimSettings(enabled=True, mode="enforce"))
    assert time.perf_counter() - started < 0.55  # sequentially this would take 0.6s+
