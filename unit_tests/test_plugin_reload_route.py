"""POST /api/plugins/<id>/reload reloads the plugin inside the running server."""
import pytest
from flask import Flask

import app as app_module
import config
from backend.plugin_manager import plugin_manager
from routes import plugins as plugins_routes
from routes.plugins import plugins_bp


@pytest.fixture
def client(monkeypatch):
    calls = []
    monkeypatch.setattr(plugin_manager, 'list_plugins', lambda: [{'id': 'sample'}])
    monkeypatch.setattr(plugin_manager, 'reload_plugin', lambda pid: calls.append(pid))
    monkeypatch.setattr(plugins_routes.audit, 'log_plugin', lambda **kw: None)
    app = Flask(__name__)
    app.register_blueprint(plugins_bp)
    c = app.test_client()
    c.calls = calls
    return c


def test_reload_calls_the_plugin_manager(client):
    res = client.post('/api/plugins/sample/reload')

    assert res.status_code == 200
    assert res.get_json() == {'success': True, 'plugin_id': 'sample'}
    assert client.calls == ['sample']


def test_unknown_plugin_is_404_and_not_reloaded(client):
    res = client.post('/api/plugins/missing/reload')

    assert res.status_code == 404
    assert client.calls == []


def test_invalid_plugin_id_is_rejected(client):
    assert client.post('/api/plugins/bad.id/reload').status_code == 400
    assert client.calls == []


def test_reload_failure_is_reported_as_500(client, monkeypatch):
    def boom(pid):
        raise RuntimeError('handler broke')
    monkeypatch.setattr(plugin_manager, 'reload_plugin', boom)

    res = client.post('/api/plugins/sample/reload')

    assert res.status_code == 500
    assert 'handler broke' in res.get_json()['error']


def test_cli_token_is_accepted_on_the_reload_path_only():
    auth = {'Authorization': f'Bearer {config.cli_api_token()}'}
    with app_module.app.test_request_context('/api/plugins/kanban/reload', headers=auth):
        assert app_module._cli_token_ok()
    with app_module.app.test_request_context('/api/plugins/kanban/toggle', headers=auth):
        assert not app_module._cli_token_ok()
    with app_module.app.test_request_context('/api/plugins/kanban/reload'):
        assert not app_module._cli_token_ok()
