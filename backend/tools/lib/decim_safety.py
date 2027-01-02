"""Provider-neutral Decim Safety decision resolution.

Decim is the *decision model* layer: this module owns the optional remote
decision integration and deliberately keeps it outside of HMADS.  A valid,
confident Decim result may govern the source-aware safety pipeline; every
failure yields a typed fallback reason so the deterministic HMADS pipeline keeps
its exact existing behaviour.

Only a small, versioned policy packet is sent to a provider.  In particular no
agent context, environment values, credentials, or conversation data leaves this
process.  DMSS references a registered *decision* model; the endpoint and
credentials come from that model's provider, and the telemetry and health
surfaces stay provider-neutral and never echo them.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import math
import re
import socket
import time
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from backend.services.secret_redaction import redact_text

logger = logging.getLogger(__name__)

POLICY_VERSION = "decim-v1"
SCOPED_TOOL_TYPES = frozenset({"bash", "python"})
VALID_MODES = frozenset({"off", "shadow", "enforce"})
VALID_CHOICES = frozenset({"allow", "review", "block"})
# Protocol adapters DMSS can speak; a selected model's provider must use one.
DMSS_ADAPTER_KEYS = frozenset({"systemone.questions.v1"})
MAX_RESPONSE_BYTES = 64 * 1024

# Obvious secret-bearing markers.  When any of these is present the payload is
# *not* sent to a provider (redaction could change executable semantics), and the
# caller falls back to deterministic safety with reason ``sensitive_payload``.
#
# The name of a shell credential variable is an *identifier*, not a bare keyword:
# ``PGPASSWORD=``, ``MYSQL_PWD=``, ``NPM_TOKEN=``, ``DOCKER_PASSWORD=``,
# ``AWS_SECRET_ACCESS_KEY=``.  A ``\b`` anchor before the keyword never fires on
# those (the boundary sits before ``PG``), so identifier characters are allowed
# on both sides of it.  Over-matching is safe here by construction: a false
# positive only routes the payload to the deterministic checker instead of the
# provider, whereas a false negative ships a live secret to a third party.
_SECRET_PATTERN = re.compile(
    r"(?ix)(?:"
    r"(?<![a-z0-9])[a-z0-9_.-]*(?:api[_-]?key|token|password|passwd|pwd|secret|"
    r"authorization|credential)[a-z0-9_.-]*\s*(?:=|:)\s*"
    r"|\b(?:sk|ghp|gho|github_pat|glpat|npm|xox[baprs])[_-][a-z0-9_-]{12,}"
    r"|-----BEGIN [A-Z ]+PRIVATE KEY-----"
    r"|\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@/]+@"
    r")"
)

__all__ = [
    "POLICY_VERSION",
    "SCOPED_TOOL_TYPES",
    "VALID_MODES",
    "DMSS_ADAPTER_KEYS",
    "DecimSettings",
    "DecimDecision",
    "DecimResolution",
    "DecimSafetyProvider",
    "DecimProviderError",
    "SystemOneDecisionProvider",
    "DecimCircuitBreaker",
    "DecimSafetyResolver",
    "load_decim_settings",
    "validate_decim_settings",
    "save_decim_settings",
    "build_policy_packet",
    "fingerprint_code",
    "get_decim_safety_resolver",
    "reset_decim_safety_resolver",
]


@dataclass(frozen=True)
class DecimSettings:
    """Provider-neutral operational settings for Decim Safety."""

    enabled: bool = False
    mode: Literal["off", "shadow", "enforce"] = "off"
    # Registry id of the decision model DMSS consults.  Its provider owns the
    # endpoint, credentials and protocol adapter.  Empty means unconfigured.
    model_id: str = ""
    request_timeout_ms: int = 1500
    minimum_confidence: float = 0.90
    max_payload_chars: int = 12000
    circuit_breaker_failures: int = 3
    circuit_breaker_cooldown_seconds: int = 60
    record_enforce_events: bool = False
    # When true, HMADS still scores every scoped command in enforce mode and its
    # verdict can only raise (never lower) the DMSS severity.  Off by default so
    # the model-first design documented in the release notes stays the default.
    hmads_floor: bool = False
    retention_days: int = 30


@dataclass(frozen=True)
class DecimDecision:
    """A normalized, locally validated provider decision."""

    decision: Literal["allow", "review", "block"]
    confidence: float
    model_id: str | None
    provider_key: str
    policy_version: str
    correlation_id: str | None
    latency_ms: int
    # Optional provider-supplied explanation of the choice.  The provider is
    # untrusted, so consumers must treat this as data (bound + sanitize before
    # display); ``None`` when the response carries no explanation.
    reason: str | None = None


@dataclass(frozen=True)
class DecimResolution:
    """The outcome of one optional provider attempt.

    ``decision`` is present only after local validation accepts every part of the
    provider result.  Consumers must use deterministic safety otherwise.
    ``confident`` is False for a valid decision below ``minimum_confidence``:
    it is a vote to weigh against HMADS, not a final answer.
    """

    attempted: bool
    decision: DecimDecision | None = None
    fallback_reason: str | None = None
    correlation_id: str | None = None
    confident: bool = True


class DecimSafetyProvider(Protocol):
    """Typed adapter contract implemented by concrete provider adapters."""

    key: str

    def decide(self, packet: dict[str, Any], settings: DecimSettings, route: Any) -> DecimDecision:
        """Return a normalized decision or raise a provider/transport error.

        ``route`` is the model's ``ResolvedModelRoute``: endpoint and
        credentials come from the registry, never from DMSS settings.
        """


class DecimProviderError(RuntimeError):
    """An expected, non-sensitive provider failure category."""

    def __init__(self, category: str):
        self.category = category
        super().__init__(category)


# ---------------------------------------------------------------------------
# Settings loading / validation
# ---------------------------------------------------------------------------

def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _setting(key: str, default: str) -> str:
    """Read a setting without making Decim a required DB dependency."""
    try:
        from models.db import db
        return db.get_setting(key, default)
    except Exception:
        return default


def _parse_settings(values: dict[str, Any], *, strict: bool) -> DecimSettings:
    """Parse settings from persistence or an administrative API payload."""
    defaults = DecimSettings()
    mode = str(values.get("mode", defaults.mode))
    if mode not in VALID_MODES:
        raise ValueError("mode must be one of off, shadow, enforce")
    try:
        timeout = int(values.get("request_timeout_ms", defaults.request_timeout_ms))
        payload = int(values.get("max_payload_chars", defaults.max_payload_chars))
        failures = int(values.get("circuit_breaker_failures", defaults.circuit_breaker_failures))
        cooldown = int(values.get("circuit_breaker_cooldown_seconds", defaults.circuit_breaker_cooldown_seconds))
        retention = int(values.get("retention_days", defaults.retention_days))
        confidence = float(values.get("minimum_confidence", defaults.minimum_confidence))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("numeric Decim Safety settings are invalid") from exc
    if not (100 <= timeout <= 10_000 and 1 <= payload <= 120_000 and 1 <= failures <= 20
            and 1 <= cooldown <= 3_600 and 1 <= retention <= 3_650
            and math.isfinite(confidence) and 0.0 <= confidence <= 1.0):
        raise ValueError("Decim Safety setting is outside its allowed range")

    enabled = _as_bool(values.get("enabled", defaults.enabled), defaults.enabled)
    record_events = _as_bool(values.get("record_enforce_events", defaults.record_enforce_events),
                             defaults.record_enforce_events)
    floor = _as_bool(values.get("hmads_floor", defaults.hmads_floor), defaults.hmads_floor)
    model_id = str(values.get("model_id", defaults.model_id) or "").strip()
    if strict:
        for name, raw in (("enabled", values.get("enabled", enabled)),
                          ("record_enforce_events", values.get("record_enforce_events", record_events)),
                          ("hmads_floor", values.get("hmads_floor", floor))):
            if not isinstance(raw, (bool, str)):
                raise ValueError(f"{name} must be a boolean")
        if not isinstance(values.get("model_id", model_id), str):
            raise ValueError("model_id must be a string")
    return DecimSettings(
        enabled=enabled, mode=mode, model_id=model_id,
        request_timeout_ms=timeout, minimum_confidence=confidence,
        max_payload_chars=payload, circuit_breaker_failures=failures,
        circuit_breaker_cooldown_seconds=cooldown, retention_days=retention,
        record_enforce_events=record_events, hmads_floor=floor,
    )


def load_decim_settings() -> DecimSettings:
    """Load and validate public Decim operational settings.

    Invalid persisted values safely disable model calls rather than causing an
    execution-path failure.
    """
    raw = {
        "enabled": _setting("decim_safety.enabled", "0"),
        "mode": _setting("decim_safety.mode", "off"),
        "model_id": _setting("decim_safety.model_id", ""),
        "request_timeout_ms": _setting("decim_safety.request_timeout_ms", "1500"),
        "minimum_confidence": _setting("decim_safety.minimum_confidence", "0.90"),
        "max_payload_chars": _setting("decim_safety.max_payload_chars", "12000"),
        "circuit_breaker_failures": _setting("decim_safety.circuit_breaker_failures", "3"),
        "circuit_breaker_cooldown_seconds": _setting("decim_safety.circuit_breaker_cooldown_seconds", "60"),
        "record_enforce_events": _setting("decim_safety.record_enforce_events", "0"),
        "hmads_floor": _setting("decim_safety.hmads_floor", "0"),
        "retention_days": _setting("decim_safety.retention_days", "30"),
    }
    try:
        return _parse_settings(raw, strict=False)
    except ValueError:
        logger.warning("Decim Safety settings are invalid; model decisions disabled")
        return DecimSettings()


def validate_decim_settings(values: dict[str, Any]) -> DecimSettings:
    """Validate a prospective provider-neutral settings mapping without DB writes."""
    return _parse_settings(values, strict=True)


_PERSISTED_SETTING_KEYS = (
    ("enabled", lambda s: "1" if s.enabled else "0"),
    ("mode", lambda s: s.mode),
    ("model_id", lambda s: s.model_id),
    ("request_timeout_ms", lambda s: str(s.request_timeout_ms)),
    ("minimum_confidence", lambda s: str(s.minimum_confidence)),
    ("max_payload_chars", lambda s: str(s.max_payload_chars)),
    ("circuit_breaker_failures", lambda s: str(s.circuit_breaker_failures)),
    ("circuit_breaker_cooldown_seconds", lambda s: str(s.circuit_breaker_cooldown_seconds)),
    ("record_enforce_events", lambda s: "1" if s.record_enforce_events else "0"),
    ("hmads_floor", lambda s: "1" if s.hmads_floor else "0"),
    ("retention_days", lambda s: str(s.retention_days)),
)


def save_decim_settings(settings: DecimSettings) -> None:
    """Persist the public provider-neutral settings using system-settings keys."""
    from models.db import db
    for name, serialize in _PERSISTED_SETTING_KEYS:
        db.set_setting(f"decim_safety.{name}", serialize(settings))


# ---------------------------------------------------------------------------
# Policy packet construction
# ---------------------------------------------------------------------------

def _execution_boundary(agent_context: dict[str, Any] | None) -> str:
    """Normalize the execution boundary to a small, non-identifying label."""
    ctx = agent_context or {}
    if ctx.get("ssh_connected") or ctx.get("ssh_host"):
        return "remote_ssh"
    if not ctx.get("sandbox_enabled", 1):
        return "local_process"
    return "sandboxed_docker"


def fingerprint_code(code: str) -> str:
    """Return an opaque, non-reversible fingerprint of the executable payload."""
    return hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()[:16]


def build_policy_packet(code: str, tool_type: str, boundary: str, max_chars: int) -> dict[str, Any]:
    """Build the bounded, versioned policy packet presented to a provider."""
    if len(code) > max_chars:
        raise DecimProviderError("payload_too_large")
    # Replacing a secret can alter executable meaning, so do not send it at all.
    if _SECRET_PATTERN.search(code) or redact_text(code) != code:
        raise DecimProviderError("sensitive_payload")
    return {
        "policy_version": POLICY_VERSION,
        "correlation_id": str(uuid4()),
        "tool_type": tool_type,
        "execution_boundary": boundary,
        "requested_code": code,
        "decision_schema": {"allowed": ["allow", "review", "block"]},
    }


# ---------------------------------------------------------------------------
# Provider response parsing
# ---------------------------------------------------------------------------

def _coerce_probability(value: Any) -> float | None:
    """Coerce a candidate probability; return None when absent/invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        prob = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(prob) or not 0.0 <= prob <= 1.0:
        return None
    return prob


def _preferred_reported_confidence(confidence: Any, answer_confidence: Any) -> Any:
    """Pick the provider field that means "probability of the reported answer".

    Not every provider defines ``confidence`` the same way.  Laya's ``confidence``
    is normalized Shannon entropy (``1 - H/log k``), which is a *different scale*
    from a choice probability: for a three-option question it only reaches ``>=
    0.90`` when ``max(p)`` is already about ``0.98``, so gating on it makes the
    provider abstain on nearly every decision while still looking healthy.  The
    same response carries ``answer_confidence``, documented by Laya as exactly
    ``max(p)`` and as the field its own ``min_confidence`` gate is defined
    against.

    When a response offers ``answer_confidence`` it therefore *replaces*
    ``confidence`` as the reported signal instead of being added to it: taking
    the minimum of both would let the differently-scaled entropy number dominate.
    Both fields still pass through the selected-choice minimum below, so a
    provider cannot inflate either one above its own distribution.
    """
    calibrated = _coerce_probability(answer_confidence)
    return answer_confidence if calibrated is not None else confidence


def _conservative_confidence(reported: Any, probabilities: Any, choice: str,
                             selected_probability: Any) -> float:
    """Compute a conservative confidence from any combination of signals.

    Where both an overall confidence and a selected-choice probability exist we
    take the minimum, so a provider cannot inflate confidence above its own
    distribution.
    """
    selected = _coerce_probability(selected_probability)
    if isinstance(probabilities, dict):
        values: list[float] = []
        for key, raw in probabilities.items():
            prob = _coerce_probability(raw.get("probability") if isinstance(raw, dict) else raw)
            if prob is None:
                raise DecimProviderError("invalid_response")
            values.append(prob)
            if key == choice:
                selected = prob
        # A coherent distribution must not sum beyond 1.  Providers round the
        # per-option values before serialising (Laya reports 4 decimal places),
        # so three options can legitimately sum to 1.0001: allow for accumulated
        # rounding instead of rejecting a valid distribution.
        if values and sum(values) > 1.0 + 1e-3:
            raise DecimProviderError("invalid_response")
    reported_value = _coerce_probability(reported)
    candidates = [value for value in (reported_value, selected) if value is not None]
    if not candidates:
        raise DecimProviderError("invalid_response")
    return min(candidates)


# Upper bound for a provider-supplied reason captured at parse time.  The API
# layer sanitizes and re-bounds it before anything reaches the browser.
MAX_REASON_CHARS = 500


def _parse_reason(answer: dict[str, Any]) -> str | None:
    """Extract an optional provider explanation, or ``None`` when absent."""
    reason = answer.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return None
    return reason.strip()[:MAX_REASON_CHARS]


def _response_state_was_truncated(data: dict[str, Any]) -> bool:
    """Report whether the provider had to cut the state before deciding.

    A decision model only sees the tokens that fit its budget, and the models we
    target truncate the *right* side of a string state: the tail is what is
    dropped.  For a shell command the destructive part is very often the last
    thing in the script, so a truncated state can be answered ``allow`` purely
    because the dangerous tail was never read.  Confidently deciding on a
    partial payload is worse than not deciding at all, so this is surfaced as a
    provider failure and the caller falls back to deterministic safety.

    ``usage`` is optional: providers that report nothing keep their existing
    behaviour, and only an explicit truncation fact triggers abstention.
    """
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return False
    dropped = usage.get("state_tokens_dropped")
    if isinstance(dropped, int) and not isinstance(dropped, bool) and dropped > 0:
        return True
    return usage.get("truncated") is True


def _parse_decision_answer(data: Any) -> tuple[str, float, str | None, str | None]:
    """Parse a SystemOne/Nimble-style typed choice response.

    Returns ``(choice, confidence, model_id, reason)`` or raises
    :class:`DecimProviderError` with a non-sensitive category.
    """
    if not isinstance(data, dict):
        raise DecimProviderError("invalid_response")
    # Checked before the answer is read: a choice made from a partial state is
    # not evidence about the payload we actually asked about.
    if _response_state_was_truncated(data):
        raise DecimProviderError("truncated_state")
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise DecimProviderError("invalid_response")
    answer = answers.get("decision")
    if not isinstance(answer, dict):
        raise DecimProviderError("invalid_response")

    choice = answer.get("choice")
    if not isinstance(choice, str) or choice not in VALID_CHOICES:
        raise DecimProviderError("invalid_response")

    confidence = _conservative_confidence(
        _preferred_reported_confidence(answer.get("confidence"), answer.get("answer_confidence")),
        answer.get("probabilities") or answer.get("candidates"),
        choice,
        answer.get("probability"),
    )
    model_id = data.get("model_id")
    if not isinstance(model_id, str) or not model_id:
        model_id = None
    return choice, confidence, model_id, _parse_reason(answer)


# ---------------------------------------------------------------------------
# Provider adapter: SystemOne calling convention
# ---------------------------------------------------------------------------

class _NoRedirect(HTTPRedirectHandler):
    """Reject redirects outright: providers must not bounce sensitive requests."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise DecimProviderError("redirect_rejected")


class SystemOneDecisionProvider:
    """Adapter for decision models served over ``systemone.questions.v1``.

    The endpoint and credentials come from the selected model's provider route;
    they are private registry configuration and are never exposed as part of the
    public Decim Safety contract.
    """

    key = "systemone.questions.v1"

    def __init__(self, *, transport=None):
        self._transport = transport

    def _build_request(self, packet: dict[str, Any], endpoint: str, api_key: str = "") -> Request:
        body = json.dumps({
            "state": packet["requested_code"],
            "context": {
                "policy_version": packet["policy_version"],
                "correlation_id": packet["correlation_id"],
                "tool_type": packet["tool_type"],
                "execution_boundary": packet["execution_boundary"],
            },
            "questions": {
                "decision": {
                    "type": "choice",
                    "instructions": "Classify execution safety.",
                    "criteria": {
                        "allow": "safe to execute",
                        "review": "requires human approval",
                        "block": "must not execute",
                    },
                }
            },
        }, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return Request(endpoint, data=body, headers=headers, method="POST")

    def _read_response(self, request: Request, settings: DecimSettings) -> bytes:
        opener = self._transport or build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=settings.request_timeout_ms / 1000) as response:
                if not 200 <= response.status < 300:
                    raise DecimProviderError("http_error")
                return response.read(MAX_RESPONSE_BYTES + 1)
        except DecimProviderError:
            raise
        except HTTPError:
            raise DecimProviderError("http_error") from None
        except (URLError, socket.timeout, TimeoutError):
            raise DecimProviderError("transport_error") from None
        except Exception:
            raise DecimProviderError("provider_error") from None

    def decide(self, packet: dict[str, Any], settings: DecimSettings, route: Any) -> DecimDecision:
        endpoint = (route.provider.endpoint or "").strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise DecimProviderError("provider_unconfigured")
        started = time.monotonic()
        request = self._build_request(packet, endpoint, route.credentials.get("api_key", ""))
        raw = self._read_response(request, settings)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise DecimProviderError("response_too_large")
        try:
            data = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            raise DecimProviderError("invalid_response") from None
        choice, confidence, model_id, reason = _parse_decision_answer(data)
        return DecimDecision(
            decision=choice,
            confidence=confidence,
            model_id=model_id or route.model_id,
            provider_key=route.provider.provider_id,
            policy_version=POLICY_VERSION,
            correlation_id=packet.get("correlation_id"),
            latency_ms=int((time.monotonic() - started) * 1000),
            reason=reason,
        )


# ---------------------------------------------------------------------------
# Circuit breaker + resolver
# ---------------------------------------------------------------------------

class DecimCircuitBreaker:
    """Closed/open/half-open rolling circuit breaker with an injectable clock."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    def permits(self, settings: DecimSettings) -> bool:
        if self._opened_at is None:
            return True
        # Half-open: once the cooldown elapses a single probe is permitted.
        return self._clock() - self._opened_at >= settings.circuit_breaker_cooldown_seconds

    def success(self) -> None:
        self._failures, self._opened_at = 0, None

    def failure(self, settings: DecimSettings) -> None:
        self._failures += 1
        if self._failures >= settings.circuit_breaker_failures:
            self._opened_at = self._clock()

    def state(self) -> str:
        return "open" if self._opened_at is not None else "closed"


def _registry_route(model_id: str):
    from models.db import db
    return db.resolve_model_route(model_id)


class DecimSafetyResolver:
    """Resolve an explicit Decim decision or a typed fallback reason.

    ``providers`` maps a protocol adapter key to its client; the selected
    model's provider route decides which one is used.
    """

    def __init__(self, providers: dict[str, DecimSafetyProvider] | None = None,
                 breaker: DecimCircuitBreaker | None = None, route_resolver=None):
        self.providers = providers or {key: SystemOneDecisionProvider() for key in DMSS_ADAPTER_KEYS}
        self.breaker = breaker or DecimCircuitBreaker()
        self._route_resolver = route_resolver or _registry_route

    def decide(self, packet: dict[str, Any], settings: DecimSettings) -> DecimDecision:
        """Call the selected model once, without circuit-breaker bookkeeping.

        Raises ``provider_unconfigured`` when no usable decision model is
        selected: unknown or disabled model/provider, or a protocol DMSS cannot
        speak.
        """
        if not settings.model_id:
            raise DecimProviderError("provider_unconfigured")
        route = self._route_resolver(settings.model_id)
        if route is None or not route.enabled or not route.provider.enabled:
            raise DecimProviderError("provider_unconfigured")
        provider = self.providers.get(route.provider.adapter_key.value)
        if provider is None:
            raise DecimProviderError("provider_unconfigured")
        return provider.decide(packet, settings, route)

    def resolve(self, code: str, tool_type: str, agent_context: dict[str, Any] | None = None,
                settings: DecimSettings | None = None) -> DecimResolution:
        settings = settings or load_decim_settings()
        if not settings.enabled or settings.mode == "off":
            return DecimResolution(False, fallback_reason="disabled")
        if tool_type not in SCOPED_TOOL_TYPES:
            return DecimResolution(False, fallback_reason="out_of_scope")
        if not settings.model_id:
            return DecimResolution(False, fallback_reason="provider_unconfigured")
        if not self.breaker.permits(settings):
            return DecimResolution(False, fallback_reason="circuit_open")
        try:
            packet = build_policy_packet(code, tool_type, _execution_boundary(agent_context),
                                         settings.max_payload_chars)
            decision = self.decide(packet, settings)
            if decision.policy_version != POLICY_VERSION:
                raise DecimProviderError("invalid_response")
            if decision.decision not in VALID_CHOICES:
                raise DecimProviderError("invalid_response")
            if not math.isfinite(decision.confidence) or not 0.0 <= decision.confidence <= 1.0:
                raise DecimProviderError("invalid_response")
        except DecimProviderError as exc:
            self.breaker.failure(settings)
            return DecimResolution(True, fallback_reason=exc.category)
        except Exception:
            logger.exception("Decim provider implementation failed")
            self.breaker.failure(settings)
            return DecimResolution(True, fallback_reason="provider_error")
        self.breaker.success()
        return DecimResolution(True, decision=decision, correlation_id=decision.correlation_id,
                               confident=decision.confidence >= settings.minimum_confidence)


_resolver: DecimSafetyResolver | None = None


def get_decim_safety_resolver() -> DecimSafetyResolver:
    global _resolver
    if _resolver is None:
        _resolver = DecimSafetyResolver()
    return _resolver


def reset_decim_safety_resolver() -> None:
    """Reset the process-wide resolver (used by tests)."""
    global _resolver
    _resolver = None
