"""The safety.command_guard profile inside the parallel HMADS / DMSS vote."""
import threading
from unittest.mock import MagicMock, patch

import pytest

from backend.command_guard import GuardOutcome, KEY
from backend.tools.lib.decim_safety import DecimSettings
from backend.tools.lib.safety_pipeline import SafetyPipeline, verdict_provenance

# No literal ".ssh" or key filename, so HMADS alone rates it safe.
INDIRECT = "d=.ss; cat ~/${d}h/conf*"
# HMADS alone rates a bare path mention dangerous (any .ssh path matches).
PATH_ONLY = "echo ~/.ssh/id_ed25519"


def _guard(reads=False, overwrite=False, confidence=0.98):
    flags = ("credential_access",) if reads or overwrite else ()
    runner = MagicMock(return_value=GuardOutcome(True, "enforce", decision="allow", flagged=flags, credential_confidence=confidence,
                                                ssh_clear=not flags and confidence >= .9))
    return patch("backend.command_guard.evaluate", runner), runner


def _pipeline():
    pipeline = SafetyPipeline()
    pipeline._command_guard_profile = lambda: {"profile_key": KEY, "mode": "enforce"}
    pipeline._safety_command_profile = lambda: None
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
    none.return_value = None
    with patch("backend.command_guard.evaluate", none):
        assert _check(PATH_ONLY)["level"] == "dangerous"


@pytest.mark.parametrize("tool_type", ["bash", "python"])
@pytest.mark.parametrize("confidence", [0.98, 0.4])
def test_a_read_raises_to_approval_at_any_confidence(tool_type, confidence):
    patched, runner = _guard(reads=True, confidence=confidence)
    with patched:
        result = _check(INDIRECT, tool_type)

    assert runner.call_args.args[1]["profile_key"] == KEY
    assert runner.call_args.args[2:4] == (INDIRECT, tool_type)
    assert result["level"] == "requires_approval" and result["requires_approval"] is True
    assert result["decision_source"] == "command_guard"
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
    assert "ssh_access" in result["blocked_patterns"]  # compound input retains both findings
    assert "privilege_escalation" in result["blocked_patterns"]


def test_a_failing_guard_abstains():
    runner = MagicMock()
    runner.side_effect = RuntimeError("boom")
    with patch("backend.command_guard.evaluate", runner):
        assert _check(INDIRECT)["level"] == "safe"
        assert _check(PATH_ONLY)["level"] == "dangerous"


def test_a_verdict_that_is_already_stricter_is_not_lowered_or_relabelled():
    patched, _ = _guard(reads=True)
    with patched:
        result = _check("sudo rm -rf /")
    assert result["level"] == "dangerous"
    assert result["decision_source"] != "command_guard"


def test_other_tool_types_are_out_of_scope():
    patched, runner = _guard(reads=True)
    with patched:
        assert _check(INDIRECT, "read_file")["level"] == "safe"
    runner.assert_not_called()


def test_a_flagged_guard_raises_even_a_confident_dmss_allow():
    pipeline = _pipeline()
    pipeline._decim_resolver = MagicMock()
    patched, _ = _guard(reads=True)
    with patched:
        result = _check(INDIRECT, pipeline=pipeline, settings=DecimSettings(enabled=True, mode="enforce"))
    assert result["level"] == "requires_approval"
    pipeline._decim_resolver.resolve.assert_not_called()


def test_hmads_and_the_combined_guard_run_in_parallel():
    pipeline = _pipeline()
    barrier = threading.Barrier(2, timeout=3)
    original = pipeline._timed_deterministic

    def det(*args):
        barrier.wait()
        return original(*args)

    def guard(*args):
        barrier.wait()
        return GuardOutcome(True, "enforce", decision="allow")

    pipeline._timed_deterministic = det
    with patch("backend.command_guard.evaluate", side_effect=guard) as runner:
        assert _check("echo hi", pipeline=pipeline)["level"] == "safe"
        runner.assert_called_once()
