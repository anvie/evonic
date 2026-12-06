"""/model and /status must report the model the session actually runs with.

A session-level ``model_override_id`` (set from the UI model dialog) wins over
the agent's fallback and primary model — exactly like the runtime picks it.
Regression coverage for kanban task #960.
"""

import json

from backend.slash_commands import (
    execute_command,
    _effective_session_model,
    _resolve_effective_model,
)

AGENT = "mo_agent"
SESSION = "s1"


def _setup(db):
    db.create_provider({"id": "mo-prov", "name": "MO", "type": "remote",
                        "endpoint": "https://x.example.invalid/v1",
                        "adapter_key": "openai.chat_completions.v1"})
    # Creation order fixes shortcodes: mo-a=1, mo-b=2, mo-c=3, mo-off=4.
    db.create_model({"id": "mo-a", "name": "MO A", "type": "remote", "provider": "mo-prov",
                     "model_name": "mo-a-model", "enabled": True})
    db.create_model({"id": "mo-b", "name": "MO B", "type": "remote", "provider": "mo-prov",
                     "model_name": "mo-b-model", "enabled": True})
    db.create_model({"id": "mo-c", "name": "MO C", "type": "remote", "provider": "mo-prov",
                     "model_name": "mo-c-model", "enabled": True})
    db.create_model({"id": "mo-off", "name": "MO OFF", "type": "remote", "provider": "mo-prov",
                     "model_name": "mo-off-model", "enabled": False})
    db.create_agent({"id": AGENT, "name": "MO Agent", "model_id": "mo-a"})
    # Chat DBs (agent/session state) are not covered by the temp-main-db
    # fixture — reset them so tests cannot leak state into each other.
    db.upsert_agent_state(json.dumps({}), AGENT)
    db.upsert_session_state(SESSION, "{}", agent_id=AGENT)


def _set_override(db, model_id):
    db.upsert_session_state(
        SESSION, json.dumps({"model_override_id": model_id}), agent_id=AGENT)


def _set_fallback(db, model_id):
    db.upsert_agent_state(
        json.dumps({"active_fallback_model_id": model_id}), AGENT)


def _model(session=SESSION, agent=AGENT):
    return execute_command("model", "", session, agent, "user-1")


def _label(db, model_id):
    """Expected ``name (model_name) [#shortcode]`` label for a model row."""
    m = db.get_model_by_id(model_id)
    return f"{m['name']} ({m['model_name']}) [#{m['shortcode']}]"


# ---------------------------------------------------------------------------
# /model (no args)
# ---------------------------------------------------------------------------

def test_model_shows_session_override():
    from models.db import db

    _setup(db)
    _set_override(db, "mo-c")

    out = _model()

    assert _label(db, "mo-c") in out
    assert "(session override)" in out
    # The agent default is still mentioned, but clearly labelled as default.
    assert f"Agent default: {_label(db, 'mo-a')}" in out
    assert "**Current model:** MO A" not in out


def test_model_override_beats_active_fallback():
    from models.db import db

    _setup(db)
    _set_fallback(db, "mo-b")
    _set_override(db, "mo-c")

    out = _model()

    assert "MO C" in out
    assert "(session override)" in out
    # Consistent with the runtime: an active override hides the fallback line.
    assert "fallback" not in out


def test_model_ignores_disabled_override():
    from models.db import db

    _setup(db)
    _set_override(db, "mo-off")

    out = _model()

    assert _label(db, "mo-a") in out
    assert "session override" not in out
    assert "MO OFF" not in out


def test_model_ignores_deleted_override():
    from models.db import db

    _setup(db)
    _set_override(db, "ghost-model")

    out = _model()

    assert _label(db, "mo-a") in out
    assert "session override" not in out


def test_model_fallback_still_reported_without_override():
    from models.db import db

    _setup(db)
    _set_fallback(db, "mo-b")

    out = _model()

    assert _label(db, "mo-b") in out
    assert "(fallback)" in out


def test_model_regression_without_session_state():
    from models.db import db

    _setup(db)

    out = _model()

    # Legacy behaviour: plain primary model, no labels.
    assert out.startswith(f"**Current model:** {_label(db, 'mo-a')}")
    assert "session override" not in out
    assert "fallback" not in out
    assert "Agent default" not in out


# ---------------------------------------------------------------------------
# /model list
# ---------------------------------------------------------------------------

def test_model_list_marks_effective_model():
    from models.db import db

    _setup(db)
    _set_override(db, "mo-c")

    out = execute_command("model", "list", SESSION, AGENT, "user-1")

    lines = out.split("\n")
    c_line = next(l for l in lines if "MO C" in l)
    a_line = next(l for l in lines if "MO A" in l)
    assert "✓" in c_line
    assert "✓" not in a_line
    # Footer explains the override and the agent default.
    assert "session override" in out
    assert "**Agent default:** MO A" in out


def test_model_list_regression_marks_agent_model():
    from models.db import db

    _setup(db)

    out = execute_command("model", "list", SESSION, AGENT, "user-1")

    lines = out.split("\n")
    a_line = next(l for l in lines if "MO A" in l)
    c_line = next(l for l in lines if "MO C" in l)
    assert "✓" in a_line
    assert "✓" not in c_line


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------

def test_status_shows_effective_model():
    from models.db import db

    _setup(db)
    _set_override(db, "mo-c")

    out = execute_command("status", "", SESSION, AGENT, "user-1")

    assert "Model: MO C (mo-c-model) (session override)" in out
    assert "Active Model: MO C (session override)" in out


def test_status_regression_without_session_state():
    from models.db import db

    _setup(db)

    out = execute_command("status", "", SESSION, AGENT, "user-1")

    assert "Model: MO A (mo-a-model)" in out
    assert "(session override)" not in out
    assert "Active Model: MO A (primary)" in out


# ---------------------------------------------------------------------------
# helper-level robustness
# ---------------------------------------------------------------------------

def test_effective_session_model_tolerates_bad_state():
    from models.db import db

    _setup(db)

    # No session state at all.
    assert _effective_session_model(AGENT, SESSION) is None
    assert _resolve_effective_model(AGENT, SESSION) == (
        db.get_agent_model(AGENT), "primary")

    # Broken JSON.
    db.upsert_session_state(SESSION, "{not json", agent_id=AGENT)
    assert _effective_session_model(AGENT, SESSION) is None

    # Non-dict JSON.
    db.upsert_session_state(SESSION, "[1, 2, 3]", agent_id=AGENT)
    assert _effective_session_model(AGENT, SESSION) is None

    # Key present but null.
    db.upsert_session_state(
        SESSION, json.dumps({"model_override_id": None}), agent_id=AGENT)
    assert _effective_session_model(AGENT, SESSION) is None

    # Unknown session id must not raise.
    assert _effective_session_model(AGENT, "no-such-session") is None