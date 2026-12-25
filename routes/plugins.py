from pathlib import Path

"""Plugin management routes — list, upload, toggle, configure, delete plugins."""

import io
import json
import os
import re
import tempfile
import zipfile
from flask import Blueprint, render_template, jsonify, request, redirect, send_file
from backend.plugin_manager import plugin_manager
from backend.plugin_lifecycle import PLUGINS_DIR
from backend.audit_logger import audit
from backend.zip_validator import validate_upload_zip, MAX_UPLOAD_BYTES

plugins_bp = Blueprint('plugins', __name__)


def _public_config(plugin_id, config):
    if plugin_id == 'mcp_client' and 'MCP_SERVERS' in config:
        from plugins.mcp_client.backend.config import public_servers
        return {**config, 'MCP_SERVERS': public_servers(config['MCP_SERVERS'])}
    return config


@plugins_bp.route('/plugins')
def plugins_page():
    """Plugins management page."""
    return render_template('plugins.html')


@plugins_bp.route('/api/plugins')
def api_list_plugins():
    """List all installed plugins."""
    plugins = plugin_manager.list_plugins()
    for p in plugins:
        p.pop('_dir', None)
    return jsonify({'plugins': plugins})


@plugins_bp.route('/plugins/<plugin_id>')
def plugin_detail_page(plugin_id):
    """Plugin detail page with settings and events."""
    plugin = plugin_manager.get_plugin(plugin_id)
    if not plugin:
        return redirect('/plugins')
    plugin_template_dir = Path(PLUGINS_DIR) / plugin_id / 'templates'
    widget_files = sorted([f.name for f in plugin_template_dir.glob('*_widget.html')]) if plugin_template_dir.exists() else []
    # Plugin-provided extra tabs: any `<slug>_tab.html` becomes a tab whose id
    # is the slug and whose label is the slug in Title Case
    # (e.g. `manage_tab.html` -> id "manage", label "Manage"). The partial is
    # included into the detail page's tab area; it may lazily initialise itself
    # by defining `window.tabInit_<slug>()`.
    tab_files = []
    if plugin_template_dir.exists():
        for path in sorted(plugin_template_dir.glob('*_tab.html')):
            slug = path.name[: -len('_tab.html')]
            if not re.fullmatch(r'[a-z0-9_-]+', slug):
                continue
            tab_files.append({
                'id': slug,
                'label': slug.replace('_', ' ').replace('-', ' ').title(),
                'file': path.name,
            })

    # Compute model_agent_map for agentapi plugin token widget
    # Embed server-side so the widget JS doesn't need an async fetch
    model_agent_map = {}
    if plugin_id == 'agentapi':
        cfg = plugin_manager.get_plugin_config('agentapi')
        raw = cfg.get('MODEL_AGENT_MAP', '{}')
        try:
            model_agent_map = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            model_agent_map = {}

    return render_template('plugin_detail.html',
                           plugin_id=plugin_id,
                           widgets=widget_files,
                           tabs=tab_files,
                           model_agent_map=model_agent_map)


@plugins_bp.route('/api/plugins/<plugin_id>')
def api_get_plugin(plugin_id):
    """Get a single plugin's details, events, and config."""
    plugin = plugin_manager.get_plugin(plugin_id)
    if not plugin:
        return jsonify({'error': 'Plugin not found'}), 404
    plugin.pop('_dir', None)
    plugin['config'] = _public_config(plugin_id, plugin['config'])
    return jsonify(plugin)


@plugins_bp.route('/api/plugins/<plugin_id>/tools/<tool_name>/test', methods=['POST'])
def api_test_plugin_tool(plugin_id, tool_name):
    """Run one of a plugin's tools for real with the given arguments, as an agent would call it.

    ``agent_id`` is the agent the tool sees as its caller (default ``test``); a tool may refuse agents it does not serve.
    """
    plugin = plugin_manager.get_plugin(plugin_id)
    if not plugin:
        return jsonify({'error': 'Plugin not found'}), 404
    declared = {t['name']: t for t in plugin.get('tools', [])}
    if tool_name not in declared:
        return jsonify({'error': f"Plugin '{plugin_id}' has no tool '{tool_name}'"}), 404
    if not plugin.get('enabled'):
        return jsonify({'error': 'Enable the plugin first: its tools only run while it is enabled.'}), 400

    data = request.get_json(silent=True) or {}
    args = data.get('args') or {}
    if not isinstance(args, dict):
        return jsonify({'error': 'args must be a JSON object'}), 400
    agent_id = str(data.get('agent_id') or 'test').strip()

    from backend.tools.registry import ToolRegistry
    context = {
        'id': agent_id, 'agent_id': agent_id, 'agent_name': agent_id,
        'user_id': 'test_user', 'channel_id': None, 'session_id': 'test_session',
        # The executor only runs tools that are assigned to the caller.
        'assigned_tool_ids': [declared[tool_name]['id']],
    }
    try:
        return jsonify({'result': ToolRegistry().get_real_executor(context)(tool_name, args)})
    except Exception as e:
        return jsonify({'error': str(e)})


@plugins_bp.route('/api/plugins/upload', methods=['POST'])
def api_upload_plugin():
    """Upload and install a plugin from a zip file."""
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    if not file.filename or not file.filename.endswith('.zip'):
        return jsonify({'error': 'File must be a .zip'}), 400

    # --- Size check via Content-Length before reading ---
    content_length = request.content_length
    if content_length and content_length > MAX_UPLOAD_BYTES:
        size_mb = content_length / 1024 / 1024
        max_mb = MAX_UPLOAD_BYTES // 1024 // 1024
        return jsonify({'error': f'Upload too large ({size_mb:.1f} MB). Maximum is {max_mb} MB.'}), 413

    with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp:
        file.save(tmp.name)
        tmp_path = tmp.name

    try:
        # --- Validate zip content before extraction ---
        ok, err = validate_upload_zip(tmp_path, expected_filename=file.filename)
        if not ok:
            return jsonify({'error': err}), 400

        force = request.form.get('force', '').lower() in ('true', '1', 'yes')
        result = plugin_manager.install_plugin(tmp_path, force=force)
        if 'error' in result:
            status = 409 if 'already installed' in result['error'] else 400
            return jsonify(result), status
        result.pop('_dir', None)
        installed_id = result.get('id', '')
        if installed_id:
            audit.log_plugin(user_id='admin', plugin_id=installed_id, action='install', ip=request.remote_addr or '')
        return jsonify({'success': True, 'plugin': result})
    finally:
        os.unlink(tmp_path)


@plugins_bp.route('/api/plugins/<plugin_id>/update/preview', methods=['POST'])
def api_update_preview(plugin_id):
    """Stage a newer zip for an installed plugin and return the diff against the installed files."""
    from backend.plugin_update import stage_update
    if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
        return jsonify({'error': 'Invalid plugin id'}), 400
    file = request.files.get('file')
    if not file or not file.filename or not file.filename.endswith('.zip'):
        return jsonify({'error': 'File must be a .zip'}), 400
    if request.content_length and request.content_length > MAX_UPLOAD_BYTES:
        return jsonify({'error': f'Upload too large. Maximum is {MAX_UPLOAD_BYTES // 1024 // 1024} MB.'}), 413
    with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp:
        file.save(tmp.name)
        tmp_path = tmp.name
    try:
        result = stage_update(plugin_id, tmp_path, file.filename)
    finally:
        os.unlink(tmp_path)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@plugins_bp.route('/api/plugins/<plugin_id>/update/apply', methods=['POST'])
def api_update_apply(plugin_id):
    """Install a previously staged update."""
    from backend.plugin_update import apply_update
    token = (request.get_json(silent=True) or {}).get('token', '')
    result = apply_update(plugin_id, token)
    if 'error' in result:
        return jsonify(result), 400
    result.pop('_dir', None)
    audit.log_plugin(user_id='admin', plugin_id=plugin_id, action='update', ip=request.remote_addr or '')
    return jsonify({'success': True, 'plugin': result})


@plugins_bp.route('/api/plugins/<plugin_id>/update/discard', methods=['POST'])
def api_update_discard(plugin_id):
    """Drop a staged update the user backed out of."""
    from backend.plugin_update import discard_update
    discard_update((request.get_json(silent=True) or {}).get('token', ''))
    return jsonify({'success': True})


@plugins_bp.route('/api/plugins/<plugin_id>/reload', methods=['POST'])
def api_reload_plugin(plugin_id):
    """Reload a plugin inside the running server process."""
    if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
        return jsonify({'error': 'Invalid plugin id'}), 400
    if plugin_id not in {p.get('id') for p in plugin_manager.list_plugins()}:
        return jsonify({'error': f"Plugin '{plugin_id}' not found"}), 404
    try:
        plugin_manager.reload_plugin(plugin_id)
    except Exception as e:
        return jsonify({'error': f'Reload failed: {e}'}), 500
    audit.log_plugin(user_id='admin', plugin_id=plugin_id, action='reload', ip=request.remote_addr or '')
    return jsonify({'success': True, 'plugin_id': plugin_id})


@plugins_bp.route('/api/plugins/<plugin_id>/toggle', methods=['PUT'])
def api_toggle_plugin(plugin_id):
    """Toggle a plugin's enabled/disabled state."""
    data = request.get_json()
    enabled = data.get('enabled', True)
    result = plugin_manager.set_plugin_enabled(plugin_id, enabled)
    if 'error' in result:
        return jsonify(result), 400
    result.pop('_dir', None)
    return jsonify({'success': True, 'plugin': result})


@plugins_bp.route('/api/plugins/<plugin_id>/config', methods=['GET'])
def api_get_plugin_config(plugin_id):
    """Get plugin variables schema and current config values."""
    variables = plugin_manager.get_plugin_variables(plugin_id)
    config = plugin_manager.get_plugin_config(plugin_id)
    return jsonify({'variables': variables, 'config': _public_config(plugin_id, config)})


@plugins_bp.route('/api/plugins/<plugin_id>/config', methods=['PUT'])
def api_set_plugin_config(plugin_id):
    """Save plugin config values."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data provided'}), 400
    if plugin_id == 'mcp_client' and not isinstance(data, dict):
        return jsonify({'error': 'Expected a JSON object'}), 400
    if plugin_id == 'mcp_client' and 'MCP_SERVERS' in data:
        from plugins.mcp_client.backend.config import MCPError, restore_servers
        previous = plugin_manager.get_plugin_config(plugin_id)
        try:
            data['MCP_SERVERS'] = restore_servers(data['MCP_SERVERS'], previous.get('MCP_SERVERS'))
        except MCPError as exc:
            return jsonify({'error': str(exc)}), 400
    result = plugin_manager.set_plugin_config(plugin_id, data)
    if 'config' in result:
        result['config'] = _public_config(plugin_id, result['config'])
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@plugins_bp.route('/api/plugins/<plugin_id>/logs')
def api_get_plugin_logs(plugin_id):
    """Get plugin log entries."""
    limit = min(request.args.get('limit', 200, type=int), 1000)
    since = request.args.get('since', None)
    logs = plugin_manager.get_logs(plugin_id, limit=limit, since=since)
    return jsonify({'logs': logs})


@plugins_bp.route('/api/plugins/<plugin_id>/logs', methods=['DELETE'])
def api_clear_plugin_logs(plugin_id):
    """Clear all log entries for a plugin."""
    plugin_manager.clear_logs(plugin_id)
    return jsonify({'success': True})


@plugins_bp.route('/api/plugins/<plugin_id>/export')
def api_export_plugin(plugin_id):
    """Export a plugin as a downloadable ZIP file."""
    # Validate plugin_id
    if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
        return jsonify({'error': 'Invalid plugin id'}), 400

    plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
    if not os.path.isdir(plugin_dir):
        return jsonify({'error': f'Plugin not found: {plugin_id}'}), 404

    manifest_path = os.path.join(plugin_dir, 'plugin.json')
    if not os.path.isfile(manifest_path):
        return jsonify({'error': f'No plugin.json found for: {plugin_id}'}), 400

    # Build in-memory ZIP
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(plugin_dir):
                # Skip bulky/irrelevant directories
                dirs[:] = [d for d in dirs if d not in ('__pycache__', '.git', 'node_modules')]

                for filename in files:
                    # Skip .pyc files (compiled bytecode), .log files and dot-files (VCS/editor artifacts)
                    if filename.endswith(('.pyc', '.log')) or filename.startswith('.'):
                        continue
                    file_path = os.path.join(root, filename)
                    arcname = os.path.relpath(file_path, plugin_dir)
                    zf.write(file_path, arcname)

        try:
            with open(manifest_path, encoding='utf-8') as f:
                version = str(json.load(f).get('version') or '').strip()
        except (OSError, ValueError):
            version = ''
        version = re.sub(r'[^a-zA-Z0-9._+-]', '_', version)
        download_name = f'{plugin_id}-{version}.zip' if version else f'{plugin_id}.zip'

        buf.seek(0)
        return send_file(
            buf,
            mimetype='application/zip',
            as_attachment=True,
            download_name=download_name,
        )

    except PermissionError:
        return jsonify({'error': f'Permission denied reading plugin files for: {plugin_id}'}), 500
    except OSError as exc:
        return jsonify({'error': f'Failed to export plugin: {exc}'}), 500


@plugins_bp.route('/api/plugins/<plugin_id>', methods=['DELETE'])
def api_delete_plugin(plugin_id):
    """Uninstall and delete a plugin."""
    result = plugin_manager.uninstall_plugin(plugin_id)
    if 'error' in result:
        return jsonify(result), 400
    audit.log_plugin(user_id='admin', plugin_id=plugin_id, action='uninstall', ip=request.remote_addr or '')
    return jsonify(result)


# ── Per-Agent Plugin Settings ──

@plugins_bp.route('/api/agents/<agent_id>/plugin-settings')
def api_agent_plugin_settings(agent_id):
    """Get all per-agent plugin settings for an agent."""
    settings = plugin_manager.get_all_agent_plugin_settings(agent_id)
    return jsonify({'plugin_settings': settings})


@plugins_bp.route('/api/agents/<agent_id>/plugin-settings/<plugin_id>', methods=['PUT'])
def api_set_agent_plugin_settings(agent_id, plugin_id):
    """Save per-agent settings for a specific plugin."""
    data = request.get_json(force=True) or {}
    if plugin_id == 'mcp_client':
        from models.db import db
        if not db.get_agent(agent_id):
            return jsonify({'error': 'Agent not found'}), 404
        if not plugin_manager.is_plugin_enabled(plugin_id):
            return jsonify({'error': 'MCP Client is disabled'}), 403
    result = plugin_manager.set_agent_plugin_settings(
        plugin_id, agent_id, data, validate_only=request.args.get('validate') == '1')
    if 'error' in result:
        return jsonify(result), 400
    if plugin_id == 'mcp_client' and request.args.get('validate') != '1':
        result['settings'] = _public_config(plugin_id, plugin_manager.get_agent_plugin_settings(plugin_id, agent_id))
    return jsonify(result)


# ── Navbar: plugin pages live under the Plugins dropdown unless pinned ──

NAV_PINS_KEY = 'nav.pinned_plugin_items'


def get_nav_pins() -> list:
    """Paths of plugin nav items pinned as top-level navbar links."""
    from models.db import db
    try:
        pins = json.loads(db.get_setting(NAV_PINS_KEY) or '[]')
    except ValueError:
        return []
    return [p for p in pins if isinstance(p, str)] if isinstance(pins, list) else []


def build_plugin_nav(items: list, current_path: str) -> dict:
    """Split plugin nav items into pinned links and dropdown groups per plugin.

    ``menu_active`` marks the Plugins dropdown as the current section when the
    page is /plugins or an unpinned plugin page (pinned pages highlight their
    own top-level link instead).
    """
    pins = set(get_nav_pins())
    pinned, groups = [], {}
    menu_active = current_path.startswith('/plugins')
    for item in items:
        item = {**item, 'pinned': item['path'] in pins,
                'current': bool(item['path']) and current_path.startswith(item['path'])}
        if item['pinned']:
            pinned.append(item)
        elif item['current']:
            menu_active = True
        group = groups.setdefault(item['plugin_id'], {'name': item['plugin_name'], 'items': []})
        group['items'].append(item)
    return {'pinned': pinned, 'groups': list(groups.values()), 'menu_active': menu_active}


@plugins_bp.route('/api/plugins/nav-pins', methods=['PUT'])
def api_set_nav_pin():
    """Pin or unpin a plugin page as a top-level navbar link."""
    from models.db import db
    data = request.get_json(silent=True) or {}
    path = data.get('path')
    if path not in {i['path'] for i in plugin_manager.get_nav_items()}:
        return jsonify({'error': 'Unknown plugin navigation item'}), 400
    pins = [p for p in get_nav_pins() if p != path]
    if data.get('pinned'):
        pins.append(path)
    db.set_setting(NAV_PINS_KEY, json.dumps(pins))
    return jsonify({'success': True, 'pinned': pins})
