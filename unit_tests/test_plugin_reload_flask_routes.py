"""Reloading a plugin swaps its HTTP routes inside the running Flask app: no restart needed."""
import json

import pytest
from flask import Flask

from backend import plugin_lifecycle as lifecycle

ROUTES = '''
from flask import Blueprint, jsonify


def create_blueprint():
    bp = Blueprint('sample', __name__)

    @bp.before_request
    def count():
        HITS.append(1)

    @bp.route('/plugin/sample/ROUTE')
    def version():
        return jsonify(version='VERSION', hooks=len(HITS))

    return bp


HITS = []
'''


def write(root, version, route='version'):
    plugin = root / 'sample'
    plugin.mkdir(exist_ok=True)
    (plugin / 'plugin.json').write_text(json.dumps({'id': 'sample', 'name': 'Sample', 'version': '1'}))
    (plugin / 'routes.py').write_text(ROUTES.replace('VERSION', version).replace('ROUTE', route))


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, 'PLUGINS_DIR', str(tmp_path))
    manager = lifecycle.PluginManager(load_plugins=False)
    monkeypatch.setattr(manager, '_is_plugin_enabled', lambda pid: True)
    write(tmp_path, 'v1')
    manager.reload_plugin('sample')
    app = Flask(__name__)

    @app.route('/core')
    def core():
        return 'core'

    manager.bind_flask_app(app)
    return manager, app.test_client(), tmp_path


def test_reload_serves_the_new_route_code_after_requests_were_handled(served):
    manager, client, root = served
    assert client.get('/plugin/sample/version').get_json() == {'version': 'v1', 'hooks': 1}

    write(root, 'v2')
    manager.reload_plugin('sample')

    assert client.get('/plugin/sample/version').get_json() == {'version': 'v2', 'hooks': 1}
    assert len(manager._flask_app.before_request_funcs['sample']) == 1  # the old blueprint's hook is gone
    assert client.get('/core').data == b'core'


def test_reload_adds_new_paths_and_drops_removed_ones(served):
    manager, client, root = served
    client.get('/core')

    write(root, 'v2', route='renamed')
    manager.reload_plugin('sample')

    assert client.get('/plugin/sample/renamed').status_code == 200
    assert client.get('/plugin/sample/version').status_code == 404


def test_disabled_plugin_stops_answering(served, monkeypatch):
    manager, client, _ = served
    client.get('/plugin/sample/version')

    monkeypatch.setattr(manager, '_is_plugin_enabled', lambda pid: False)
    manager.reload_plugin('sample')

    assert client.get('/plugin/sample/version').status_code == 404
    assert client.get('/core').status_code == 200


def test_a_request_in_flight_keeps_the_code_it_started_with(served):
    manager, client, root = served
    app = manager._flask_app
    old_view = app.view_functions['sample.version']

    write(root, 'v2')
    manager.reload_plugin('sample')

    with app.test_request_context('/plugin/sample/version'):
        assert old_view().get_json()['version'] == 'v1'


def test_reload_refreshes_helper_modules_and_keeps_what_the_plugin_asked_to_keep(tmp_path, monkeypatch):
    import sys
    import types
    pkg = types.ModuleType('plugins')
    pkg.__path__ = [str(tmp_path)]
    monkeypatch.setitem(sys.modules, 'plugins', pkg)
    monkeypatch.setattr(lifecycle, 'PLUGINS_DIR', str(tmp_path))
    manager = lifecycle.PluginManager(load_plugins=False)
    monkeypatch.setattr(manager, '_is_plugin_enabled', lambda pid: True)
    plugin = tmp_path / 'sample'
    plugin.mkdir()
    (plugin / 'plugin.json').write_text(json.dumps({'id': 'sample', 'name': 'Sample', 'version': '1'}))
    (plugin / 'handler.py').write_text('from plugins.sample import helper\n')
    helper = ("from backend.plugin_state import keep\nCODE = 'VERSION'\n"
              "jobs = keep('sample', 'jobs', dict)\nscratch = {}\n")
    (plugin / 'helper.py').write_text(helper.replace('VERSION', 'v1'))
    manager.reload_plugin('sample')
    first = sys.modules['plugins.sample.helper']
    first.jobs['a'] = 'running'
    first.scratch['a'] = 1

    (plugin / 'helper.py').write_text(helper.replace('VERSION', 'v2'))
    manager.reload_plugin('sample')
    second = sys.modules['plugins.sample.helper']
    first.jobs['a'] = 'done'  # a thread of the old import finishing its job

    assert (first.CODE, second.CODE) == ('v1', 'v2')
    assert second.jobs == {'a': 'done'}
    assert second.scratch == {}
    manager._unload_plugin('sample')
