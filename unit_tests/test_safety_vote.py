"""The HMADS / DMSS vote: pure helpers and the confidence rule through the pipeline."""
import pytest

from backend.tools.lib.safety_pipeline import (
    _GuardVote, _raise_for_credential_guard, _vote, _without_ssh_matches,
)


def _verdict(level, **extra):
    return {"level": level, "score": 0, "reasons": [], "blocked_patterns": [],
            "requires_approval": level == "requires_approval", "approval_info": None, **extra}


@pytest.mark.parametrize("model,hmads,winner", [
    ("safe", "dangerous", "dangerous"),
    ("dangerous", "safe", "dangerous"),
    ("requires_approval", "warning", "requires_approval"),
    ("warning", "requires_approval", "requires_approval"),
    ("safe", "safe", "safe"),
])
def test_below_the_bar_the_stricter_verdict_wins(model, hmads, winner):
    result = _vote(_verdict(model), _verdict(hmads), {"model_confidence": 0.5})
    assert result["level"] == winner
    assert result["decision_source"] == "vote"
    assert result["decim_safety"]["model_level"] == model and result["decim_safety"]["hmads_level"] == hmads


def test_a_tie_goes_to_hmads_with_its_reasons():
    hmads = _verdict("requires_approval", reasons=["Git add all files"])
    result = _vote(_verdict("requires_approval", reasons=["Command Safety requires manual approval."]), hmads, {})
    assert result["reasons"] == ["Git add all files"]


def test_the_guard_vote_confidence_bar():
    assert _GuardVote([], 0.9).confident(0.9) and not _GuardVote([], 0.89).confident(0.9)
    assert not _GuardVote([], None).confident(0.9)


def test_without_ssh_matches_keeps_other_findings_and_user_rules():
    det = {"level": "dangerous", "score": 26, "reasons": ["ssh dir", "rm"], "blocked_patterns": ["ssh_access", "file_destruction"],
           "matched_patterns": [
               {"category": "ssh_access", "weight": 14, "description": "ssh dir", "user_defined": False},
               {"category": "file_destruction", "weight": 10, "description": "rm", "user_defined": False},
               {"category": "ssh_access", "weight": 8, "description": "mine", "user_defined": True}]}
    out = _without_ssh_matches(det, "code")
    assert out["score"] == 12 and out["blocked_patterns"] == ["file_destruction"]
    assert out["reasons"] == ["rm"] and out["level"] == "requires_approval"
    assert [m["description"] for m in out["matched_patterns"]] == ["rm", "mine"]
    assert _without_ssh_matches({"matched_patterns": [], "score": 3}, "code") == {"matched_patterns": [], "score": 3}


def test_raise_for_credential_guard_only_raises():
    flagged = _GuardVote(["credential_access"], 0.5)
    assert _raise_for_credential_guard(_verdict("safe"), flagged)["level"] == "requires_approval"
    assert _raise_for_credential_guard(_verdict("warning"), flagged)["level"] == "requires_approval"
    assert _raise_for_credential_guard(_verdict("dangerous"), flagged)["level"] == "dangerous"
    assert _raise_for_credential_guard(_verdict("safe"), _GuardVote([], 0.99))["level"] == "safe"
    assert _raise_for_credential_guard(_verdict("safe"), None)["level"] == "safe"
