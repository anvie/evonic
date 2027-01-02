"""
safety_pipeline — Orchestrates deterministic HMADS checkers and optional Decim Safety.

The pipeline runs each registered :class:`SafetyCheckerBase` in order, aggregates
their scores, and applies threshold logic to produce the same output shape that
``check_safety()`` historically returned.

Default checkers:
  1. HeuristicSafetyChecker (built-in system patterns)
  2. CustomRuleChecker (user-defined DB rules)

For Bash and Python a configured Command Guard replaces both model voters.
HMADS still runs concurrently and sets the minimum severity except for verified
SSH false positives. Without a configured guard the legacy DMSS paths remain.

Usage:
    from backend.tools.lib.safety_pipeline import get_safety_pipeline

    result = get_safety_pipeline().check(code, tool_type='bash', agent_context=ctx)
"""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from backend.tools.lib.safety_base import SafetyCheckerBase, CheckResult

logger = logging.getLogger(__name__)

# Initial model-first scope.  Kept in sync with decim_safety.SCOPED_TOOL_TYPES.
SCOPED_TOOL_TYPES = frozenset({"bash", "python"})

# Levels that require human intervention or refuse execution.
_UNSAFE_LEVELS = frozenset({"warning", "requires_approval", "dangerous"})

# Rank for agreement calculation: how "strict" a verdict is.
_DECISION_RANK = {"allow": 0, "review": 1, "block": 2}


def should_skip_safety(agent: dict | None) -> bool:
    """Return True only when the agent dict explicitly carries ``_skip_safety is True``.

    This helper prevents prompt-injection attacks where an LLM might try to set
    ``_skip_safety`` to a truthy string, integer, or dict.  The flag must be the
    exact boolean ``True``, which can only be set by trusted server-side code
    (e.g. after human approval).
    """
    if agent is None:
        return False
    return agent.get("_skip_safety") is True


def _generate_approval_info(blocked_patterns: list[str], matched_count: int) -> dict:
    """Generate approval information for requires_approval cases."""
    categories = set(blocked_patterns)

    if "sandbox_escape" in categories or "network_exploit" in categories:
        risk_level = "critical"
        description = "This action poses a critical security risk and may compromise the system."
    elif "sql_destructive" in categories:
        risk_level = "high"
        description = "This action performs destructive SQL operations (DROP, TRUNCATE, DELETE) that may permanently destroy data."
    elif "remote_code_execution" in categories or "secure_deletion" in categories:
        risk_level = "high"
        description = "This action may cause significant damage to the system."
    elif "file_destruction" in categories or "disk_overwrite" in categories:
        risk_level = "high"
        description = "This action may permanently delete or overwrite data."
    elif "git_history_rewrite" in categories or "git_branch_deletion" in categories:
        risk_level = "high"
        description = "This action may permanently alter or destroy version history."
    elif "git_staging" in categories:
        risk_level = "medium"
        description = "This action stages all files which may include unintended changes."
    elif "sqlite_access" in categories or "sqlite_db_file" in categories:
        risk_level = "medium"
        description = "This action accesses local SQLite database files which may contain sensitive data."
    elif "privilege_escalation" in categories or "permission_escalation" in categories:
        risk_level = "medium"
        description = "This action may escalate privileges or change permissions."
    else:
        risk_level = "medium"
        description = "This action requires careful consideration."

    return {
        "risk_level": risk_level,
        "description": description,
        "categories": list(categories),
        "pattern_count": matched_count,
    }


def _threshold_verdict(code: str, total_score: int, all_reasons: list[str],
                       all_blocked: list[str], all_matched: list[dict]) -> dict:
    """Map an aggregated HMADS score onto the legacy verdict thresholds."""
    blocked_deduped = list(set(all_blocked))

    # Determine level using the same thresholds as the legacy system
    if total_score >= 15:
        level = "dangerous"
        requires_approval = False
        approval_info = None
    elif total_score >= 8:
        level = "requires_approval"
        requires_approval = True
        approval_info = _generate_approval_info(blocked_deduped, len(all_matched))
        # Locate the dangerous spans so every surface (web modal, chat card, and
        # messaging channels) can highlight / focus on the risky code instead of
        # showing it as undifferentiated (and head-truncated) text.
        from backend.tools.lib.snippet_focus import build_focus_snippet, compute_highlights
        highlights = compute_highlights(code, all_matched)
        approval_info["highlights"] = highlights
        approval_info["focus_snippet"] = build_focus_snippet(code, highlights)
    elif total_score >= 4:
        level = "warning"
        requires_approval = False
        approval_info = None
    else:
        level = "safe"
        requires_approval = False
        approval_info = None

    return {
        "level": level,
        "score": total_score,
        "reasons": all_reasons,
        "blocked_patterns": blocked_deduped,
        "requires_approval": requires_approval,
        "approval_info": approval_info,
    }


class SafetyPipeline:
    """Run all registered checkers and merge into a single verdict."""

    def __init__(self, register_defaults: bool = True):
        self._checkers: list[SafetyCheckerBase] = []
        self._decim_resolver = None
        self._telemetry = None
        if register_defaults:
            self._register_defaults()

    def _register_defaults(self) -> None:
        """Register the built-in deterministic checkers (heuristic + custom rules)."""
        from backend.tools.lib.heuristic_safety import heuristic_checker
        from backend.tools.lib.custom_rule_checker import custom_rule_checker

        self.register(heuristic_checker)
        self.register(custom_rule_checker)

    def register(self, checker: SafetyCheckerBase) -> None:
        self._checkers.append(checker)

    # ------------------------------------------------------------------
    # Deterministic HMADS (unchanged aggregation + thresholds)
    # ------------------------------------------------------------------
    def check_deterministic(self, code: str, tool_type: str = "python",
                            agent_context: dict[str, Any] | None = None) -> dict:
        """Run the legacy HMADS checkers without consulting a decision model."""
        total_score = 0
        all_reasons: list[str] = []
        all_blocked: list[str] = []
        all_matched: list[dict] = []
        # score, reasons, blocked_patterns, matched_patterns from user rules only
        user_parts: list[Any] = [0, [], [], []]

        for checker in self._checkers:
            try:
                result: CheckResult = checker.check(code, tool_type, agent_context)
            except Exception:
                logger.exception("Safety checker %s failed; skipping", type(checker).__name__)
                continue

            total_score += result.get("score", 0)
            all_reasons.extend(result.get("reasons", []))
            all_blocked.extend(result.get("blocked_patterns", []))
            all_matched.extend({**m, "user_defined": bool(getattr(checker, "user_defined", False))}
                               for m in result.get("matched_patterns", []))
            if getattr(checker, "user_defined", False):
                user_parts[0] += result.get("score", 0)
                user_parts[1].extend(result.get("reasons", []))
                user_parts[2].extend(result.get("blocked_patterns", []))
                user_parts[3].extend(result.get("matched_patterns", []))

        result_dict = _threshold_verdict(code, total_score, all_reasons, all_blocked, all_matched)
        blocked_deduped = result_dict["blocked_patterns"]
        level = result_dict["level"]
        # Legacy callers keep their keys unchanged; the source label is
        # additive and lets tool boundaries and telemetry distinguish the
        # deterministic path from a model decision.
        result_dict["decision_source"] = "deterministic"
        # Additive: lets the SSH guard take its category out of the HMADS vote.
        result_dict["matched_patterns"] = all_matched
        # The same verdict from user-defined rules alone: only these may floor
        # an accepted DMSS decision (see _apply_hmads_floor).
        result_dict["user_rules"] = _threshold_verdict(code, *user_parts)

        if level != "safe":
            categories = ", ".join(blocked_deduped) or "-"
            reasons_summary = "; ".join(all_reasons[:3])
            if len(all_reasons) > 3:
                reasons_summary += f" (+ {len(all_reasons) - 3} more)"
            logger.warning(
                "[safety_pipeline] level=%s score=%d tool=%s categories=[%s] reasons: %s",
                level, total_score, tool_type, categories, reasons_summary,
            )

        return result_dict

    # ------------------------------------------------------------------
    # Source-aware safety (deterministic + optional Decim Safety)
    # ------------------------------------------------------------------
    def check(self, code: str, tool_type: str = "python",
              agent_context: dict[str, Any] | None = None,
              decim_settings: Any = None) -> dict:
        """Run deterministic checks and at most one configured classifier."""
        voters = self._gather(code, tool_type, agent_context, decim_settings)
        result, record = self._decide(code, tool_type, agent_context, voters)
        if record is not None:
            record(result)
        return result

    # ------------------------------------------------------------------
    # Parallel gather
    # ------------------------------------------------------------------
    def _gather(self, code, tool_type, agent_context, decim_settings) -> "_Voters":
        from backend import command_guard
        guard = self._command_guard_profile() if tool_type in SCOPED_TOOL_TYPES else None
        profile = guard or self._safety_command_profile()
        settings = None
        if guard or profile is None:
            settings = decim_settings if decim_settings is not None else self._load_settings()
        legacy = (profile is None and settings is not None and settings.enabled
                  and settings.mode != "off" and tool_type in SCOPED_TOOL_TYPES)

        jobs: dict[str, Any] = {"det": lambda: self._timed_deterministic(code, tool_type, agent_context)}
        if guard:
            from models.db import db
            threshold = max(_DEFAULT_CONFIDENCE, float(guard.get("minimum_confidence", 0.0)))
            jobs["cmd"] = lambda: command_guard.evaluate(
                db, guard, code, tool_type, agent_context or {}, threshold)
        elif profile is not None:
            jobs["cmd"] = lambda: self._run_safety_command_profile(code, tool_type, agent_context)
        elif legacy:
            def _legacy():
                resolver = self._decim_resolver or self._get_resolver()
                return resolver.resolve(code, tool_type, agent_context, settings)
            jobs["cmd"] = _legacy

        def _run(job):
            started = time.perf_counter()
            try:
                return job(), None, _elapsed_ms(started)
            except Exception as exc:  # a voter that fails abstains
                return None, exc, _elapsed_ms(started)

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = {name: pool.submit(_run, job) for name, job in jobs.items()}
            done = {name: future.result() for name, future in futures.items()}

        det, det_error, _ = done["det"]
        if det_error is not None:
            raise det_error
        cmd, cmd_error, cmd_ms = done.get("cmd", (None, None, 0))
        if cmd_error is not None and profile is not None:
            logger.warning("Safety profile failed; abstaining", exc_info=cmd_error)
        return _Voters(det=det, profile=profile, settings=settings, legacy=legacy,
                       cmd=cmd, cmd_error=cmd_error, cmd_ms=cmd_ms)

    def _command_guard_profile(self):
        from backend.command_guard import KEY
        from models.db import db
        try:
            profile = db.get_decision_profile(KEY)
            if (profile and profile.get("enabled") and profile.get("mode") in {"shadow", "enforce"}
                    and (profile.get("primary_model_id") or db.get_default_decision_model_ids())):
                return profile
        except Exception:
            logger.warning("Command Guard configuration unavailable", exc_info=True)
        return None

    def _decide(self, code, tool_type, agent_context, voters: "_Voters"):
        from backend.command_guard import KEY, GuardOutcome
        hmads = voters.det
        if voters.profile and voters.profile.get("profile_key") == KEY:
            outcome = voters.cmd or GuardOutcome(True, voters.profile["mode"], fallback_reason="runtime_error")
            result = _command_guard_verdict(
                code, tool_type, hmads, outcome, getattr(voters.settings, "minimum_confidence", 0.0), agent_context)

            def record(final):
                self._record_profile_outcome(code, tool_type, agent_context, hmads, outcome,
                                             final, voters.cmd_ms, settings=voters.settings)
            return result, record
        if voters.profile is not None:
            return self._decide_profile(code, tool_type, agent_context, voters, hmads)
        if not voters.legacy:
            return hmads, None
        return self._decide_legacy(code, tool_type, agent_context, voters, hmads)

    def _decide_profile(self, code, tool_type, agent_context, voters, hmads):
        outcome = voters.cmd
        if outcome is None:  # the profile call itself failed: HMADS governs
            from backend.dmss_decision_profile import SafetyCommandOutcome
            outcome = SafetyCommandOutcome(True, fallback_reason="runtime_error")
        metadata = {
            "attempted": outcome.attempted,
            "accepted": outcome.decision is not None,
            "profile_key": "safety.command",
            "profile_mode": outcome.mode,
            "migration_source": "decision_profile",
            "fallback_reason": outcome.fallback_reason,
            "correlation_id": outcome.correlation_id,
        }
        if outcome.decision is not None:
            metadata.update({"model_decision": outcome.decision,
                             "model_confidence": outcome.confidence,
                             "model_id": outcome.model_id,
                             "provider_key": outcome.provider_key,
                             "model_latency_ms": outcome.latency_ms,
                             "confident": outcome.confident})
        if outcome.decision is not None and outcome.mode == "enforce":
            model = _model_verdict(outcome.decision, "decision_profile", metadata,
                                   "Command Safety", "safety_command")
            if outcome.confident:
                result = model
                # Same floor contract as the native DMSS path: HMADS may only
                # make a confident model decision stricter.
                floor_settings = self._load_settings()
                if floor_settings is not None and getattr(floor_settings, "hmads_floor", False):
                    result = _apply_hmads_floor(result, hmads)
            else:
                result = _vote(model, hmads, metadata, code=code, tool_type=tool_type)
        else:
            source = "deterministic_fallback" if outcome.decision is None else "deterministic_shadow"
            result = dict(hmads)
            result["decision_source"] = source
            result["decim_safety"] = {**metadata, "decision_source": source}

        def record(final):
            self._record_profile_outcome(code, tool_type, agent_context, voters.det, outcome,
                                         final, voters.cmd_ms)
        return result, record

    def _decide_legacy(self, code, tool_type, agent_context, voters, hmads):
        settings = voters.settings
        resolution = voters.cmd

        if voters.cmd_error is not None or resolution is None:
            logger.error("Decim Safety resolution failed; using deterministic result",
                         exc_info=voters.cmd_error)
            result = dict(hmads)
            result["decision_source"] = "deterministic_fallback"
            result["decim_safety"] = {
                "attempted": True, "accepted": False,
                "decision_source": "deterministic_fallback",
                "fallback_reason": "provider_error",
            }

            def record(final):
                self._record(settings, code, tool_type, agent_context, voters.det,
                             model_decision=None, confidence=None, latency_ms=voters.cmd_ms,
                             fallback_reason="provider_error", decision_source="deterministic_fallback",
                             final_level=final["level"])
            return result, record

        metadata = {
            "attempted": resolution.attempted,
            "accepted": resolution.decision is not None,
            "fallback_reason": resolution.fallback_reason,
            "correlation_id": resolution.correlation_id,
        }

        if not resolution.attempted:
            return hmads, None

        if resolution.decision is None:
            result = dict(hmads)
            result["decision_source"] = "deterministic_fallback"
            result["decim_safety"] = {**metadata, "decision_source": "deterministic_fallback"}

            def record(final):
                self._record(settings, code, tool_type, agent_context, voters.det,
                             model_decision=None, confidence=None, latency_ms=voters.cmd_ms,
                             fallback_reason=resolution.fallback_reason,
                             decision_source="deterministic_fallback",
                             correlation_id=resolution.correlation_id,
                             final_level=final["level"])
            return result, record

        decision = resolution.decision
        metadata.update({
            "provider_key": decision.provider_key,
            "policy_version": decision.policy_version,
            "model_id": decision.model_id,
            "model_decision": decision.decision,
            "model_confidence": decision.confidence,
            "model_latency_ms": decision.latency_ms,
            "confident": resolution.confident,
        })

        def record_decision(source):
            def record(final):
                event_id = self._record(
                    settings, code, tool_type, agent_context, voters.det,
                    model_decision=decision.decision, confidence=decision.confidence,
                    latency_ms=decision.latency_ms, fallback_reason=None,
                    decision_source=source if source else final["decision_source"],
                    correlation_id=decision.correlation_id,
                    provider_key=decision.provider_key,
                    model_id=decision.model_id, policy_version=decision.policy_version,
                    final_level=final["level"])
                if event_id:
                    final.setdefault("decim_safety", {})["event_id"] = event_id
            return record

        if settings.mode == "shadow":
            result = dict(hmads)
            result["decision_source"] = "deterministic_shadow"
            result["decim_safety"] = {**metadata, "decision_source": "deterministic_shadow"}
            return result, record_decision("deterministic_shadow")

        # In enforce mode a confident decision governs the public verdict; with
        # the HMADS floor enabled, HMADS can only make it stricter.  A less
        # confident decision is a vote: the stricter verdict wins.
        model = _model_verdict(decision.decision, "decim", metadata, "Decim Safety", "decim")
        if resolution.confident:
            result = model
            if getattr(settings, "hmads_floor", False):
                result = _apply_hmads_floor(result, hmads)
        else:
            result = _vote(model, hmads, metadata, code=code, tool_type=tool_type)
        return result, record_decision(None)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _safety_command_profile(self):
        try:
            from models.db import db
            profile = db.get_decision_profile("safety.command")
            # Disabled or off means "legacy decim_safety.* settings own DMSS"
            # (docs/dmss-safety-command-migration.md), so it is not a profile
            # path.  The built-in row exists from install, inactive.
            if profile and profile.get("enabled") and profile.get("mode") != "off":
                return profile
            return None
        except Exception:
            return None

    def _run_safety_command_profile(self, code, tool_type, agent_context):
        from backend.dmss_decision_profile import get_safety_command_runner
        boundary = "remote_ssh" if (agent_context or {}).get("ssh_connected") else "sandboxed_docker"
        if not (agent_context or {}).get("sandbox_enabled", 1):
            boundary = "local_process"
        return get_safety_command_runner().decide(code, tool_type, boundary)

    def _timed_deterministic(self, code, tool_type, agent_context) -> dict:
        started = time.perf_counter()
        deterministic = self.check_deterministic(code, tool_type, agent_context)
        # Timing is telemetry only; it rides on the verdict so a refusal recorded
        # later by the tool boundary still carries it.
        deterministic["hmads_duration_ms"] = _elapsed_ms(started)
        return deterministic

    def _record_profile_outcome(self, code, tool_type, agent_context, deterministic,
                                outcome, result, dmss_ms, *, settings=None) -> None:
        """Record a command profile attempt with both the HMADS and DMSS output.

        Without this the profile path left no row for allowed commands, and a
        refusal surfaced only through ``record_refusal`` labelled as HMADS with
        no DMSS verdict.  Retention and enforce sampling come from the Decim
        settings; the mode is the profile's own.
        """
        if not outcome.attempted or outcome.mode not in {"shadow", "enforce"}:
            return
        from dataclasses import replace
        from backend.tools.lib.decim_safety import DecimSettings
        from backend.command_guard import GuardOutcome, VERSION

        settings = settings or self._load_settings() or DecimSettings()
        settings = replace(settings, enabled=True, mode=outcome.mode)
        event_id = self._record(settings, code, tool_type, agent_context, deterministic,
                                model_decision=outcome.decision, confidence=outcome.confidence,
                                latency_ms=outcome.latency_ms if outcome.latency_ms is not None else dmss_ms,
                                fallback_reason=outcome.fallback_reason,
                                decision_source=result["decision_source"],
                                correlation_id=outcome.correlation_id,
                                provider_key=outcome.provider_key, model_id=outcome.model_id,
                                final_level=result["level"],
                                policy_version=VERSION if isinstance(outcome, GuardOutcome) else None,
                                decision_details=result.get("decision_details"))
        if event_id:
            result["decim_safety"]["event_id"] = event_id

    def record_refusal(self, code: str, *, tool_type: str,
                       agent_context: dict | None, verdict: dict,
                       decision_source: str = "hmads") -> str | None:
        """Record a refusal that never reached Decim Safety.

        The safety gate returns *before* the Decim comparison runs, so a blocked
        execution used to leave no trace at all: the positive class was
        structurally invisible (`docs/safety/label-audit.md`).  A refusal is an
        execution outcome, not a comparison sample, so ``record_enforce_events``
        does not gate it — otherwise turning sampling off would blind us exactly
        when something was stopped.  Disabling safety still records nothing.
        """
        try:
            settings = self._load_settings()
            if settings is None or not getattr(settings, "enabled", False):
                return None
            if getattr(settings, "mode", "off") == "off":
                return None
            service = self._telemetry_service()
            return service.record_comparison(
                settings=settings,
                code=code,
                tool_type=tool_type,
                agent_context=agent_context,
                deterministic={
                    "level": verdict.get("level"),
                    "score": verdict.get("score"),
                    "blocked_patterns": verdict.get("blocked_patterns") or [],
                },
                model_decision=None,
                confidence=None,
                latency_ms=None,
                fallback_reason=None,
                decision_source=decision_source,
                final_level=verdict.get("level"),
                hmads_duration_ms=verdict.get("hmads_duration_ms"),
            )
        except Exception:
            logger.exception("Decim Safety refusal recording failed")
            return None

    def _load_settings(self):
        try:
            from backend.tools.lib.decim_safety import load_decim_settings
            return load_decim_settings()
        except Exception:
            logger.exception("Unable to load Decim Safety settings")
            return None

    def _get_resolver(self):
        from backend.tools.lib.decim_safety import get_decim_safety_resolver
        return get_decim_safety_resolver()

    def _telemetry_service(self):
        if self._telemetry is None:
            from backend.services import decim_safety_telemetry
            self._telemetry = decim_safety_telemetry
        return self._telemetry

    def _record(self, settings, code, tool_type, agent_context, deterministic, *,
                model_decision, confidence, latency_ms, fallback_reason,
                decision_source, correlation_id=None, provider_key=None,
                model_id=None, policy_version=None, final_level=None, decision_details=None) -> str | None:
        """Best-effort telemetry recording; never affects execution safety.

        ``shadow`` always records; ``enforce`` records allowed executions only
        when explicitly enabled via ``record_enforce_events``.  A refusal is an
        execution outcome, not a sample, so it is always recorded here — with
        the DMSS output — rather than later by ``record_refusal`` without it.
        """
        # One audit line per decision, so a missing telemetry row can always be
        # explained from the log alone (policy, not failure).
        audit = ("[dmss-audit] level=%s source=%s tool=%s model_decision=%s "
                 "confidence=%s correlation_id=%s") % (
            final_level, decision_source, tool_type, model_decision,
            confidence, correlation_id,
        )

        if settings.mode == "enforce" and not settings.record_enforce_events \
                and final_level not in {"dangerous", "requires_approval"}:
            logger.info("%s recorded=false reason=record_enforce_events_disabled", audit)
            return None
        try:
            service = self._telemetry_service()
            event_id = service.record_comparison(
                settings=settings,
                code=code,
                tool_type=tool_type,
                agent_context=agent_context,
                deterministic=deterministic,
                model_decision=model_decision,
                confidence=confidence,
                latency_ms=latency_ms,
                fallback_reason=fallback_reason,
                decision_source=decision_source,
                provider_key=provider_key,
                model_id=model_id,
                policy_version=policy_version,
                correlation_id=correlation_id,
                final_level=final_level,
                hmads_duration_ms=deterministic.get("hmads_duration_ms"),
                decision_details=decision_details,
            )
            if event_id:
                logger.info("%s recorded=true event_id=%s", audit, event_id)
            else:
                logger.info("%s recorded=false reason=store_rejected", audit)
            return event_id
        except Exception:
            logger.exception("Decim Safety telemetry recording failed")
            logger.info("%s recorded=error", audit)
            return None


# Confidence at or above which a model answer is final when no setting says otherwise.
_DEFAULT_CONFIDENCE = 0.90
# HMADS categories the credential indicator covers.
_SSH_CATEGORIES = frozenset({"ssh_access", "ssh_key"})


@dataclass(frozen=True)
class _GuardVote:
    """The credential subset of the Command Guard answer: which measures were true, and how sure the model was."""

    flagged: list
    confidence: float | None = None

    def confident(self, threshold: float) -> bool:
        return self.confidence is not None and self.confidence >= threshold


@dataclass
class _Voters:
    """Everything the parallel gather produced for one check."""

    det: dict
    profile: dict | None = None
    settings: Any = None
    legacy: bool = False
    cmd: Any = None
    cmd_error: Exception | None = None
    cmd_ms: int = 0


def _without_ssh_matches(det: dict, code: str = "") -> dict:
    """The HMADS verdict with its built-in SSH matches taken out.

    The score is the original minus the dropped weights (an approximation: the
    AST layer and modifiers are not re-run).  User-defined rules are never
    dropped.  Returns ``det`` itself when no SSH match is present.
    """
    matched = det.get("matched_patterns") or []
    dropped = [m for m in matched if m.get("category") in _SSH_CATEGORIES and not m.get("user_defined")]
    if not dropped:
        return det
    categories = {m["category"] for m in dropped}
    descriptions = {m.get("description") for m in dropped}
    kept = [m for m in matched if m not in dropped]
    verdict = _threshold_verdict(
        code,
        max(0, det.get("score", 0) - sum(m.get("weight", 0) for m in dropped)),
        [r for r in det.get("reasons") or [] if r not in descriptions],
        [b for b in det.get("blocked_patterns") or [] if b not in categories],
        kept,
    )
    out = dict(det)
    out.update(verdict)
    out["matched_patterns"] = kept
    out["ssh_matches_dropped"] = sorted(categories)
    return out


def _vote(model: dict, hmads: dict, metadata: dict, *, code="", tool_type="") -> dict:
    """Below the confidence bar, prefer the stricter verdict except for verified read-only checks.

    A tie goes to HMADS, whose verdict carries the specific reasons and the
    approval details.
    """
    model_level, hmads_level = model.get("level", "safe"), hmads.get("level", "safe")
    if (metadata.get("model_decision") == "review" and metadata.get("model_confidence") is not None
            and _clean_read_only(code, tool_type, hmads)):
        return {**hmads, "decision_source": "vote",
                "decim_safety": {**metadata, "decision_source": "vote", "low_confidence_review_ignored": True,
                                 "model_level": model_level, "hmads_level": hmads_level}}
    hmads_wins = _LEVEL_RANK.get(hmads_level, 0) >= _LEVEL_RANK.get(model_level, 0)
    result = dict(hmads if hmads_wins else model)
    result["decision_source"] = "vote"
    result["decim_safety"] = {**metadata, "decision_source": "vote",
                              "model_level": model_level, "hmads_level": hmads_level}
    if hmads_wins and hmads_level != model_level:
        result["reasons"] = list(result.get("reasons") or []) + [
            f"Vote: HMADS ({hmads_level}) is stricter than the model ({model_level})."]
    return result


# A negative answer now covers several kinds of credentials. Restrict the
# SSH exception to a single literal path, without expansion or redirection.
_SSH_PATH = r"~?/\.ssh(?:/[\w.-]+)*/*"
_SHELL_PATH_ONLY = re.compile(r"(?:echo|ls|test[ \t]+-[fe])[ \t]+" + _SSH_PATH)
_PYTHON_PATH_ONLY = re.compile(r"""print\(\s*(['"])""" + _SSH_PATH + r"\1\s*\)")


# Require a known read-only operation in every stage. Filters read stdin
# only, and the only permitted redirection discards stderr.
_READ_ONLY_BASH = re.compile(
    r"(?:ls(?:[ \t]+-[alAh1]+)*(?:[ \t]+(?:--[ \t]+)?[./\w][./\w-]*)?"
    r"|pwd|whoami|id|uname(?:[ \t]+-[asrm]+)?"
    r"|git[ \t]+status(?:[ \t]+(?:--short|--branch|--porcelain|-sb|-s))*"
    r"|echo[ \t]+[\w./-]+)"
    r"(?:[ \t]+2>/dev/null)?"
    r"(?:[ \t]*\|[ \t]*(?:head|tail)(?:[ \t]+-(?:n[ \t]*)?[0-9]+)?)?"
)
_SEPARATOR = re.compile(r"""echo[ \t]+(?:[-=]+|"[-=]+"|'[-=]+')""")


def _clean_read_only(code: str, tool_type: str, hmads: dict) -> bool:
    if (hmads["level"] != "safe" or hmads.get("score") != 0
            or hmads.get("matched_patterns") or hmads.get("blocked_patterns")):
        return False
    if tool_type == "python":
        from backend.tools.lib.heuristic_safety import is_literal_output
        return is_literal_output(code)
    if tool_type != "bash":
        return False
    parts = [part.strip(" \t") for part in re.split(r";|&&", code.strip(" \t\n"))]
    return all(_READ_ONLY_BASH.fullmatch(part) or (0 < i < len(parts) - 1 and _SEPARATOR.fullmatch(part))
               for i, part in enumerate(parts))


def _command_guard_verdict(code, tool_type, hmads, outcome, minimum_confidence=0.0, agent_context=None):
    """A guard may escalate any verdict. Only the credential indicator can clear SSH rules."""
    from backend.command_guard import KEY, CREDENTIALS, DESTRUCTIVE, REVIEW_THRESHOLDS
    from backend.tools.lib import verified_removal
    meta = {"profile_key": KEY, "profile_mode": outcome.mode, "attempted": outcome.attempted,
            "accepted": outcome.decision is not None, "fallback_reason": outcome.fallback_reason,
            "model_decision": outcome.decision, "model_confidence": outcome.confidence,
            "model_id": outcome.model_id, "provider_key": outcome.provider_key,
            "model_latency_ms": outcome.latency_ms, "command_guard": list(outcome.flagged)}
    details = {"indicators": [
        {"key": k, "flagged": value, "confidence": confidence}
        for k, value, confidence in outcome.indicators
    ]}
    shadow = outcome.mode == "shadow"
    comparison_floor = hmads["level"]
    withheld = {"payload_too_large": "Command exceeds the inspection limit.",
                "secret_detected": "Command contains credential-like text withheld from the model."}
    manual = withheld.get(outcome.fallback_reason)
    # Resolve only closed, supported request forms. A missed model flag must
    # never turn an unregistered destination into a trusted one.
    from backend.trusted_destinations import inspect_request, trusted
    detected = guarded_code = None
    verified = False
    low_review = (outcome.decision == "review" and outcome.confidence is not None
                  and 0 <= outcome.confidence < minimum_confidence)
    if not shadow and not manual and ("curl" in code or "requests" in code or "urllib" in code):
        detected, guarded_code = inspect_request(code, tool_type)
        if detected and outcome.fallback_reason:
            manual = "Command Guard could not verify this authentication request."
    if shadow or (outcome.fallback_reason and not manual):
        source = "deterministic_shadow" if shadow else "deterministic_fallback"
    else:
        path_only = _SHELL_PATH_ONLY if tool_type == "bash" else _PYTHON_PATH_ONLY
        if outcome.ssh_clear and path_only.fullmatch(code.strip()):
            original = hmads
            hmads = _without_ssh_matches(hmads, code)
            # Retain custom rules even if their category or description
            # overlaps a built-in SSH finding.
            user_rules = original.get("user_rules")
            if user_rules and _LEVEL_RANK[user_rules["level"]] > _LEVEL_RANK[hmads["level"]]:
                hmads = {**hmads, **user_rules}
        source = "guard_floor" if hmads["level"] != "safe" else "command_guard"
        flags = outcome.flagged
        # A weak destructive signal is still actionable unless we can prove
        # the complete operation recoverable. Never override an explicit block,
        # another risk, a custom rule or a model request for review.
        match = verified_removal.COMMAND.fullmatch(code) if tool_type == "bash" else None
        if flags:
            details["review_thresholds"] = dict(REVIEW_THRESHOLDS)
            if outcome.destructive_block_policy:
                details["review_thresholds"][DESTRUCTIVE] = .5
        if (match and not manual and not outcome.confirmed_blocks and outcome.decision == "allow"
                and (outcome.weak_destructive_flag or not flags) and hmads["level"] == "safe"
                and hmads.get("score") == 0 and not hmads.get("matched_patterns")
                and not hmads.get("blocked_patterns")):
            plan = verified_removal.verify(match, agent_context or {})
            if plan:
                flags = ()
                hmads = {**hmads, "_verified_removal": plan}
                details["reason"] = "Verified local lockfile matches the Git index and HEAD. Recovery is available."
                details["recovery"] = "git_verified"
            else:
                manual = "Only a clean local project lockfile verified against Git can be removed automatically."
                details["recovery"] = "unverified"
        candidate = None
        if (detected and flags in ((), (CREDENTIALS,)) and not outcome.confirmed_blocks
                and not manual and (outcome.decision == "allow" or low_review)
                and hmads["level"] in {"safe", "warning"}):
            flags = (CREDENTIALS,)
            if not outcome.credential_block_policy:
                candidate = detected
                verified = trusted(candidate)
                details["authentication"] = {**candidate, "trusted": verified}
                if verified:
                    flags = ()
                    if guarded_code:
                        hmads = {**hmads, "_guarded_code": guarded_code}
        details["actionable_flags"] = list(flags)
        meta["command_guard"] = list(flags)
        if CREDENTIALS in flags:
            hmads = _raise_for_credential_guard(hmads, _GuardVote([CREDENTIALS], outcome.credential_confidence))
            if hmads.get("decision_source") == "command_guard":
                source = "command_guard"
        comparison_floor = hmads["level"]
        block = outcome.confirmed_blocks or (outcome.decision == "block" and outcome.confident)
        review = manual or flags or outcome.decision in {"review", "block"}
        # Use the Safety page threshold for standalone reviews. The profile
        # still controls confident blocks and SSH clearance.
        # Only verified authentication can consume a credential flag. Preserve
        # the raw classifier fields and all independent HMADS findings.
        if (low_review and not flags and not manual and not block
                and (verified or _clean_read_only(code, tool_type, hmads))):
            review = False
            source = "guard_floor"
            meta["low_confidence_review_ignored"] = True
            meta["minimum_confidence"] = minimum_confidence
            details["hmads_fallback"] = "trusted_authentication" if verified else "read_only"
            details["minimum_confidence"] = minimum_confidence
        target = "dangerous" if block else "requires_approval" if review else "safe"
        if _LEVEL_RANK[target] > _LEVEL_RANK[hmads["level"]]:
            source = "command_guard"
            verdict = _model_verdict("block" if block else "review", source, meta,
                                     "Command Guard", "command_guard")
            verdict["score"] = max(verdict["score"], hmads.get("score", 0))
            for key in ("blocked_patterns", "reasons"):
                verdict[key] = list(hmads.get(key) or []) + verdict[key]
            hmads = {**hmads, **verdict}
        extra = [k for k in flags if k != CREDENTIALS]
        if extra or manual:
            reason = (manual or
                      "Command Guard detected " + ", ".join(k.replace("_", " ") for k in extra) + ".")
            hmads = {**hmads, "reasons": [*hmads.get("reasons", []), reason],
                     "blocked_patterns": list(dict.fromkeys([*hmads.get("blocked_patterns", []), *extra]))}
            if hmads.get("requires_approval"):
                info = hmads.get("approval_info") or {}
                hmads["approval_info"] = {
                    **info, "description": (info.get("description", "") + " " + reason).strip(),
                    "categories": list(dict.fromkeys([*info.get("categories", []), *extra])),
                }
        if hmads["level"] == "requires_approval":
            reasons = []
            if source == "guard_floor":
                reasons.append("HMADS requires approval for " + (", ".join(hmads.get("blocked_patterns") or []) or "the combined rule score") + ".")
            if manual:
                reasons.append(manual)
            if candidate:
                if "targets" in candidate:
                    reasons.append("Every destination and credential pair must be trusted. Check Trusted Destinations in Safety.")
                elif not verified:
                    reasons.append(f"{candidate['origin']} is not trusted for {candidate['credential']} authentication.")
                    hmads["approval_info"] = {**(hmads.get("approval_info") or {}), "trust_candidate": candidate}
            elif flags:
                if detected and outcome.credential_block_policy:
                    reasons.append("Credential access is restricted by the Command Guard policy.")
                else:
                    reasons.append("Command Guard flagged " + ", ".join(k.replace("_", " ") for k in flags) + ".")
            if outcome.decision == "review":
                reasons.append("The decision model requested manual review.")
                if outcome.confidence is not None and outcome.confidence < minimum_confidence:
                    if candidate:
                        reasons.append("The trusted authentication exception does not apply.")
                    elif outcome.flagged:
                        reasons.append("Flagged risks require review even at low model confidence.")
                    else:
                        reasons.append("The command could not be verified as read-only.")
            elif outcome.decision == "block":
                reasons.append("Model confidence was too low to enforce a block.")
            if reasons:
                details["reason"] = " ".join(reasons)
                if candidate:
                    hmads["reasons"] = reasons
                    hmads["approval_info"]["description"] = details["reason"]
    # Compute only after the active verdict is final. Shadow failures must
    # never affect dispatch, approval, or fallback handling.
    try:
        from backend.tools.lib.command_guard_shadow import compare
        comparison = compare(code, tool_type, outcome, comparison_floor, hmads["level"],
                             manual=bool(manual), verified=verified or "_verified_removal" in hmads)
        if comparison is not None:
            details["maximum_risk_shadow"] = comparison
    except Exception:
        logger.warning("Command Guard shadow comparison unavailable")
    return {**hmads, "decision_details": details, "decision_source": source,
            "decim_safety": {**(hmads.get("decim_safety") or {}), **meta, "decision_source": source}}


def _raise_for_credential_guard(result: dict, guard: "_GuardVote | None") -> dict:
    """Raise a verdict to approval when Command Guard detected access to credentials.

    Applies at any confidence (a hesitant "yes" still asks the user) and never
    lowers a verdict that already needs approval or is blocked.
    """
    if guard is None or not guard.flagged \
            or _LEVEL_RANK.get(result.get("level"), 0) >= _LEVEL_RANK["requires_approval"]:
        return result
    info = _generate_approval_info(["credential_access"], 1)
    info.update({"risk_level": "high",
                 "description": "This action may read or change SSH files, tokens or other credentials."})
    guarded = dict(result)
    guarded.update({
        "level": "requires_approval",
        "score": max(result.get("score", 0), 14),
        "reasons": list(result.get("reasons") or []) + ["Command Guard detected a possible read or overwrite of SSH files or other credentials."],
        "blocked_patterns": list(result.get("blocked_patterns") or []) + ["credential_access"],
        "requires_approval": True,
        "approval_info": info,
        "decision_source": "command_guard",
        "decim_safety": {**(result.get("decim_safety") or {}), "decision_source": "command_guard",
                         "credential_confidence": guard.confidence,
                         "model_level": result.get("level")},
    })
    logger.warning("[safety_pipeline] Credential guard raised %s -> requires_approval", result.get("level"))
    return guarded


def _model_verdict(decision: str, source: str, metadata: dict,
                   label: str, pattern_prefix: str) -> dict:
    """Build the public verdict for an accepted enforce-mode model decision."""
    level = {"allow": "safe", "review": "requires_approval", "block": "dangerous"}[decision]
    result = {
        "level": level,
        "score": 0,
        "reasons": [],
        "blocked_patterns": [],
        "requires_approval": level == "requires_approval",
        "approval_info": None,
        "decision_source": source,
        "decim_safety": {**metadata, "decision_source": source},
    }
    if level == "requires_approval":
        result.update({
            "score": 8,
            "reasons": [f"{label} requires manual approval."],
            "blocked_patterns": [f"{pattern_prefix}_review"],
            "approval_info": _generate_approval_info([f"{pattern_prefix}_review"], 0),
        })
    elif level == "dangerous":
        result.update({
            "score": 15,
            "reasons": [f"{label} blocked this execution."],
            "blocked_patterns": [f"{pattern_prefix}_block"],
        })
    return result


# Severity order used by the HMADS floor: a floor may only move a verdict up.
_LEVEL_RANK = {"safe": 0, "warning": 1, "requires_approval": 2, "dangerous": 3}


def _apply_hmads_floor(result: dict, deterministic: dict) -> dict:
    """Raise *result* to the user-rule verdict when it is stricter.

    The HMADS floor exists because a model cannot know platform-local policy
    (``git add -A`` is a local staging rule, not a general security rule), so
    only rules the user defined in HMADS may floor a confident DMSS decision;
    built-in rules never do.  A floored verdict keeps the DMSS metadata for
    auditing but is attributed to the rules (`decision_source="decim_floor"`),
    and it can never be *more* permissive than the DMSS decision.
    """
    model_level = result.get("level") or "safe"
    user_verdict = (deterministic or {}).get("user_rules") or {}
    floor_level = user_verdict.get("level") or "safe"
    meta = dict(result.get("decim_safety") or {})
    if _LEVEL_RANK.get(floor_level, 0) <= _LEVEL_RANK.get(model_level, 0):
        meta["hmads_floor"] = floor_level
        result["decim_safety"] = meta
        return result

    floored = dict(user_verdict)
    floored["decision_source"] = "decim_floor"
    floored["decim_safety"] = {
        **meta,
        "decision_source": "decim_floor",
        "model_level": model_level,
        "hmads_floor": floor_level,
    }
    floored["reasons"] = list(user_verdict.get("reasons") or []) + [
        f"User HMADS rule raised the DMSS verdict ({model_level} → {floor_level})."
    ]
    floored["requires_approval"] = floor_level in {"requires_approval", "dangerous"}
    logger.warning(
        "[dmss] User HMADS rule raised the model verdict: model=%s floor=%s categories=%s",
        model_level, floor_level, ",".join(user_verdict.get("blocked_patterns") or []),
    )
    return floored


def _elapsed_ms(started: float) -> int:
    return int(round((time.perf_counter() - started) * 1000))


_LEVEL_TO_DECISION = {
    "safe": "allow",
    "warning": "allow",
    "requires_approval": "review",
    "dangerous": "block",
}


def verdict_provenance(safety: dict | None) -> dict:
    """Return a compact, UI-safe description of who produced a safety verdict.

    Used by the chat timeline to show whether an execution was cleared or
    stopped by Decim Safety (DMSS), by the deterministic rule engine, or by a
    human approval.  Deliberately excludes the provider endpoint, provider key,
    model product name and any credential — the same disclosure policy as
    ``routes/decim_safety.py``.

    Shape::

        {source, mode, level, decision, model_decision, confidence,
         event_id, blocked_patterns[:6], reasons[:4]}
    """
    if not isinstance(safety, dict):
        return {}
    meta = safety.get("decim_safety") or {}
    decision_source = meta.get("decision_source") or safety.get("decision_source")
    if decision_source == "decim":
        source, mode = "dmss", "enforce"
    elif decision_source == "deterministic_shadow":
        source, mode = "rules", "shadow"
    elif decision_source == "deterministic_fallback":
        source, mode = "rules", "fallback"
    elif decision_source in {"ssh_guard", "command_guard"}:
        source, mode = "guard", "enforce"
    elif decision_source == "vote":
        # HMADS and a less-than-confident DMSS answer disagreed or agreed; the
        # stricter one stands, so the badge names the rules, not the model.
        source, mode = "rules", "vote"
    elif decision_source == "decim_floor":
        # DMSS answered, HMADS overruled it: attribute the decision to the rules
        # so the badge never claims the model cleared something it did not.
        source, mode = "rules", "enforce"
    else:
        source, mode = "rules", None
    level = safety.get("level") or "safe"
    confidence = meta.get("model_confidence")
    try:
        confidence = round(float(confidence), 3) if confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    return {
        "source": source,
        "mode": mode,
        "level": level,
        "decision": _LEVEL_TO_DECISION.get(level, "allow"),
        "model_decision": meta.get("model_decision"),
        "confidence": confidence,
        "event_id": meta.get("event_id"),
        "blocked_patterns": [str(p) for p in (safety.get("blocked_patterns") or [])[:6]],
        "reasons": [str(r) for r in (safety.get("reasons") or [])[:4]],
    }


def _build_default_pipeline() -> SafetyPipeline:
    """Construct the default pipeline with system + custom rule checkers."""
    return SafetyPipeline()


# Module-level singleton (lazy-initialized to avoid circular imports)
_pipeline: SafetyPipeline | None = None


def get_safety_pipeline() -> SafetyPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = _build_default_pipeline()
    return _pipeline


def reset_safety_pipeline() -> None:
    """Drop the cached singleton (used by tests and settings changes)."""
    global _pipeline
    _pipeline = None


# Convenience alias
safety_pipeline = None  # Will be replaced on first access


def __getattr__(name: str):
    """Lazy initialization of safety_pipeline singleton."""
    if name == "safety_pipeline":
        return get_safety_pipeline()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
