"""Per-agent model chain: persistence, API and runtime plumbing.

Agent settings → Model & Environment uses the shared ModelChain component, so
an agent stores one main model plus an ordered fallback chain (JSON in
``agents.fallback_model_ids``, first entry mirrored to ``fallback_model_id``).
"""


import json

import pytest



def _setup_models(db, count=7):
    db.create_provider({"id": "chain-prov", "name": "Chain", "type": "remote",
                        "endpoint": "https://chain.example.invalid/v1",
                        "adapter_key": "openai.chat_completions.v1"})
    ids = []
    for index in range(count):
        model_id = f"chain-{index}"
        db.create_model({"id": model_id, "name": model_id, "type": "llm",
                         "provider": "chain-prov", "model_name": model_id,
                         "enabled": True})
        ids.append(model_id)
    db.create_model({"id": "chain-decision", "name": "Decision", "type": "decision",
                     "provider": "chain-prov", "model_name": "chain-decision",
                     "enabled": True})
    return ids


def _setup_agent(db, agent_id="chain_agent", primary=None):
    db.create_agent({"id": agent_id, "name": "Chain Agent", "model_id": primary})
    return agent_id


def _row(db, agent_id):
    with db._connect() as conn:
        conn.row_factory = None
        cur = conn.execute(
            "SELECT fallback_model_id, fallback_model_ids FROM agents WHERE id = ?",
            (agent_id,))
        return cur.fetchone()


def _client():
    from app import app

    client = app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    return client


# ---------------------------------------------------------------- persistence

def test_set_chain_stores_json_and_mirrors_first_entry():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db, primary=ids[0])

    assert db.set_agent_fallback_models(agent_id, [ids[1], ids[2]]) is True

    mirrored, stored_json = _row(db, agent_id)
    assert json.loads(stored_json) == [ids[1], ids[2]]
    assert mirrored == ids[1]
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[1], ids[2]]
    assert [m["id"] for m in db.get_agent_fallback_models(agent_id)] == [ids[1], ids[2]]
    assert db.get_agent_fallback_model(agent_id)["id"] == ids[1]


def test_chain_cleans_duplicates_blanks_and_caps_at_five():
    from models.db import db

    ids = _setup_models(db, count=8)
    agent_id = _setup_agent(db)

    assert db.set_agent_fallback_models(
        agent_id, [ids[1], "", ids[1], ids[2], None, *ids[3:]]) is True

    stored = db.get_agent_fallback_model_ids(agent_id)
    assert stored == ids[1:6]          # duplicates/blank dropped, capped at 5


def test_chain_never_contains_primary_model():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db, primary=ids[0])

    assert db.set_agent_fallback_models(agent_id, [ids[0], ids[1]]) is True

    assert db.get_agent_fallback_model_ids(agent_id) == [ids[1]]


def test_invalid_or_decision_model_rejects_whole_chain():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db)
    db.set_agent_fallback_models(agent_id, [ids[1]])

    assert db.set_agent_fallback_models(agent_id, [ids[2], "missing-model"]) is False
    assert db.set_agent_fallback_models(agent_id, ["chain-decision"]) is False
    # The rejected writes left the stored chain untouched.
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[1]]


def test_single_fallback_setter_replaces_chain():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db)
    db.set_agent_fallback_models(agent_id, [ids[1], ids[2]])

    assert db.set_agent_fallback_model(agent_id, ids[2]) is True
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[2]]
    assert _row(db, agent_id)[0] == ids[2]

    assert db.set_agent_fallback_model(agent_id, None) is True
    assert db.get_agent_fallback_model_ids(agent_id) == []
    assert _row(db, agent_id) == (None, None)


def test_legacy_row_reads_as_one_model_chain():
    from models.db import db

    ids = _setup_models(db, count=2)
    agent_id = _setup_agent(db)
    with db._connect() as conn:
        conn.execute(
            "UPDATE agents SET fallback_model_id = ?, fallback_model_ids = NULL "
            "WHERE id = ?", (ids[1], agent_id))
        conn.commit()

    assert db.get_agent_fallback_model_ids(agent_id) == [ids[1]]
    assert db.get_agent_fallback_model(agent_id)["id"] == ids[1]


def test_model_references_include_deeper_chain_entries():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db)
    db.set_agent_fallback_models(agent_id, [ids[1], ids[2]])

    references = db.get_model_references(ids[2])["agents"]
    assert f"fallback_model_ids:{agent_id}" in references


# ------------------------------------------------------------------------ API

def test_get_endpoint_returns_chain_and_global_default():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db, primary=ids[0])
    db.set_agent_fallback_models(agent_id, [ids[1], ids[2]])
    with db._connect() as conn:
        conn.execute("UPDATE llm_models SET is_default = 1 WHERE id = ?", (ids[0],))
        conn.commit()
    db.set_setting("default_model_fallback_ids", json.dumps([ids[1]]))

    payload = _client().get(f"/api/agents/{agent_id}/model").get_json()

    assert payload["model_id"] == ids[0]
    assert payload["fallback_model_ids"] == [ids[1], ids[2]]
    assert [m["id"] for m in payload["fallback_models"]] == [ids[1], ids[2]]
    # Legacy mirror fields keep working.
    assert payload["fallback_model_id"] == ids[1]
    assert payload["fallback_model"]["id"] == ids[1]
    assert payload["fallback_max"] == 5
    assert payload["global_default"] == {
        "model_id": ids[0], "fallback_model_ids": [ids[1]]}


def test_post_endpoint_saves_chain_and_returns_canonical_ids():
    from models.db import db

    ids = _setup_models(db, count=4)
    agent_id = _setup_agent(db)
    client = _client()

    response = client.post(f"/api/agents/{agent_id}/model", json={
        "model_id": ids[0],
        "fallback_model_ids": [ids[1], ids[2], ids[1]],
    })
    body = response.get_json()
    assert response.status_code == 200 and body["success"] is True
    assert body["model_id"] == ids[0]
    assert body["fallback_model_ids"] == [ids[1], ids[2]]
    assert db.get_agent(agent_id)["fallback_model_id"] == ids[1]


def test_post_endpoint_accepts_legacy_single_fallback():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db, primary=ids[0])

    response = _client().post(f"/api/agents/{agent_id}/model",
                              json={"fallback_model_id": ids[2]})
    assert response.status_code == 200
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[2]]


def test_post_endpoint_rejects_unknown_model_and_keeps_chain():
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db)
    db.set_agent_fallback_models(agent_id, [ids[1]])
    client = _client()

    response = client.post(f"/api/agents/{agent_id}/model", json={
        "fallback_model_ids": [ids[2], "missing-model"]})
    assert response.status_code == 400
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[1]]

    response = client.post(f"/api/agents/{agent_id}/model", json={
        "fallback_model_ids": [ids[2]]})
    assert response.status_code == 200
    assert db.get_agent_fallback_model_ids(agent_id) == [ids[2]]


def test_post_endpoint_clears_chain_with_empty_list():
    from models.db import db

    ids = _setup_models(db, count=2)
    agent_id = _setup_agent(db, primary=ids[0])
    db.set_agent_fallback_models(agent_id, [ids[1]])

    response = _client().post(f"/api/agents/{agent_id}/model",
                              json={"fallback_model_ids": []})
    assert response.status_code == 200
    assert db.get_agent_fallback_model_ids(agent_id) == []
    assert db.get_agent(agent_id)["fallback_model_id"] is None


# ------------------------------------------------------------------- explorer

def test_explorer_parses_json_chain_from_agent_row():
    from backend.agent_runtime import explorer as explorer_mod

    row = {"fallback_model_ids": json.dumps(["a", "b"]), "fallback_model_id": "a"}
    assert explorer_mod._chain_ids(row) == ["a", "b"]
    assert explorer_mod._chain_ids({"fallback_model_id": "c"}) == ["c"]
    assert explorer_mod._chain_ids({}) == []


def test_explorer_inherits_the_parent_whole_chain():
    from backend.agent_runtime import explorer as explorer_mod

    parent = {"id": "parent", "model_id": "main",
              "fallback_model_ids": json.dumps(["fb1", "fb2"]),
              "fallback_model_id": "fb1"}
    fields = explorer_mod._model_fields(parent, {"inherit_parent_model": True})

    assert fields["model_id"] == "main"
    assert fields["fallback_model_ids"] == ["fb1", "fb2"]
    assert fields["fallback_model_id"] == "fb1"


# ------------------------------------------------------------------- template

def test_agent_settings_use_the_model_chain_component():
    from pathlib import Path

    template = Path(__file__).resolve().parents[1] / "templates" / "agent_detail.html"
    text = template.read_text(encoding="utf-8")

    assert 'id="agent-model-chain"' in text
    assert "new ModelChain(" in text
    assert "js/model-chain.js" in text and "css/model-chain.css" in text
    assert "fallback_model_ids" in text
    # The old pair of selects is gone.
    assert "agent-model-select" not in text
    assert "agent-fallback-model-select" not in text


# ---------------------------------------------------------------- portability

def _portable_payload(chain):
    return {
        "schema": "evonic.agent",
        "version": 1,
        "metadata": {"omitted_secret_variable_keys": []},
        "agent": {
            "name": "Chain Portable",
            "description": "",
            "system_prompt": "Prompt",
            "configuration": {"fallback_model_ids": chain},
            "tools": [],
            "skills": [],
            "variables": [],
            "knowledge_base": [],
        },
    }


def test_portability_export_and_import_keep_the_chain(tmp_path):
    from backend.agent_portability import export_agent, import_agent
    from models.db import db

    ids = _setup_models(db, count=3)
    agent_id = _setup_agent(db, primary=ids[0])
    db.set_agent_fallback_models(agent_id, [ids[1], ids[2]])

    exported = export_agent(db, agent_id, str(tmp_path))
    assert json.loads(exported["agent"]["configuration"]["fallback_model_ids"]) == [
        ids[1], ids[2]]

    imported_id = import_agent(db, exported, str(tmp_path))
    assert db.get_agent_fallback_model_ids(imported_id) == [ids[1], ids[2]]
    assert db.get_agent(imported_id)["fallback_model_id"] == ids[1]


def test_portability_rejects_malformed_chain():
    from backend.agent_portability import AgentPortabilityError, validate_payload

    payload = validate_payload(_portable_payload(json.dumps(["a", "b"])))
    assert json.loads(payload["agent"]["configuration"]["fallback_model_ids"]) == ["a", "b"]

    for bad in ("not-json", json.dumps({"a": 1}), json.dumps([""])):
        with pytest.raises(AgentPortabilityError):
            validate_payload(_portable_payload(bad))
