import json
import logging
import math
import re
from datetime import datetime
from typing import Any, Dict, List

import requests
from flask import Blueprint, Response, jsonify, request

from backend import model_transfer
from backend.tools.lib.model_routing_contracts import AdapterKey, ContractValidationError, parse_capabilities
from models.db import db
from models.mixins.models import (
    LEGACY_MODEL_TYPES,
    MAX_AGENT_FALLBACKS,
    MODEL_TYPES,
    normalize_model_type,
)

_logger = logging.getLogger(__name__)

models_bp = Blueprint("models", __name__)

_SENSITIVE_MODEL_KEYS = frozenset({"api_key"})


def _sanitize_model(model: Dict[str, Any]) -> Dict[str, Any]:
    """Strip sensitive fields (api_key) from a model dict before API response."""
    for key in _SENSITIVE_MODEL_KEYS:
        model.pop(key, None)
    return model


def _sanitize_models(models: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for m in models:
        _sanitize_model(m)
    return models


_REASONING_EFFORT_VALUES = ("low", "medium", "high", "max")


def _normalize_reasoning_effort(data: Dict[str, Any]):
    """Normalize the optional per-model reasoning effort in place.

    An absent key leaves the stored value alone. Empty (or explicit null)
    clears it, so the provider's own default applies again. Returns an error
    message, or None when the value is acceptable.
    """
    if "reasoning_effort" not in data:
        return None
    value = data["reasoning_effort"]
    if value is None:
        data["reasoning_effort"] = None
        return None
    value = str(value).strip().lower()
    if not value:
        data["reasoning_effort"] = None
        return None
    if value not in _REASONING_EFFORT_VALUES:
        return f"reasoning_effort must be one of: {', '.join(_REASONING_EFFORT_VALUES)}"
    data["reasoning_effort"] = value
    return None


def _normalize_base_url(data: Dict[str, Any]):
    """Normalize the optional per-model connection source in place.

    Empty clears the override (the model inherits its provider's endpoint).
    Returns an error message, or None when the value is acceptable.
    """
    if "base_url" not in data:
        return None
    value = str(data["base_url"] or "").strip().rstrip("/")
    if value and not value.lower().startswith(("http://", "https://")):
        return "connection source must start with http:// or https://"
    data["base_url"] = value or None
    return None


@models_bp.route("/api/models", methods=["GET"])
def api_list_models():
    """List all models."""
    models = db.get_llm_models()
    return jsonify({"models": _sanitize_models(models)})


@models_bp.route("/api/models/choices", methods=["GET"])
def api_model_choices():
    """The enabled chat models with what the model picker (ev-model-picker.js) shows of them: name, provider, model id,
    context window, output limit, thinking, vision and temperature. Never a key or an address."""
    from routes.agents import _model_detail
    providers = {p["id"]: p.get("name", p["id"]) for p in db.get_providers()}
    models = []
    for m in db.get_enabled_llm_models():
        d = _model_detail(m)
        d["provider_name"] = providers.get(d["provider"], d["provider"])
        d["is_default"] = bool(m.get("is_default"))
        models.append(d)
    return jsonify({"models": models})


@models_bp.route("/api/models/export", methods=["GET"])
def api_export_models():
    """Download model configuration (models and their providers, no credentials) as JSON.

    Every model by default; repeat ?id= to export only those models.
    """
    models = db.get_llm_models()
    wanted = request.args.getlist("id")
    filename = f"evonic-models-{datetime.now():%Y%m%d}.json"
    if wanted:
        chosen = [db.get_model_by_id(model_id) for model_id in wanted]   # also accepts legacy ids
        chosen_ids = {m["id"] for m in chosen if m}
        if not chosen_ids:
            return jsonify({"error": "Model not found"}), 404
        models = [m for m in models if m["id"] in chosen_ids]
        if len(models) == 1:
            filename = f"evonic-model-{re.sub(r'[^A-Za-z0-9._-]+', '-', models[0]['id'])}-{datetime.now():%Y%m%d}.json"
    payload = model_transfer.build_export(db.get_providers(), models)
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# (minimum, maximum) for the numeric fields of an imported model
_IMPORT_INT_FIELDS = {
    "max_tokens": (1, 10_000_000), "timeout": (1, 86_400), "thinking_budget": (0, 10_000_000),
    "model_max_concurrent": (1, 1_000), "context_window": (0, 100_000_000),
}
_IMPORT_DEFAULTS = {
    "max_tokens": 32768, "timeout": 60, "thinking_budget": 0, "model_max_concurrent": 3, "context_window": 0,
}
_PROVIDER_ID = re.compile(r"[\w.:-]{1,64}")


def _clean_import_model(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Validate one model from an import file as creating it by hand would; raises ValueError."""
    data: Dict[str, Any] = {}
    for key in ("name", "provider", "model_name"):
        value = str(entry.get(key) or "").strip()
        if not value:
            raise ValueError(f"{key} is required")
        data[key] = value
    model_id = str(entry.get("id") or "").strip()
    if model_id and not re.fullmatch(r"\S{1,200}", model_id):
        raise ValueError("id must be 1-200 characters without whitespace")
    data["id"] = model_id or None

    if entry.get("type") not in MODEL_TYPES + LEGACY_MODEL_TYPES:
        raise ValueError(f"type must be one of: {', '.join(MODEL_TYPES)}")
    data["type"] = normalize_model_type(entry["type"])

    for key, (low, high) in _IMPORT_INT_FIELDS.items():
        value = entry.get(key)
        if value is None:
            data[key] = _IMPORT_DEFAULTS[key]
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"{key} must be a number from {low} to {high}")
        data[key] = int(value)
    temperature = entry.get("temperature")
    if temperature is not None:
        if (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
                or not math.isfinite(temperature) or not 0 <= temperature <= 2):
            raise ValueError("temperature must be a number from 0 to 2")
    data["temperature"] = temperature
    for key, default in (("thinking", 0), ("enabled", 1), ("vision_supported", 0)):
        value = entry.get(key, default)
        if not isinstance(value, (bool, int)) or value not in (0, 1, True, False):
            raise ValueError(f"{key} must be true or false")
        data[key] = int(value)

    data["is_default"] = 0   # an import never chooses the default model, whatever the file says
    data["base_url"] = entry.get("base_url")
    data["reasoning_effort"] = entry.get("reasoning_effort")
    error = _normalize_base_url(data) or _normalize_reasoning_effort(data)
    if error:
        raise ValueError(error)
    try:
        data["capabilities"] = parse_capabilities(entry.get("capabilities") or {
            "version": "model-capabilities/v1", "operations": {"chat": "advertised"},
            "schema_versions": [], "confidence": "unsupported", "data_egress": ["public"],
        }).to_dict()
    except ContractValidationError as e:
        raise ValueError(f"capabilities: {e}") from e
    return data


@models_bp.route("/api/models/import", methods=["POST"])
def api_import_models():
    """Import models (and any provider they need) from an export file.

    With dry_run the file is only checked and the outcome reported. Existing
    providers and models are never modified: a provider that is already here is
    reused, a model whose id is taken is skipped. Providers that have to be
    created come without credentials.
    """
    body = request.get_json(silent=True) or {}
    try:
        file_providers, file_models = model_transfer.parse_payload(body.get("data"))
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    dry_run = bool(body.get("dry_run"))

    existing_providers = {p["id"] for p in db.get_providers()}
    current_models = db.get_llm_models()
    existing_models = {m["id"] for m in current_models}

    providers_report: Dict[str, List[Any]] = {"create": [], "existing": [], "errors": []}
    models_report: Dict[str, List[Any]] = {"create": [], "skipped": [], "errors": []}

    # Providers: reuse what is here, otherwise plan a creation without credentials
    new_providers: Dict[str, Dict[str, Any]] = {}
    bad_providers: Dict[str, str] = {}
    for entry in file_providers:
        pid = str(entry.get("id") or "").strip()
        if pid in existing_providers:
            providers_report["existing"].append(pid)
            continue
        if pid in new_providers or pid in bad_providers:
            continue
        try:
            if not _PROVIDER_ID.fullmatch(pid):
                raise ValueError("id must be 1-64 letters, digits, '.', ':', '_' or '-'")
            new_providers[pid] = db._normalize_provider_data({
                "id": pid, "name": str(entry.get("name") or pid).strip() or pid,
                "type": str(entry.get("type") or "remote"), "base_url": entry.get("base_url") or "",
                "adapter_key": entry.get("adapter_key"), "api_format": entry.get("api_format") or "openai",
                "enabled": 1 if entry.get("enabled", True) else 0,
                "auth_type": "api_key", "credential_source": "api_key",
            })
        except ValueError as e:
            bad_providers[pid] = str(e)
            providers_report["errors"].append({"id": pid, "error": str(e)})

    # Models: validate each one, skip the ones already here
    planned: List[Dict[str, Any]] = []
    seen_ids = set()
    for entry in file_models:
        label = str(entry.get("id") or entry.get("name") or "?")
        try:
            data = _clean_import_model(entry)
            provider = data["provider"]
            if provider in bad_providers:
                raise ValueError(f"provider {provider} is invalid: {bad_providers[provider]}")
            if provider not in existing_providers and provider not in new_providers:
                raise ValueError(f"unknown provider: {provider}")
        except ValueError as e:
            models_report["errors"].append({"id": label, "error": str(e)})
            continue
        if data["id"] and (data["id"] in existing_models or data["id"] in seen_ids):
            models_report["skipped"].append({"id": data["id"], "name": data["name"], "reason": "already exists"})
            continue
        if data["id"]:
            seen_ids.add(data["id"])
        planned.append(data)

    if dry_run:
        providers_report["create"] = [
            pid for pid in new_providers if any(m["provider"] == pid for m in planned)
        ]
        models_report["create"] = [{"id": m["id"], "name": m["name"]} for m in planned]
    else:
        # Only a provider that some model needs is created
        for pid, data in new_providers.items():
            if not any(m["provider"] == pid for m in planned):
                continue
            try:
                db.create_provider(data)
                providers_report["create"].append(pid)
            except Exception as e:
                bad_providers[pid] = str(e)
                providers_report["errors"].append({"id": pid, "error": str(e)})
        for data in planned:
            label = data["id"] or data["name"]
            if data["provider"] in bad_providers:
                models_report["errors"].append({"id": label, "error": f"provider {data['provider']} could not be created"})
                continue
            try:
                new_id = db.create_model({k: v for k, v in data.items() if k != "id" or v})
            except Exception as e:
                models_report["errors"].append({"id": label, "error": str(e)})
                continue
            models_report["create"].append({"id": new_id, "name": data["name"]})

    return jsonify({
        "success": True,
        "dry_run": dry_run,
        "providers": providers_report,
        "models": models_report,
        # created providers carry no credentials; the user adds them in the provider settings
        "needs_credentials": providers_report["create"],
    })


@models_bp.route("/api/models/<path:model_id>", methods=["GET"])
def api_get_model(model_id):
    """Get a single model."""
    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"error": "Model not found"}), 404
    return jsonify(_sanitize_model(model))


@models_bp.route("/api/models", methods=["POST"])
def api_create_model():
    """Create a new model."""
    data = request.get_json()
    if (
        not data
        or not data.get("name")
        or not data.get("type")
        or not data.get("provider")
        or not data.get("model_name")
    ):
        return jsonify(
            {
                "success": False,
                "error": "name, type, provider, and model_name are required",
            }
        ), 400

    # A model is a chat LLM or a decision model; legacy locality values read as LLM.
    if data["type"] not in MODEL_TYPES + LEGACY_MODEL_TYPES:
        return jsonify({"success": False, "error": f"type must be one of: {', '.join(MODEL_TYPES)}"}), 400
    data["type"] = normalize_model_type(data["type"])

    if "api_key" in data:
        return jsonify({"success": False, "error": "new models must inherit credentials from their provider"}), 400
    error = _normalize_base_url(data) or _normalize_reasoning_effort(data)
    if error:
        return jsonify({"success": False, "error": error}), 400
    try:
        data["capabilities"] = parse_capabilities(data.get("capabilities") or {
            "version": "model-capabilities/v1", "operations": {"chat": "advertised"},
            "schema_versions": [], "confidence": "unsupported", "data_egress": ["public"],
        }).to_dict()
    except ContractValidationError as e:
        return jsonify({"success": False, "error": str(e), "code": e.code, "path": e.path}), 400

    # Validate provider exists in DB
    provider = db.get_provider(data["provider"])
    if not provider:
        return jsonify(
            {"success": False, "error": f"Unknown provider: {data['provider']}. Create it first via Settings > Providers."}
        ), 400

    try:
        new_id = db.create_model(
            {
                "id": data.get("id"),
                "name": data["name"],
                "type": data["type"],
                "provider": data["provider"],
                "base_url": data.get("base_url"),
                "api_key": data.get("api_key"),
                "model_name": data["model_name"],
                "max_tokens": data.get("max_tokens", 32768),
                "timeout": data.get("timeout", 60),
                "thinking": data.get("thinking", 0),
                "thinking_budget": data.get("thinking_budget", 0),
                "reasoning_effort": data.get("reasoning_effort"),
                "temperature": data.get("temperature"),
                "enabled": data.get("enabled", 1),
                "is_default": data.get("is_default", 0),
                "model_max_concurrent": data.get("model_max_concurrent", 3),
                "vision_supported": data.get("vision_supported", 0),
                "context_window": data.get("context_window", 0),
                "capabilities": data.get("capabilities", {}),
            }
        )
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 409

    # If this is set as default, unset other defaults
    if data.get("is_default") and data["type"] != "decision":
        with db._connect() as conn:
            conn.execute("UPDATE llm_models SET is_default = 0")
            conn.execute("UPDATE llm_models SET is_default = 1 WHERE id = ?", (new_id,))
            conn.commit()

    return jsonify({"success": True, "model_id": new_id})


@models_bp.route("/api/models/<path:model_id>", methods=["PUT"])
def api_update_model(model_id):
    """Update a model."""
    data = request.get_json()
    if not data:
        return jsonify({"success": False, "error": "No data provided"}), 400

    # Resolve to the canonical id (accepts legacy ids)
    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"success": False, "error": "Model not found"}), 404
    model_id = model["id"]

    # Credentials stay provider-owned; the connection source may be overridden per model.
    if "api_key" in data:
        return jsonify({"success": False, "error": "model credentials are provider-owned; edit the provider instead"}), 400
    error = _normalize_base_url(data) or _normalize_reasoning_effort(data)
    if error:
        return jsonify({"success": False, "error": error}), 400
    if "capabilities" in data:
        try:
            data["capabilities"] = parse_capabilities(data["capabilities"]).to_dict()
        except ContractValidationError as e:
            return jsonify({"success": False, "error": str(e), "code": e.code, "path": e.path}), 400
    if "type" in data:
        if data["type"] not in MODEL_TYPES + LEGACY_MODEL_TYPES:
            return jsonify({"success": False, "error": f"type must be one of: {', '.join(MODEL_TYPES)}"}), 400
        data["type"] = normalize_model_type(data["type"])
    if data.get("is_default") and data.get("type", model.get("type")) == "decision":
        return jsonify({"success": False, "error": "a decision model cannot be the default chat model"}), 400

    # If setting as default, unset other defaults
    if data.get("is_default"):
        with db._connect() as conn:
            conn.execute("UPDATE llm_models SET is_default = 0")
            conn.execute(
                "UPDATE llm_models SET is_default = 1 WHERE id = ?", (model_id,)
            )
            conn.commit()

    success = db.update_model(model_id, data)
    if not success:
        return jsonify(
            {"success": False, "error": "Model not found or no changes made"}
        ), 404

    if "model_max_concurrent" in data:
        try:
            from backend.agent_runtime.runtime import AgentRuntime

            if AgentRuntime._concurrency_mgr:
                AgentRuntime._concurrency_mgr.refresh_model_limit(model_id)
        except Exception:
            pass

    return jsonify({"success": True})


@models_bp.route("/api/models/<path:model_id>", methods=["DELETE"])
def api_delete_model(model_id):
    """Delete a model."""
    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"success": False, "error": "Model not found"}), 404
    references = db.get_model_references(model["id"])
    db.delete_model(model["id"])
    return jsonify({"success": True, "affected_references": references})


@models_bp.route("/api/models/<path:model_id>/clone", methods=["POST"])
def api_clone_model(model_id):
    """Clone an existing model with new ID, keeping all config except default flag."""
    source = db.get_model_by_id(model_id)
    if not source:
        return jsonify({"success": False, "error": "Model not found"}), 404

    clone_data = {
        "name": f"Copy of {source['name']}",
        "type": source.get("type"),
        "provider": source.get("provider"),
        "model_name": source.get("model_name"),
        "max_tokens": source.get("max_tokens", 32768),
        "timeout": source.get("timeout", 60),
        "thinking": source.get("thinking", 0),
        "thinking_budget": source.get("thinking_budget", 0),
        "reasoning_effort": source.get("reasoning_effort"),
        "temperature": source.get("temperature"),
        "enabled": source.get("enabled", 1),
        "is_default": 0,
        "model_max_concurrent": source.get("model_max_concurrent", 1),
        "api_format": source.get("api_format", "openai"),
        "vision_supported": source.get("vision_supported", 0),
        "context_window": source.get("context_window", 0),
        "capabilities": source.get("capabilities", {}),
    }
    new_id = db.create_model(clone_data)
    return jsonify({"success": True, "model_id": new_id})


@models_bp.route("/api/models/<path:model_id>/set-default", methods=["POST"])
def api_set_default_model(model_id):
    """Set a model as global default."""
    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"error": "Model not found"}), 404
    if model.get("type") == "decision":
        return jsonify({"success": False, "error": "a decision model cannot be the default chat model"}), 400

    with db._connect() as conn:
        conn.execute("UPDATE llm_models SET is_default = 0")
        conn.execute("UPDATE llm_models SET is_default = 1 WHERE id = ?", (model["id"],))
        conn.commit()

    return jsonify({"success": True})


@models_bp.route("/api/models/<path:model_id>/ping", methods=["POST"])
def api_ping_model(model_id):
    """Send a one-word prompt through the model itself to prove it can be reached.

    Unlike /test (which only checks the provider endpoint) this goes through the
    same client agents use, so credentials, routing and the model name are all
    exercised. No fallback is allowed: a dead model must not look alive because
    another one answered.

    Reachability is decided by whether the server answered at all: an HTTP 200
    completion whose budget was consumed by reasoning still proves the endpoint,
    the credentials and the model name are good, so it is reported as reachable
    with a note instead of as "Unreachable".
    """
    import time
    from backend.llm_client import LLMClient

    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"success": False, "error": "Model not found"}), 404
    model = db.resolve_model_config(model)
    config = {
        "provider": model.get("provider"),
        "base_url": model.get("base_url"),
        "api_key": model.get("api_key"),
        "model_name": model.get("model_name"),
        "full_error_detail": True,
        # A ping that hangs for minutes is itself an answer.
        "timeout": min(int(model.get("timeout") or 60), 30),
        "thinking": False,
        "thinking_budget": 0,
        "max_tokens": 32,
        "context_window": model.get("context_window"),
        "temperature": model.get("temperature"),
        "vision_supported": bool(model.get("vision_supported")),
        "api_format": model.get("api_format", "openai"),
    }
    # Thinking models (Groot/Qwen-style chat templates) open every reply with a
    # reasoning block, so a tiny ping budget is gone before any content exists.
    # Self-hosted OpenAI-compatible servers can skip that block when asked via
    # the chat template; cloud APIs reject the field, hence provider_type gate.
    if model.get("provider_type") == "local" and model.get("thinking"):
        config["chat_template_kwargs"] = {"enable_thinking": False}
    started = time.monotonic()
    try:
        result = LLMClient(model_config=config, _allow_fallback=False).chat_completion(
            messages=[{"role": "user", "content": "Reply with the single word: pong"}],
            tools=None, temperature=0.0, enable_thinking=False, max_tokens=32,
        )
    except Exception as exc:  # network errors, bad credentials, missing CLI ...
        _logger.info("Model ping failed for %s: %s", model_id, exc)
        return jsonify({"success": False, "error": str(exc),
                        "latency_ms": int((time.monotonic() - started) * 1000)})
    latency = int((time.monotonic() - started) * 1000)
    if not result.get("success"):
        # "answered" means the server returned HTTP 200 with a completion: it is
        # reachable, it just spent the whole budget on reasoning. Reporting that
        # as "Unreachable" is a false negative, so surface it as a reachable ping
        # with an explanatory note instead.
        if result.get("answered"):
            return jsonify({
                "success": True,
                "latency_ms": latency,
                "reply": "",
                "reasoning_only": True,
                "note": "Model answered, but reasoning used the whole token budget",
            })
        detail = result.get("error_detail") or result.get("error") or result.get("error_type") or "No response"
        if isinstance(detail, dict):
            detail = json.dumps(detail, ensure_ascii=False, indent=2)
        return jsonify({"success": False, "error": str(detail), "latency_ms": latency})
    reply = ""
    try:
        message = (result.get("response") or {}).get("choices", [{}])[0].get("message", {})
        reply = (message.get("content") or "").strip()
    except (AttributeError, IndexError, TypeError):
        pass
    return jsonify({"success": True, "latency_ms": latency, "reply": reply[:80]})


def _systemone_model_probe(model_id: str, model: Dict[str, Any]):
    """Probe a native ``systemone.questions.v1`` model with its real decision contract."""
    from backend.tools.lib import systemone_probe

    route = db.resolve_model_route(model_id) if hasattr(db, "resolve_model_route") else None
    endpoint = (route.provider.endpoint if route else None) or model.get("base_url")
    if not endpoint:
        return jsonify({"success": False, "error": "No base_url configured", "status_code": 400}), 400

    payload, status = systemone_probe.run_probe(
        endpoint,
        model_name=model.get("model_name"),
        api_key=model.get("api_key"),
        timeout=model.get("timeout"),
        label=model_id,
    )
    if payload.get("success"):
        _logger.info(
            "systemone probe ok model=%s endpoint=%s latency_ms=%s",
            model_id, endpoint, payload.get("latency_ms"),
        )
    else:
        _logger.info(
            "systemone probe failed model=%s endpoint=%s status=%s",
            model_id, endpoint, payload.get("status_code"),
        )
    return jsonify(payload), status


@models_bp.route("/api/models/<path:model_id>/test", methods=["POST"])
def api_test_model(model_id):
    """Test connection to model endpoint."""
    model = db.get_model_by_id(model_id)
    if not model:
        return jsonify({"error": "Model not found"}), 404

    try:
        model = db.resolve_model_config(model)
        api_format = model.get("api_format", "openai")
        provider_id = model.get("provider", "")

        if api_format == "claude_cli":
            from backend.provider.claude_cli import get_status
            status = get_status(force=True)
            if status["logged_in"]:
                return jsonify({"success": True, "message": f"Claude Code CLI {status['version']} ready"})
            return jsonify({"success": False, "error": status["error"]})

        if api_format == "agy_cli":
            from backend.provider.agy_cli import get_status
            status = get_status(force=True)
            if status["logged_in"]:
                return jsonify({"success": True, "message": f"Antigravity CLI {status['version']} ready"})
            return jsonify({"success": False, "error": status["error"]})

        if api_format == "codex":
            from backend.provider.oauth_codex import get_valid_token
            token = get_valid_token(db, provider_id)
            if not token:
                return jsonify({"success": False, "error": "Not connected. Complete OAuth flow first."})
            from backend.provider.codex_client import CodexClient
            base_url = model.get("base_url") or "https://chatgpt.com/backend-api/codex"
            client = CodexClient(token, base_url)
            result = client.test_connection()
            return jsonify(result)

        # Native decision models speak their own contract: a real decision probe
        # replaces the OpenAI-style ``GET {base_url}/models`` health check, which
        # does not exist under a ``/v1/systemone`` endpoint.
        if model.get("adapter_key") == AdapterKey.SYSTEMONE_QUESTIONS_V1.value:
            return _systemone_model_probe(model_id, model)

        # Try to reach the base URL
        base_url = model.get("base_url")
        if not base_url:
            return jsonify({"success": False, "error": "No base_url configured"}), 400

        if api_format == "ollama":
            models_url = f"{base_url}/tags"
        else:
            models_url = f"{base_url}/models"
        headers = {"Content-Type": "application/json"}
        if model.get("api_key"):
            headers["Authorization"] = f"Bearer {model['api_key']}"

        response = requests.get(models_url, headers=headers, timeout=10)

        if response.status_code == 200:
            try:
                data = response.json()
            except json.JSONDecodeError:
                raw_snippet = response.text[:500]
                _logger.error(
                    "Failed to parse JSON from %s (HTTP 200). Raw response: %s",
                    models_url,
                    raw_snippet,
                )
                return jsonify(
                    {
                        "success": False,
                        "error": f"Received invalid (non-JSON) response from {base_url}. "
                        f"The provider returned HTTP 200 but the body is not valid JSON. "
                        f"Raw response snippet: {raw_snippet}",
                        "status_code": 200,
                    }
                ), 502
            if api_format == "ollama":
                models_list = data.get("models") or []
            else:
                models_list = data.get("data") or data.get("models") or []
            return jsonify(
                {
                    "success": True,
                    "message": f"Connected to {base_url}",
                    "available_models": len(models_list),
                    "response_headers": dict(response.headers),
                }
            )
        else:
            return jsonify(
                {
                    "success": False,
                    "error": f"HTTP {response.status_code}: {response.text[:200]}",
                    "status_code": response.status_code,
                }
            )

    except requests.exceptions.Timeout:
        return jsonify(
            {
                "success": False,
                "error": f"Connection timed out to {model.get('base_url')}",
            }
        ), 408
    except requests.exceptions.ConnectionError as e:
        return jsonify(
            {"success": False, "error": f"Connection error: {str(e)[:200]}"}
        ), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Error: {str(e)[:200]}"}), 500


@models_bp.route("/api/agents/<agent_id>/model", methods=["GET"])
def api_get_agent_model(agent_id):
    """Get the agent's model chain: primary model plus ordered fallbacks."""
    agent = db.get_agent(agent_id)
    if not agent:
        return jsonify({"error": "Agent not found"}), 404

    model = db.get_agent_model(agent_id)
    if model:
        _sanitize_model(model)
    fallback_ids = db.get_agent_fallback_model_ids(agent_id)
    fallback_models = db.get_agent_fallback_models(agent_id)
    for fallback_model in fallback_models:
        _sanitize_model(fallback_model)
    # The global default chain an agent follows when it has no model of its own.
    from backend.default_model_chain import get_fallback_ids as _default_fallback_ids
    default_model = db.get_default_model() or {}
    return jsonify(
        {
            "agent_id": agent_id,
            "model_id": agent.get("model_id"),
            "model": model,
            "fallback_model_ids": fallback_ids,
            "fallback_models": fallback_models,
            # Legacy single-fallback fields (first chain entry).
            "fallback_model_id": fallback_ids[0] if fallback_ids else None,
            "fallback_model": fallback_models[0] if fallback_models else None,
            "fallback_max": MAX_AGENT_FALLBACKS,
            "global_default": {
                "model_id": default_model.get("id"),
                "fallback_model_ids": _default_fallback_ids(db),
            },
        }
    )


@models_bp.route("/api/agents/<agent_id>/model", methods=["POST"])
def api_set_agent_model(agent_id):
    """Set the agent's primary model and/or ordered fallback chain."""
    agent = db.get_agent(agent_id)
    if not agent:
        return jsonify({"error": "Agent not found"}), 404

    data = request.get_json(silent=True) or {}

    # Primary model (None means "clear" → use global default). Only touched
    # when the caller sends it, so a fallback-only update cannot wipe it.
    if "model_id" in data:
        model_id = data.get("model_id") or None
        success = db.set_agent_model(agent_id, model_id)
        if not success and model_id:
            return jsonify({"success": False, "error": "Failed to set primary model"}), 400

    # Ordered fallback chain; the legacy single id is read as a one-model chain.
    chain = None
    if "fallback_model_ids" in data:
        raw = data.get("fallback_model_ids")
        if raw is None:
            chain = []
        elif isinstance(raw, list):
            chain = raw
        elif isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = None
            chain = parsed if isinstance(parsed, list) else [raw]
        else:
            return jsonify({"success": False, "error": "fallback_model_ids must be a list"}), 400
    elif "fallback_model_id" in data:
        legacy_id = data.get("fallback_model_id") or None
        chain = [legacy_id] if legacy_id else []

    if chain is not None and not db.set_agent_fallback_models(agent_id, chain):
        return jsonify({"success": False, "error": "Failed to set fallback models"}), 400

    return jsonify(
        {
            "success": True,
            "model_id": db.get_agent(agent_id).get("model_id"),
            "fallback_model_ids": db.get_agent_fallback_model_ids(agent_id),
        }
    )



@models_bp.route("/api/agents/<agent_id>/model/reset", methods=["POST"])
def api_reset_agent_active_model(agent_id):
    """Reset the agent's active fallback model, returning to the primary model."""
    import json as _json

    agent = db.get_agent(agent_id)
    if not agent:
        return jsonify({"error": "Agent not found"}), 404

    raw = db.get_agent_state(agent_id=agent_id)
    if not raw:
        return jsonify({"result": "No agent state found — nothing to reset."})

    try:
        data = _json.loads(raw)
    except _json.JSONDecodeError:
        return jsonify({"error": "Failed to parse agent state"}), 500

    if "active_fallback_model_id" not in data:
        return jsonify({"result": "No active fallback model to reset."})

    fb_id = data.pop("active_fallback_model_id", None)
    db.upsert_agent_state(_json.dumps(data), agent_id=agent_id)

    return jsonify({
        "success": True,
        "result": f"Fallback model ({fb_id}) has been cleared. The agent will use its primary model on the next turn."
    })
