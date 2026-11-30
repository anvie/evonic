"""A plugin directory without a readable manifest is a leftover, not an installation.

An interrupted install — or a working tree emptied by a branch switch — can leave
`plugins/<id>/` behind with no `plugin.json`. The directory is invisible in the
plugins list (the list needs a manifest) yet it used to make the next install fail
with "already installed", which is impossible for the user to resolve from the UI.
"""

import json
import zipfile

import pytest

from backend import plugin_lifecycle as lifecycle


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = tmp_path / 'plugins'
    root.mkdir()
    monkeypatch.setattr(lifecycle, 'PLUGINS_DIR', str(root))
    monkeypatch.setattr(lifecycle.PluginManager, '_is_plugin_enabled', lambda self, pid: False)
    pm = lifecycle.PluginManager(load_plugins=False)
    pm.root = root
    return pm


def _manifest(plugin_id='demo', **extra):
    return {'id': plugin_id, 'name': plugin_id, 'version': '1.0.0', 'events': [], **extra}


def _write(root, manifest):
    d = root / manifest['id']
    d.mkdir(parents=True, exist_ok=True)
    (d / 'plugin.json').write_text(json.dumps(manifest))
    return d


def _leftover(root, plugin_id='demo', manifest_text=None):
    """The shell an interrupted install leaves: directories, no usable manifest."""
    d = root / plugin_id
    (d / 'backend' / 'tools').mkdir(parents=True, exist_ok=True)
    if manifest_text is not None:
        (d / 'plugin.json').write_text(manifest_text)
    return d


def test_a_leftover_directory_does_not_block_installing_from_a_folder(manager, tmp_path):
    _leftover(manager.root)
    src = _write(tmp_path / 'src', _manifest())
    result = manager.install_plugin_from_dir(str(src))
    assert result.get('id') == 'demo', result
    assert (manager.root / 'demo' / 'plugin.json').is_file()


def test_a_leftover_directory_does_not_block_installing_a_zip(manager, tmp_path):
    _leftover(manager.root)
    zpath = tmp_path / 'demo.zip'
    with zipfile.ZipFile(zpath, 'w') as zf:
        zf.writestr('demo/plugin.json', json.dumps(_manifest()))
        zf.writestr('demo/handler.py', '# handler\n')
    result = manager.install_plugin(str(zpath))
    assert result.get('id') == 'demo', result
    assert (manager.root / 'demo' / 'handler.py').is_file()


def test_an_unreadable_manifest_counts_as_a_leftover(manager, tmp_path):
    _leftover(manager.root, manifest_text='{ not json')
    src = _write(tmp_path / 'src', _manifest())
    assert manager.install_plugin_from_dir(str(src)).get('id') == 'demo'


def test_a_real_installation_is_still_refused_without_force(manager, tmp_path):
    _write(manager.root, _manifest())
    src = _write(tmp_path / 'src', _manifest(version='2.0.0'))
    result = manager.install_plugin_from_dir(str(src))
    assert 'already installed' in result['error']
    installed = json.loads((manager.root / 'demo' / 'plugin.json').read_text())
    assert installed['version'] == '1.0.0'                        # nothing was overwritten


def test_force_still_overwrites_a_real_installation(manager, tmp_path):
    _write(manager.root, _manifest())
    src = _write(tmp_path / 'src', _manifest(version='2.0.0'))
    assert manager.install_plugin_from_dir(str(src), force=True).get('version') == '2.0.0'
