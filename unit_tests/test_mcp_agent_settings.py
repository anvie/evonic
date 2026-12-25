"""Integration coverage using the temporary Evonic database and real settings endpoints."""
import json

import pytest

from backend.plugin_manager import plugin_manager
from models.db import db
from plugins.mcp_client.backend.tools import _mcp_lib, mcp_call, mcp_list_servers, mcp_list_tools

AGENT = "test_super_agent"
BASE = f"/api/agents/{AGENT}/plugin-settings"
URL = BASE + "/mcp_client"
GLOBAL = "/api/plugins/mcp_client/config"
GLOBAL_SERVERS = {"shared": {"command": "old", "env": {"TOKEN": "global-secret"}},
                  "legacy": {"command": "legacy"}}
CUSTOM = {"CONFIG_MODE": "custom", "CALL_TIMEOUT_SECONDS": "10", "STARTUP_TIMEOUT_SECONDS": "",
          "MCP_SERVERS": json.dumps({"shared": {"url": "https://remote.example/mcp?token=private",
                                                 "headers": {"Authorization": "local-secret"}}})}


@pytest.fixture
def client(monkeypatch):
    from app import app
    db.set_setting("plugin_enabled:mcp_client", "1")
    db.set_setting("plugin_config:mcp_client:MCP_SERVERS", json.dumps(GLOBAL_SERVERS))
    db.set_setting("plugin_config:mcp_client:STARTUP_TIMEOUT_SECONDS", "45")
    monkeypatch.setattr(plugin_manager, "reload_plugin", lambda plugin_id: None)
    manager = _mcp_lib.MCPManager()
    monkeypatch.setattr(_mcp_lib, "mcp_manager", manager)
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["authenticated"] = True
        yield client
    manager.shutdown_all()


def view(agent=AGENT):
    return _mcp_lib.mcp_manager.for_agent({"id": agent})


def test_modes_isolation_and_invalidation(client):
    assert view().server_names() == ["legacy", "shared"]
    other = view("other").get("shared")
    first = view().get("shared")
    assert first is not other
    assert client.put(URL + "?validate=1", json=CUSTOM).json == {"success": True}
    assert view().get("shared") is first
    assert client.put(URL, json=CUSTOM).status_code == 200
    assert view().server_names() == ["shared"]
    assert view().get_timeouts() == (10, 45)
    assert first.retired
    assert view("other").get("shared") is other
    assert client.put(URL, json={"CONFIG_MODE": "merge"}).status_code == 200
    assert view().server_names() == ["legacy", "shared"]
    assert view().get("shared").config["headers"]["Authorization"] == "local-secret"
    assert "env" not in view().get("shared").config
    assert client.put(URL, json={"CONFIG_MODE": "global"}).status_code == 200
    assert view().get_timeouts() == (120, 45)
    assert view().get("shared").config == other.config
    assert client.put(URL, json={"CONFIG_MODE": "custom"}).status_code == 200
    assert view().server_names() == ["shared"]
    assert client.put(URL, json={"MCP_SERVERS": "{}"}).status_code == 200
    assert view().server_names() == []


def test_masked_round_trip_both_scopes(client):
    response = client.put(URL, json=CUSTOM)
    assert "local-secret" not in response.text and "private" not in response.text
    data = client.get(BASE)
    assert "local-secret" not in data.text and "private" not in data.text
    plugin = next(p for p in data.json["plugin_settings"] if p["plugin_id"] == "mcp_client")
    payload = {s["name"]: s["value"] for s in plugin["settings"]}
    assert "********" in payload["MCP_SERVERS"]
    payload["CALL_TIMEOUT_SECONDS"] = "23"
    assert client.put(URL, json=payload).status_code == 200
    assert view().get_timeouts() == (23, 45)
    assert view().get("shared").config["headers"]["Authorization"] == "local-secret"
    assert "private" in view().get("shared").config["url"]
    assert "global-secret" not in client.get("/api/plugins/mcp_client").text
    state = client.get(GLOBAL)
    assert "global-secret" not in state.text
    result = client.put(GLOBAL, json=state.json["config"])
    assert result.status_code == 200 and "global-secret" not in result.text
    assert view("other").get("shared").config["env"]["TOKEN"] == "global-secret"


@pytest.mark.parametrize("bad", [{"MCP_SERVERS": "{"}, {"MCP_SERVERS": "[]"},
                                {"MCP_SERVERS": '{"bad":{"url":"ftp://x"}}'},
                                {"MCP_SERVERS": '{"bad":{"url":"********"}}'},
                                {"CONFIG_MODE": "bad"}, {"CALL_TIMEOUT_SECONDS": -1},
                                {"STARTUP_TIMEOUT_SECONDS": "NaN"}])
def test_reject_entire_invalid_form(client, bad):
    assert client.put(URL, json={**CUSTOM, **bad}).status_code == 400
    assert view().server_names() == ["legacy", "shared"]
    assert view().get_timeouts() == (120, 45)


def test_tools_enforce_scope_and_plugin_gate(client):
    assert client.put(URL, json=CUSTOM).status_code == 200
    agent = {"id": AGENT}
    args = {"agent_id": "other", "server": "legacy", "tool": "test"}
    assert mcp_list_servers.execute(agent, args)["servers"] == [{"name": "shared", "transport": "http"}]
    for tool in (mcp_list_tools, mcp_call):
        assert "Unknown MCP server" in tool.execute(agent, args)["error"]
    db.set_setting(f"plugin_agent_setting:mcp_client:{AGENT}:MCP_SERVERS", "{")
    for tool in (mcp_list_servers, mcp_list_tools, mcp_call):
        assert "JSON" in tool.execute(agent, args)["error"]
    db.set_setting("plugin_enabled:mcp_client", "0")
    assert client.put(URL, json=CUSTOM).status_code == 403
    for tool in (mcp_list_servers, mcp_list_tools, mcp_call):
        assert "disabled" in tool.execute(agent, args)["error"]


def test_settings_require_login(client):
    with client.session_transaction() as session:
        session.clear()
    assert client.get(BASE).status_code == 401
    assert client.put(URL, json=CUSTOM).status_code == 401


def test_deleted_agent_does_not_leave_mcp_credentials(client):
    db.create_agent({"id": "temporary", "name": "Temporary", "system_prompt": ""})
    assert client.put(URL.replace(AGENT, "temporary"), json=CUSTOM).status_code == 200
    assert view("temporary").server_names() == ["shared"]
    assert db.delete_agent("temporary")
    assert not db.get_settings_by_prefix("plugin_agent_setting:mcp_client:temporary:")
    assert view("temporary").server_names() == ["legacy", "shared"]


def test_merge_can_disable_and_idle_cleanup_retires_only_stale_connections(client):
    payload = {"CONFIG_MODE": "merge", "MCP_SERVERS": '{"shared":{"command":"old","enabled":false}}'}
    assert client.put(URL, json=payload).status_code == 200
    assert view().server_names() == ["legacy"]
    manager = _mcp_lib.mcp_manager
    old = view().get("legacy")
    current = view("other").get("legacy")
    old.last_used -= manager.IDLE_SECONDS + 1
    manager._timer.cancel()
    manager._cleanup()
    assert old.retired and not current.retired
    assert view().get("legacy") is not old
    assert view("other").get("legacy") is current


def test_agent_settings_page_includes_plugin_editor(client):
    response = client.get("/agents/" + AGENT)
    assert response.status_code == 200
    assert 'id="mcp-agent-settings"' in response.text
    assert "renderMcpAgentSettings(plugins.find" in response.text
