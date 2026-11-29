"""A plugin can declare a model_chain variable, as a skill does: a main model plus ordered fallbacks."""

import pytest

from app import app
from backend import plugin_lifecycle
from backend.model_chain_vars import normalize_chains, parse_model_list
from backend.plugin_manager import plugin_manager
from models.db import db

PLUGIN_ID = "model-chain-test-plugin"
SCHEMA = [
    {"name": "DRAW_MODEL", "label": "Draw model", "type": "model_chain", "fallbacks": 3,
     "fallbacks_var": "DRAW_FALLBACK_IDS", "legacy_fallback_var": "DRAW_FALLBACK_ID", "default": ""},
    {"name": "DRAW_FALLBACK_IDS", "label": "Draw fallbacks", "type": "model_list", "hidden": True, "default": []},
    {"name": "DRAW_FALLBACK_ID", "label": "Draw fallback (legacy)", "type": "string", "hidden": True, "default": ""},
    {"name": "NOTE", "label": "Note", "type": "string", "default": ""},
]


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    (tmp_path / PLUGIN_ID).mkdir()
    monkeypatch.setattr(plugin_lifecycle, "PLUGINS_DIR", str(tmp_path))
    monkeypatch.setattr(plugin_manager, "get_plugin_variables", lambda plugin_id: SCHEMA)
    monkeypatch.setattr(plugin_manager, "reload_plugin", lambda plugin_id: {"success": True})
    yield PLUGIN_ID
    with db._connect() as conn:
        conn.execute("DELETE FROM app_settings WHERE key LIKE ?", (f"plugin_config:{PLUGIN_ID}:%",))
        conn.commit()
    db.invalidate_settings_cache()


def test_a_chain_is_saved_with_its_fallbacks_and_the_legacy_mirror(plugin):
    result = plugin_manager.set_plugin_config(plugin, {
        "DRAW_MODEL": "m_main",
        # repeats and the main model itself are dropped, the rest keeps its order
        "DRAW_FALLBACK_IDS": ["m_fb1", "m_main", "m_fb2", "m_fb1"],
    })
    assert result["success"] is True
    cfg = plugin_manager.get_plugin_config(plugin)
    assert cfg["DRAW_MODEL"] == "m_main"
    assert cfg["DRAW_FALLBACK_IDS"] == ["m_fb1", "m_fb2"]
    assert cfg["DRAW_FALLBACK_ID"] == "m_fb1"
    assert result["config"] == cfg


def test_the_chain_is_capped_at_its_slots(plugin):
    plugin_manager.set_plugin_config(plugin, {"DRAW_MODEL": "m", "DRAW_FALLBACK_IDS": ["a", "b", "c", "d", "e"]})
    assert plugin_manager.get_plugin_config(plugin)["DRAW_FALLBACK_IDS"] == ["a", "b", "c"]


def test_an_empty_main_model_keeps_no_fallbacks(plugin):
    plugin_manager.set_plugin_config(plugin, {"DRAW_MODEL": "m_main", "DRAW_FALLBACK_IDS": ["m_fb1"]})
    plugin_manager.set_plugin_config(plugin, {"DRAW_MODEL": "", "DRAW_FALLBACK_IDS": ["m_fb1"]})
    cfg = plugin_manager.get_plugin_config(plugin)
    assert cfg["DRAW_MODEL"] == ""
    assert cfg["DRAW_FALLBACK_IDS"] == []
    assert cfg["DRAW_FALLBACK_ID"] == ""


def test_a_single_legacy_fallback_reads_as_a_one_model_chain(plugin):
    db.set_setting(f"plugin_config:{plugin}:DRAW_MODEL", "m_main")
    db.set_setting(f"plugin_config:{plugin}:DRAW_FALLBACK_ID", "m_old")
    assert plugin_manager.get_plugin_config(plugin)["DRAW_FALLBACK_IDS"] == ["m_old"]
    # once the list has been saved, even empty, it is the list that counts
    plugin_manager.set_plugin_config(plugin, {"DRAW_MODEL": "m_main", "DRAW_FALLBACK_IDS": []})
    assert plugin_manager.get_plugin_config(plugin)["DRAW_FALLBACK_IDS"] == []


def test_a_model_list_that_is_not_a_list_is_rejected_and_nothing_is_stored(plugin):
    result = plugin_manager.set_plugin_config(plugin, {"NOTE": "kept", "DRAW_FALLBACK_IDS": '{"a": 1}'})
    assert "Draw fallbacks" in result["error"]
    assert plugin_manager.get_plugin_config(plugin)["NOTE"] == ""


def test_the_other_variables_are_untouched_by_a_chain_save(plugin):
    plugin_manager.set_plugin_config(plugin, {"NOTE": "hello"})
    plugin_manager.set_plugin_config(plugin, {"DRAW_MODEL": "m", "DRAW_FALLBACK_IDS": ["x"]})
    assert plugin_manager.get_plugin_config(plugin)["NOTE"] == "hello"


def test_the_shared_helpers_agree_with_what_skills_store():
    assert parse_model_list('["a", "b", "a", ""]') == ["a", "b"]
    assert parse_model_list("") == []
    clean = {"DRAW_MODEL": "a", "DRAW_FALLBACK_IDS": ["b", "a", "c", "d", "e"]}
    normalize_chains(SCHEMA, clean)
    assert clean == {"DRAW_MODEL": "a", "DRAW_FALLBACK_IDS": ["b", "c", "d"], "DRAW_FALLBACK_ID": "b"}


def test_the_plugin_page_loads_the_chain_component_and_mounts_it_for_model_chain_variables():
    client = app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    html = client.get("/plugins/videra_app").get_data(as_text=True) if client.get("/plugins/videra_app").status_code == 200 \
        else client.get("/plugins/agentapi").get_data(as_text=True)
    assert "js/model-chain.js" in html and "css/model-chain.css" in html
    assert "data-model-chain" in html and "mountModelChains" in html
