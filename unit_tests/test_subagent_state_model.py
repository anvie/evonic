"""A sub-agent has no ``agents`` row: its Agent State model badge must still show
the model the runtime will actually use (the parent's, inherited at spawn time),
not the global default model.
"""

import json


def _client():
    from app import app

    client = app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    return client


def _setup(db):
    db.create_provider({"id": "sm-prov", "name": "SM", "type": "remote",
                        "endpoint": "https://x.example.invalid/v1",
                        "adapter_key": "openai.chat_completions.v1"})
    db.create_model({"id": "claude-code/claude-sonnet-5-5",
                     "name": "Claude Sonnet 5.5", "type": "remote",
                     "provider": "sm-prov", "model_name": "claude-sonnet-5-5",
                     "enabled": True, "context_window": 200000})
    db.create_model({"id": "custom/deepseek-v4-flash",
                     "name": "Deepseek V4 Flash", "type": "remote",
                     "provider": "sm-prov", "model_name": "deepseek-v4-flash",
                     "enabled": True, "is_default": True,
                     "context_window": 1000000})
    db.create_agent({"id": "agent-c", "name": "Agent C",
                     "model_id": "claude-code/claude-sonnet-5-5",
                     "fallback_model_id": "custom/deepseek-v4-flash"})


def test_subagent_state_reports_inherited_model():
    from backend.subagent_manager import subagent_manager
    from models.db import db

    _setup(db)
    # spawn() copies the parent row into the in-memory config, exactly like the
    # real sub-agent lifecycle.
    sub_id = subagent_manager.spawn(db.get_agent("agent-c"))
    try:
        c = _client()

        state = c.get(f"/api/agents/{sub_id}/chat/state?session_id=s1").get_json()
        model = state["active_model"]
        assert model is not None, "sub-agent state must carry the model badge"
        assert model["id"] == "claude-code/claude-sonnet-5-5"
        assert model["name"] == "Claude Sonnet 5.5"
        assert model["is_fallback"] is False
        assert not model.get("is_session_override")

        # The context meter must use that model's window, not the default's.
        db.upsert_session_state(
            "s1", json.dumps({"context_usage": {"prompt_tokens": 97600}}),
            agent_id=sub_id)
        state = c.get(f"/api/agents/{sub_id}/chat/state?session_id=s1").get_json()
        assert state["context_usage"]["max"] == 200000
        assert state["context_usage"]["percent"] == 49

        listing = c.get(f"/api/agents/{sub_id}/chat/models?session_id=s1").get_json()
        assert listing["primary_id"] == "claude-code/claude-sonnet-5-5"
        assert listing["fallback_id"] == "custom/deepseek-v4-flash"

        # A row-less sub-agent session must still be switchable: the override is
        # stored per session under the sub-agent id, where llm_loop reads it.
        r = c.post(f"/api/agents/{sub_id}/chat/model",
                   json={"session_id": "s1", "model_id": "custom/deepseek-v4-flash"})
        assert r.get_json()["success"] is True

        state = c.get(f"/api/agents/{sub_id}/chat/state?session_id=s1").get_json()
        assert state["active_model"]["id"] == "custom/deepseek-v4-flash"
        assert state["active_model"]["is_session_override"] is True
    finally:
        subagent_manager.deregister_ephemeral(sub_id)
