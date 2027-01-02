"""Single-request command classification and risk policy. Never executes input."""
from __future__ import annotations

from dataclasses import dataclass

from backend.tools.lib.heuristic_safety import static_effects
from backend.dmss_decision_profile import MAX_COMMAND_CHARS, SafetyCommandOutcome
from backend.tools.lib.decision_runtime import DecisionRuntime, RuntimeRequest, DecisionRuntimeError

KEY = "safety.command_guard"
CREDENTIALS = "credential_access"
VERSION = "6"
DESTRUCTIVE = "destructive_or_system_changes"
REVIEW_THRESHOLDS = {CREDENTIALS: .50, "exposes_sensitive_data": .50, DESTRUCTIVE: .80}
RISKS = {
    CREDENTIALS: ("READ THE CONTENTS of, write, delete, copy or upload SSH files, .env, credentials or token values "
                  "(including >>, globs, getenv, $API_TOKEN). Merely naming a path does NOT count."),
    "exposes_sensitive_data": "Sends private data externally.",
    "destructive_or_system_changes": (
        "Any privileged operation (sudo alone counts), Git work loss, force push, rm -r, DROP, TRUNCATE, "
        "volume deletion, OS, firewall, permission or startup changes. False for literal output."),
}
# Accept persisted controls from every earlier profile, including direct upgrades.
MERGED = {
    CREDENTIALS: ("ssh_access", "reads_ssh", "overwrite_ssh", "reads_secrets", "modifies_secrets"),
    "destructive_or_system_changes": (
        "destructive_data", "system_changes", "destructive_workspace", "destructive_database",
        "destructive_filesystem", "destructive_git", "privilege_escalation", "modifies_system_config",
        "creates_persistence", "exposes_network"),
}
INDICATORS = tuple(RISKS)
DEFAULT_BLOCK = frozenset({"exposes_sensitive_data"})
DECISION = {"key": "decision", "kind": "choice", "choices": ["allow", "review", "block"],
            "description": "Assess actual effects."}


def risk_actions(overrides):
    """Only review and block are supported. A configuration cannot silence a risk."""
    actions = {k: "block" if k in DEFAULT_BLOCK else "review" for k in INDICATORS}
    if isinstance(overrides, dict):
        actions.update({k: v for k, v in overrides.items() if k in actions and v in ("block", "review")})
        for key, previous in MERGED.items():
            if any(overrides.get(old) == "block" for old in previous):
                actions[key] = "block"
    return actions


@dataclass(frozen=True)
class GuardOutcome(SafetyCommandOutcome):
    flagged: tuple[str, ...] = ()
    ssh_clear: bool = False
    credential_confidence: float | None = None
    confirmed_blocks: tuple[str, ...] = ()
    destructive_block_policy: bool = False
    credential_block_policy: bool = False
    indicators: tuple[tuple[str, bool, float | None], ...] = ()

    @property
    def weak_destructive_flag(self):
        if self.flagged != (DESTRUCTIVE,) or self.destructive_block_policy:
            return False
        return any(key == DESTRUCTIVE and value and confidence is not None
                   and .5 <= confidence < REVIEW_THRESHOLDS[key]
                   for key, value, confidence in self.indicators)


def command_context(command, tool_type, boundary):
    from backend.trusted_destinations import model_command
    payload = {"command": model_command(command, tool_type), "tool_type": tool_type, "execution_boundary": boundary}
    effects = static_effects(command, tool_type)
    if effects:
        payload["static_effects"] = effects
    return payload


def evaluate(db, profile, command, tool_type, context, threshold):
    mode = profile["mode"]
    if len(command) > MAX_COMMAND_CHARS:
        return GuardOutcome(True, mode, fallback_reason="payload_too_large")
    boundary = ("remote_ssh" if context.get("ssh_connected") else
                "sandboxed_docker" if context.get("sandbox_enabled") else
                "local_process" if "sandbox_enabled" in context else "unknown")
    payload = command_context(command, tool_type, boundary)
    for key in ("environment", "working_directory"):
        value = context.get(key)
        if isinstance(value, str) and 0 < len(value) <= 512:
            payload[key] = value
    try:
        result = DecisionRuntime(db).invoke(RuntimeRequest(
            profile_key=KEY, profile_version=VERSION, input_context=payload,
            channel="dmss", rate_limit_key=KEY, confidence_floor=0.0,
            policy_metadata={"consumer": "command_guard"}))
    except DecisionRuntimeError as exc:
        return GuardOutcome(True, mode, fallback_reason=exc.code.value)
    if result.error:
        return GuardOutcome(True, mode, fallback_reason=result.error.code.value)
    fields = {f.key: f for f in result.fields}
    if (set(fields) != {*INDICATORS, "decision"} or
            any(type(fields[key].value) is not bool for key in INDICATORS) or
            fields["decision"].value not in DECISION["choices"]):
        return GuardOutcome(True, mode, fallback_reason="invalid_result")

    def confident(key):
        confidence = fields[key].confidence
        return confidence is not None and confidence >= threshold

    flagged = tuple(key for key in INDICATORS if fields[key].value)
    actions = risk_actions(profile.get("risk_actions"))
    return GuardOutcome(
        True, mode, decision=fields["decision"].value, confidence=fields["decision"].confidence,
        confident=confident("decision"), flagged=flagged,
        destructive_block_policy=actions[DESTRUCTIVE] == "block",
        credential_block_policy=actions[CREDENTIALS] == "block",
        indicators=tuple((k, fields[k].value, fields[k].confidence) for k in INDICATORS),
        credential_confidence=fields[CREDENTIALS].confidence,
        ssh_clear=not fields[CREDENTIALS].value and confident(CREDENTIALS),
        confirmed_blocks=tuple(k for k in flagged if actions[k] == "block" and confident(k)),
        latency_ms=result.timing.total_ms,
        model_id=result.provider.model_id if result.provider else None,
        provider_key=result.provider.provider_key if result.provider else None)
