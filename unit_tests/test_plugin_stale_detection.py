"""A plugin handler edited after it was imported must be reported as stale.

The running process keeps executing the module it imported at load time. When
the file on disk changes afterwards (a refactor written while the server runs),
nothing used to say so, and the old code kept serving requests for hours.
"""

import json
import logging
import os

import pytest

from backend import plugin_lifecycle as lifecycle


def _write_plugin(root, plugin_id):
    plugin_dir = root / plugin_id
    plugin_dir.mkdir(parents=True)
    (plugin_dir / 'plugin.json').write_text(json.dumps({
        'id': plugin_id, 'name': plugin_id.title(), 'version': '1.0.0', 'events': [],
    }))
    handler = plugin_dir / 'handler.py'
    handler.write_text('VALUE = 1\n')
    return handler


@pytest.fixture
def pm(tmp_path, monkeypatch):
    root = tmp_path / 'plugins'
    root.mkdir()
    monkeypatch.setattr(lifecycle, 'PLUGINS_DIR', str(root))
    monkeypatch.setattr(lifecycle.PluginManager, '_is_plugin_enabled',
                        lambda self, plugin_id: True)
    monkeypatch.setattr(lifecycle.PluginManager, '_start_stale_watch', lambda self: None)
    handler = _write_plugin(root, 'demo')
    manager = lifecycle.PluginManager()
    manager._test_handler = handler
    return manager


def _touch_newer(path):
    st = os.stat(path)
    os.utime(path, (st.st_atime, st.st_mtime + 10))


def test_fresh_load_is_not_stale(pm):
    assert pm.find_stale_plugins() == []


def test_edit_after_load_is_reported(pm):
    _touch_newer(pm._test_handler)

    stale = pm.find_stale_plugins()

    assert [s['plugin_id'] for s in stale] == ['demo']
    assert stale[0]['disk_mtime'] > stale[0]['loaded_mtime']


def test_warning_is_logged_once_per_edit(pm, caplog):
    _touch_newer(pm._test_handler)

    with caplog.at_level(logging.WARNING, logger=lifecycle._logger.name):
        pm.check_stale_plugins()
        pm.check_stale_plugins()

    warnings = [r for r in caplog.records if 'newer than the loaded module' in r.getMessage()]
    assert len(warnings) == 1
    assert "'demo'" in warnings[0].getMessage()


def test_a_second_edit_warns_again(pm, caplog):
    _touch_newer(pm._test_handler)
    pm.check_stale_plugins()
    _touch_newer(pm._test_handler)

    with caplog.at_level(logging.WARNING, logger=lifecycle._logger.name):
        pm.check_stale_plugins()

    assert any('newer than the loaded module' in r.getMessage() for r in caplog.records)


def test_reload_clears_the_stale_state(pm):
    _touch_newer(pm._test_handler)
    assert pm.find_stale_plugins()

    pm.reload_plugin('demo')

    assert pm.find_stale_plugins() == []


def test_unload_forgets_the_plugin(pm):
    pm._unload_plugin('demo')

    assert pm.find_stale_plugins() == []
    assert 'demo' not in pm._loaded_handler_mtimes
