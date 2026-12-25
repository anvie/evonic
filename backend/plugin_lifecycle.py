"""
Plugin Lifecycle — PluginManager class for loading, unloading, and managing plugins.

Extracted from plugin_manager.py as part of the refactor. Handles:
- load/unload/reload, install/uninstall, enable/disable
- Config management, discovery & metadata
- Event bridging, route registration, dashboard cards
"""

import copy
import logging
import os
import re
import sys
import json
import shutil
import types
import zipfile
import tempfile
import threading
import importlib.util
from importlib.machinery import BYTECODE_SUFFIXES, EXTENSION_SUFFIXES
import inspect
import traceback
from collections import deque
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Callable, Tuple
from concurrent.futures import ThreadPoolExecutor

from backend.model_chain_vars import check_model_list, normalize_chains, parse_model_list, read_legacy_chain
from backend.plugin_sdk import PluginSDK
from backend.version import minimum_version_error
from backend.zip_validator import copytree_ignore
from backend.plugin_hooks import (
    _tool_guards, _message_interceptors, _builtin_suppressors,
    _tool_suppressors, _turn_gates, _tool_result_gates,
    _state_handlers, _unload_plugin_state_handlers,
)

_logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGINS_DIR = os.path.join(BASE_DIR, 'plugins')

# Plugins that became core features. A leftover copy in plugins/ is ignored and
# cannot be reinstalled, so it never registers a second copy of the feature.
RETIRED_PLUGIN_IDS = frozenset({'ask_user'})

# Suffixes a plugin module may be distributed as, highest precedence first.
# Source wins over bytecode, bytecode over native code: development, hot reload
# and __pycache__ invalidation keep behaving exactly as they do today, and a
# compiled artifact is only used when no source ships alongside it.
_CODED_SUFFIXES = ('.py',) + tuple(BYTECODE_SUFFIXES) + tuple(EXTENSION_SUFFIXES)


def _resolve_module_file(base_dir: str, stem: str) -> Optional[str]:
    """Return the file implementing <stem> inside base_dir, or None.

    Accepts every distribution shape a plugin may ship:
        handler.py                               plain source
        handler.pyc                              sourceless bytecode
        handler.cpython-311-x86_64-linux-gnu.so  native extension (Cython/Nuitka/C)
    A bare <stem>.so matches too, since ".so" is part of EXTENSION_SUFFIXES.
    The result is handed to importlib.util.spec_from_file_location, which already
    knows how to load all three forms.
    """
    if not base_dir:
        return None
    for suffix in _CODED_SUFFIXES:
        candidate = os.path.join(base_dir, f'{stem}{suffix}')
        if os.path.isfile(candidate):
            return candidate
    return None


def _is_compiled_module(path: Optional[str]) -> bool:
    """True when path points at a compiled artifact instead of plain source."""
    return bool(path) and not path.endswith('.py')

# Supported events
VALID_EVENTS = {
    'turn_complete', 'message_received', 'session_created', 'summary_updated',
    'processing_started', 'llm_thinking', 'llm_response_chunk',
    'tool_call_started', 'tool_executed', 'final_answer', 'message_sent',
    'kanban_task_created', 'kanban_task_updated',
    'schedule_fired', 'schedule_created', 'schedule_cancelled',
    'state_transition', 'llm_usage',
}


class PluginManager:
    MAX_LOG_ENTRIES = 500

    def __init__(self, load_plugins: bool = True):
        """Create a plugin manager.

        Pass load_plugins=False for metadata-only callers (CLI plugin list,
        requirements checks): importing a plugin handler executes its module
        level code, which in a short-lived process can mutate shared state
        the live server owns.
        """
        os.makedirs(PLUGINS_DIR, exist_ok=True)
        self._handlers: Dict[str, List[Tuple[str, Callable]]] = {}  # event -> [(plugin_id, fn)]
        self._modules: Dict[str, Any] = {}  # plugin_id -> loaded module
        self._logs: Dict[str, deque] = {}  # plugin_id -> deque of log entries
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='plugin')
        self._event_bridges: Dict[str, List[tuple]] = {}  # plugin_id -> [(event_name, bridge_fn)]
        self._blueprints: Dict[str, Any] = {}  # plugin_id -> Blueprint
        self._flask_app: Any = None  # set by bind_flask_app(); None in the CLI and most tests
        self._flask_bp_names: Dict[str, str] = {}  # plugin_id -> blueprint name live in Flask
        self._flask_routes_lock = threading.Lock()
        self._dashboard_cards: Dict[str, List[Tuple[str, Callable]]] = {}  # plugin_id -> [(card_id, fn)]
        self._nav_cache: Optional[List[Dict[str, Any]]] = None  # memoized get_nav_items()
        self._agent_tabs_cache: Dict[str, List[Dict]] = {}  # per-agent memoized get_agent_tabs()
        # Parsed-JSON cache keyed by path with mtime invalidation (tool-def
        # files are read on every agent context build via get_all_plugin_tool_defs).
        self._json_file_cache: Dict[str, tuple] = {}
        # plugin_id -> (handler path, mtime at load). A handler edited after it was
        # imported keeps running the old code until a reload/restart; this lets us say so.
        self._loaded_handler_mtimes: Dict[str, Tuple[str, float]] = {}
        self._stale_warned: Dict[str, float] = {}  # plugin_id -> on-disk mtime already warned about
        if load_plugins:
            self._load_all()
            self._start_stale_watch()

    def _is_plugin_enabled(self, plugin_id: str) -> bool:
        """Check if a plugin is enabled. DB is authoritative; absent = disabled."""
        from models.db import db
        return db.get_setting(f'plugin_enabled:{plugin_id}') == '1'

    def is_plugin_enabled(self, plugin_id: str) -> bool:
        """Public, Flask-free "is this plugin enabled?" — safe outside a request.

        ``get_plugin()`` is a UI accessor: it reads ``current_app.url_map`` and therefore needs an
        application context. Agent turns run in worker threads that have none, so anything deciding
        whether a plugin's tools may be used must ask this instead.
        """
        return self._is_plugin_enabled(plugin_id)

    STALE_SCAN_INTERVAL = 60.0

    def find_stale_plugins(self) -> List[Dict[str, Any]]:
        """Plugins whose handler file on disk is newer than the module in memory."""
        stale = []
        for plugin_id, (path, loaded_mtime) in list(self._loaded_handler_mtimes.items()):
            try:
                disk_mtime = os.path.getmtime(path)
            except OSError:
                continue
            if disk_mtime > loaded_mtime:
                stale.append({'plugin_id': plugin_id, 'handler': path,
                              'loaded_mtime': loaded_mtime, 'disk_mtime': disk_mtime})
        return stale

    def check_stale_plugins(self) -> List[Dict[str, Any]]:
        """Log one WARNING per plugin edit that the running process has not picked up."""
        stale = self.find_stale_plugins()
        for item in stale:
            pid = item['plugin_id']
            if self._stale_warned.get(pid) == item['disk_mtime']:
                continue
            self._stale_warned[pid] = item['disk_mtime']
            message = (f"Plugin '{pid}' handler on disk is newer than the loaded module "
                       f"- reload or restart required for the change to take effect")
            _logger.warning(message)
            self.add_log(pid, 'warn', message)
        return stale

    def _start_stale_watch(self) -> None:
        """Periodically run check_stale_plugins() on a daemon thread."""
        import threading

        def _loop():
            import time as _time
            while True:
                _time.sleep(self.STALE_SCAN_INTERVAL)
                try:
                    self.check_stale_plugins()
                except Exception:
                    _logger.debug("Stale plugin scan failed", exc_info=True)

        threading.Thread(target=_loop, name='plugin-stale-watch', daemon=True).start()

    def _load_all(self):
        """Load handlers from all enabled plugins at startup."""
        self._nav_cache = None
        self._agent_tabs_cache.clear()
        self._handlers.clear()
        self._modules.clear()
        self._event_bridges.clear()
        for plugin in self.list_plugins():
            if self._is_plugin_enabled(plugin['id']):
                too_old = minimum_version_error(plugin.get('min_evonic_version'), f'Plugin "{plugin["id"]}"')
                if too_old:                       # e.g. Evonic was downgraded after it was enabled
                    _logger.warning("Not loading plugin: %s", too_old)
                    self.add_log(plugin['id'], 'error', f'Not loaded: {too_old}')
                    continue
                self._load_plugin(plugin['id'])

    def _load_plugin(self, plugin_id: str, manifest: dict = None):
        """Load a plugin's handler.py and register its event handlers."""
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        handler_path = _resolve_module_file(plugin_dir, 'handler')

        # Register the plugin directory as a package so relative imports work
        pkg_name = f'plugin_pkg_{plugin_id}_{id(self)}'
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [plugin_dir]
        pkg.__package__ = pkg_name
        pkg.__file__ = os.path.join(plugin_dir, '__init__.py')
        sys.modules[pkg_name] = pkg

        # Read manifest if not provided
        if manifest is None:
            manifest_path = os.path.join(plugin_dir, 'plugin.json')
            if os.path.isfile(manifest_path):
                with open(manifest_path, encoding='utf-8') as f:
                    manifest = json.load(f)
            else:
                manifest = {}
        
        events = manifest.get('events', [])
        slash_commands = manifest.get('slash_commands', [])
        dashboard_cards = manifest.get('dashboard_cards', [])

        module = None

        if handler_path:
            try:
                # Load handler.py as a submodule of that package
                module_name = f'{pkg_name}.handler'
                try:
                    # Recorded before exec so an edit landing mid-import still reads as stale.
                    self._loaded_handler_mtimes[plugin_id] = (handler_path, os.path.getmtime(handler_path))
                    self._stale_warned.pop(plugin_id, None)
                except OSError:
                    pass
                spec = importlib.util.spec_from_file_location(module_name, handler_path)
                module = importlib.util.module_from_spec(spec)
                module.__package__ = pkg_name
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                self._modules[plugin_id] = module

                self._call_lifecycle_hook(plugin_id, module, 'on_enable', manifest)

                # Register handler functions and bridge them to the event stream
                from backend.event_stream import event_stream
                bridges = []
                for event_name in events:
                    fn_name = f'on_{event_name}'
                    fn = getattr(module, fn_name, None)
                    if fn and callable(fn):
                        if event_name not in self._handlers:
                            self._handlers[event_name] = []
                        self._handlers[event_name].append((plugin_id, fn))

                        bridge = self._make_event_bridge(plugin_id, fn)
                        event_stream.on(event_name, bridge)
                        bridges.append((event_name, bridge))

                self._event_bridges[plugin_id] = bridges

            except Exception as e:
                _logger.error("Failed to load plugin '%s': %s", plugin_id, e, exc_info=True)
                # Don't return — still try to load routes.py if it exists

        # Register slash commands declared in the manifest
        if slash_commands:
            for sc in slash_commands:
                sc_name = sc.get('id', '')
                sc_desc = sc.get('description', '')
                if sc_name:
                    try:
                        sdk = PluginSDK(plugin_id, manifest, {}, log_callback=self.add_log)
                        sdk.register_slash_command(sc_name, sc_desc)
                        self.add_log(plugin_id, 'info', f"Slash command registered: /{sc_name}")
                    except Exception as e:
                        self.add_log(plugin_id, 'error', f"Failed to register slash command '{sc_name}': {e}")
                        _logger.error("Failed to register slash command '%s' for '%s': %s", sc_name, plugin_id, e, exc_info=True)

        # Check for route registration (create_blueprint function)
        route_module = module

        if route_module is None or not hasattr(route_module, 'create_blueprint') or not callable(route_module.create_blueprint):
            routes_path = _resolve_module_file(plugin_dir, 'routes')
            if routes_path:
                try:
                    routes_module_name = f'{pkg_name}.routes'
                    routes_spec = importlib.util.spec_from_file_location(routes_module_name, routes_path)
                    routes_module = importlib.util.module_from_spec(routes_spec)
                    routes_module.__package__ = pkg_name
                    sys.modules[routes_module_name] = routes_module
                    routes_spec.loader.exec_module(routes_module)
                    route_module = routes_module
                except Exception as e:
                    self.add_log(plugin_id, 'error', f"Failed to load routes.py: {e}")
                    _logger.error("Failed to load routes.py for '%s': %s", plugin_id, e)
                    traceback.print_exc()

        if route_module and hasattr(route_module, 'create_blueprint') and callable(route_module.create_blueprint):
            try:
                bp = route_module.create_blueprint()
                self._blueprints[plugin_id] = bp
                self.add_log(plugin_id, 'info', f"Route blueprint registered: {bp.name}")
            except Exception as e:
                self.add_log(plugin_id, 'error', f"Failed to create blueprint: {e}")
                _logger.error("Failed to create blueprint for '%s': %s", plugin_id, e)
                traceback.print_exc()

        # Register dashboard card handlers (from handler.py if loaded)
        if dashboard_cards and module:
            self._dashboard_cards[plugin_id] = []
            for card in dashboard_cards:
                fn_name = card.get('handler')
                if fn_name:
                    fn = getattr(module, fn_name, None)
                    if fn and callable(fn):
                        card_id = card.get('id', fn_name)
                        self._dashboard_cards[plugin_id].append((card_id, fn))
                    else:
                        self.add_log(plugin_id, 'error', f"Dashboard card handler '{fn_name}' not found")
                        _logger.error("Dashboard card handler '%s' not found for '%s'", fn_name, plugin_id)
                else:
                    self.add_log(plugin_id, 'warn', f"Dashboard card missing 'handler' field: {card.get('id', '?')}")
            if self._dashboard_cards.get(plugin_id):
                self.add_log(plugin_id, 'info', f"Registered {len(self._dashboard_cards[plugin_id])} dashboard card(s)")

    def _call_lifecycle_hook(self, plugin_id: str, module: Any,
                             hook_name: str, manifest: dict = None) -> None:
        """Invoke an optional lifecycle hook with backward-compatible arity."""
        hook = getattr(module, hook_name, None)
        if not callable(hook):
            return

        try:
            arity_known = True
            try:
                parameters = inspect.signature(hook).parameters.values()
                accepts_sdk = any(
                    p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                               inspect.Parameter.POSITIONAL_OR_KEYWORD,
                               inspect.Parameter.VAR_POSITIONAL)
                    for p in parameters
                )
            except (ValueError, TypeError):
                # Compiled hooks (Cython/Nuitka/plain C extension) may expose no
                # introspectable signature at all. Assume the modern form, then
                # let the TypeError fallback below demote to the legacy one.
                accepts_sdk = True
                arity_known = False
            if accepts_sdk:
                sdk = PluginSDK(plugin_id, self.get_plugin_config(plugin_id), {},
                                log_callback=self.add_log)
                try:
                    hook(sdk)
                except TypeError:
                    if arity_known:
                        raise
                    hook()
            else:
                hook()
            self.add_log(plugin_id, 'info', f"Lifecycle hook completed: {hook_name}")
        except Exception as e:
            self.add_log(plugin_id, 'error', f"Lifecycle hook {hook_name} failed: {e}")
            _logger.error("Lifecycle hook %s failed for '%s': %s",
                          hook_name, plugin_id, e, exc_info=True)

    def _unload_plugin(self, plugin_id: str):
        """Remove all handler registrations for a plugin."""
        self._nav_cache = None  # covers reload (install/enable/disable) and uninstall
        self._agent_tabs_cache.clear()
        module = self._modules.pop(plugin_id, None)
        self._loaded_handler_mtimes.pop(plugin_id, None)
        self._stale_warned.pop(plugin_id, None)
        if module is not None:
            self._call_lifecycle_hook(plugin_id, module, 'on_disable')
        prefix = f'plugin_pkg_{plugin_id}_'
        for key in [k for k in sys.modules if k == prefix[:-1] or k.startswith(prefix)]:
            sys.modules.pop(key, None)
        # The plugin's helper modules, imported as plugins.<id>.<name>: left cached, an updated plugin would
        # keep running their old code behind its new handler and routes.
        package = f'plugins.{plugin_id}'
        for key in [k for k in sys.modules if k == package or k.startswith(package + '.')]:
            sys.modules.pop(key, None)
        parent = sys.modules.get('plugins')
        if parent is not None and hasattr(parent, plugin_id):
            delattr(parent, plugin_id)  # or "from plugins import <id>" returns the old module
        for event_name in list(self._handlers.keys()):
            self._handlers[event_name] = [
                (pid, fn) for pid, fn in self._handlers[event_name]
                if pid != plugin_id
            ]
            if not self._handlers[event_name]:
                del self._handlers[event_name]

        from backend.event_stream import event_stream
        for event_name, bridge in self._event_bridges.pop(plugin_id, []):
            event_stream.off(event_name, bridge)

        # Unregister side-channel and synchronous lifecycle hooks
        for registry in (_tool_guards, _message_interceptors, _builtin_suppressors,
                         _tool_suppressors,
                         _turn_gates, _tool_result_gates):
            registry[:] = [fn for fn in registry
                           if not getattr(fn, '__module__', '').startswith(prefix)]

        self._blueprints.pop(plugin_id, None)
        self._dashboard_cards.pop(plugin_id, None)

        # Unregister slash commands
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        manifest_path = os.path.join(plugin_dir, 'plugin.json')
        if os.path.isfile(manifest_path):
            with open(manifest_path, encoding='utf-8') as f:
                manifest = json.load(f)
            for sc in manifest.get('slash_commands', []):
                sc_name = sc.get('id', '')
                if sc_name:
                    from backend.slash_commands import command_registry
                    command_registry._commands.pop(sc_name, None)

    def get_dashboard_cards(self) -> List[Dict[str, Any]]:
        """Call all registered dashboard card handlers and collect results."""
        cards = []
        for plugin_id, card_list in self._dashboard_cards.items():
            for card_id, fn in card_list:
                try:
                    config = self.get_plugin_config(plugin_id)
                    sdk = PluginSDK(plugin_id, config, {},
                                    log_callback=self.add_log)
                    result = fn(sdk)
                    if result and isinstance(result, dict):
                        cards.append(result)
                except Exception as e:
                    self.add_log(plugin_id, 'error', f'Dashboard card handler error: {e}')
                    _logger.error("Dashboard card handler error in '%s': %s", plugin_id, e)
        return cards

    def reload_plugin(self, plugin_id: str):
        """Reload a plugin (unload then load if enabled).
        
        Note: This clears Python bytecode cache (__pycache__) to ensure
        fresh code is loaded, avoiding stale .pyc files from previous runs.
        """
        self._unload_plugin(plugin_id)
        
        # Clear __pycache__ to avoid stale bytecode
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        pycache_dir = os.path.join(plugin_dir, '__pycache__')
        if os.path.isdir(pycache_dir):
            import shutil
            try:
                shutil.rmtree(pycache_dir)
            except Exception as e:
                # Log but don't fail - stale cache is better than no reload
                import logging
                logging.getLogger(__name__).warning(
                    "Failed to clear __pycache__ for %s: %s", plugin_id, e
                )
        
        # The database is the authority on whether a plugin is on (as at startup); the "enabled" flag in plugin.json
        # is only a default and can be stale, which used to leave a plugin unloaded after a settings save.
        # A compiled handler cannot be swapped inside a live process: dlopen never
        # unloads, so a replaced .so keeps running the old code. Say so instead of
        # silently pretending the reload took effect.
        compiled_handler = _resolve_module_file(plugin_dir, 'handler')
        if _is_compiled_module(compiled_handler):
            kind = 'bytecode (.pyc)' if compiled_handler.endswith('.pyc') else 'native (.so)'
            message = (f'Handler shipped as {kind}; a replacement needs an Evonic '
                       f'restart before it takes effect')
            self.add_log(plugin_id, 'warn', message)
            _logger.warning('%s: %s', plugin_id, message)

        manifest = self._read_manifest(plugin_id)
        if manifest and self._is_plugin_enabled(plugin_id):
            self._load_plugin(plugin_id, manifest=manifest)
        self._sync_flask_routes(plugin_id)

    # ── Flask routes ──

    def bind_flask_app(self, app):
        """Serve every loaded plugin's blueprint from ``app`` and keep it in step with later reloads."""
        self._flask_app = app
        for plugin_id in list(self._blueprints):
            self._sync_flask_routes(plugin_id)

    def _sync_flask_routes(self, plugin_id: str):
        """Make Flask serve the plugin's current blueprint: drop what it served before, add what is loaded now.

        Without this a reload (install, update, enable, disable) swaps the plugin's Python modules but Flask
        keeps calling the old route functions until the server restarts, and a restart cuts every running turn.
        A request already running keeps the function it started with, so a streaming turn ends normally.
        """
        app = self._flask_app
        if app is None:
            return
        bp = self._blueprints.get(plugin_id)
        with self._flask_routes_lock:
            # shortcut: Flask has no public unregister and refuses setup calls after its first request,
            # so this edits its registries and lifts _got_first_request; revisit on a Flask major upgrade.
            for attempt in range(3):
                self._drop_flask_blueprint(app, self._flask_bp_names.pop(plugin_id, None))
                if bp is None:
                    return
                self._drop_flask_blueprint(app, bp.name)  # a half-done earlier attempt
                served = app._got_first_request
                app._got_first_request = False
                try:
                    app.register_blueprint(bp)
                    self._flask_bp_names[plugin_id] = bp.name
                    return
                except AssertionError as e:
                    # a request on another thread set the flag back mid-registration: start over
                    if attempt == 2:
                        self.add_log(plugin_id, 'error', f'Routes not registered: {e}')
                        _logger.error("Could not register routes of '%s': %s", plugin_id, e)
                except Exception as e:
                    self.add_log(plugin_id, 'error', f'Routes not registered: {e}')
                    _logger.error("Could not register routes of '%s': %s", plugin_id, e, exc_info=True)
                    self._drop_flask_blueprint(app, bp.name)
                    return
                finally:
                    app._got_first_request = app._got_first_request or served

    @staticmethod
    def _drop_flask_blueprint(app, name: Optional[str]):
        """Remove a blueprint (and blueprints nested in it) from a Flask app: rules, views and hooks."""
        if not name:
            return
        owned = lambda key: key is not None and (key == name or key.startswith(name + '.'))
        if any(owned(rule.endpoint.rpartition('.')[0]) for rule in app.url_map.iter_rules()):
            old = app.url_map
            new = copy.copy(old)  # keeps converters and matching options
            new._rules_by_endpoint, new._matcher = {}, type(old._matcher)(old.merge_slashes)
            new._remap, new._remap_lock = True, old.lock_class()
            for rule in old.iter_rules():
                if not owned(rule.endpoint.rpartition('.')[0]):
                    new.add(rule.empty())
            app.url_map = new
        for endpoint in [e for e in app.view_functions if owned(e.rpartition('.')[0])]:
            del app.view_functions[endpoint]
        for registry in (app.blueprints, app.before_request_funcs, app.after_request_funcs,
                         app.teardown_request_funcs, app.error_handler_spec, app.url_value_preprocessors,
                         app.url_default_functions, app.template_context_processors):
            for key in [k for k in registry if owned(k)]:
                del registry[key]

    # ── Logging ──

    def add_log(self, plugin_id: str, level: str, message: str):
        """Append a log entry to the plugin's ring buffer."""
        if plugin_id not in self._logs:
            self._logs[plugin_id] = deque(maxlen=self.MAX_LOG_ENTRIES)
        self._logs[plugin_id].append({
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'level': level,
            'message': message,
        })

    def get_logs(self, plugin_id: str, limit: int = 100,
                 since: str = None) -> List[Dict[str, str]]:
        """Return log entries for a plugin, optionally filtered by timestamp."""
        entries = list(self._logs.get(plugin_id, []))
        if since:
            entries = [e for e in entries if e['timestamp'] > since]
        return entries[-limit:]

    def clear_logs(self, plugin_id: str):
        """Clear all log entries for a plugin."""
        if plugin_id in self._logs:
            self._logs[plugin_id].clear()

    def _make_event_bridge(self, plugin_id: str, fn: Callable) -> Callable:
        """Create a bridge function that wraps a plugin handler for the event stream."""
        def bridge(event_data: dict):
            from models.db import db
            if db.get_setting('events_dispatch_enabled', '1') != '1':
                return
            preview_parts = []
            for k, v in event_data.items():
                s = str(v)
                preview_parts.append(f"{k}={s[:120]}")
            config = self.get_plugin_config(plugin_id)
            sdk = PluginSDK(plugin_id, config, event_data,
                            log_callback=self.add_log)
            self._executor.submit(self._safe_call, plugin_id, fn, event_data, sdk)
        return bridge

    # ── Route Registration ──

    def get_blueprints(self) -> Dict[str, Any]:
        """Return all registered plugin blueprints."""
        return self._blueprints

    def get_blueprint_names(self) -> List[str]:
        """Return list of registered blueprint names."""
        return list(self._blueprints.keys())

    def get_plugin_endpoints(self, plugin_id: str) -> List[Dict[str, Any]]:
        """Return HTTP routes registered by a plugin's runtime Flask blueprint."""
        blueprint = self._blueprints.get(plugin_id)
        if blueprint is None:
            return []

        from flask import current_app
        endpoint_prefix = f'{blueprint.name}.'
        endpoints = []
        for rule in current_app.url_map.iter_rules():
            if not rule.endpoint.startswith(endpoint_prefix):
                continue
            methods = sorted(method for method in rule.methods if method not in {'HEAD', 'OPTIONS'})
            endpoints.append({
                'path': rule.rule,
                'methods': methods,
                'endpoint': rule.endpoint,
            })
        return sorted(endpoints, key=lambda item: (item['path'], item['methods'], item['endpoint']))

    def get_plugin_tools(self, plugin_id: str) -> List[Dict[str, Any]]:
        """Return the agent tools a plugin declares in its ``tools_file``, for display.

        Read from the file whether or not the plugin is enabled, so an admin can see what enabling it would add.
        ``implemented`` says whether ``backend/tools/<name>.py`` exists, which a tool needs in order to run.
        """
        manifest = self._read_manifest(plugin_id) or {}
        tools_file = manifest.get('tools_file')
        if not tools_file:
            return []
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        data = self._read_json_cached(os.path.join(plugin_dir, tools_file))
        if not isinstance(data, list):
            return []
        tools = []
        for item in data:
            fn = item.get('function') if isinstance(item, dict) else None
            name = fn.get('name') if isinstance(fn, dict) else None
            if not name:
                continue
            schema = fn.get('parameters') if isinstance(fn.get('parameters'), dict) else {}
            required = set(schema.get('required') or [])
            parameters = [{'name': pname,
                           'type': pdef.get('type', '') if isinstance(pdef, dict) else '',
                           'description': pdef.get('description', '') if isinstance(pdef, dict) else '',
                           'enum': pdef.get('enum') if isinstance(pdef, dict) else None,
                           'items': (pdef.get('items') or {}).get('type') if isinstance(pdef, dict) and isinstance(pdef.get('items'), dict) else None,
                           'required': pname in required}
                          for pname, pdef in (schema.get('properties') or {}).items()]
            tools.append({
                'id': f'plugin:{plugin_id}:{name}',
                'name': name,
                'description': fn.get('description', ''),
                'parameters': parameters,
                'implemented': bool(re.match(r'^[A-Za-z0-9_]+$', name)) and os.path.isfile(
                    os.path.join(plugin_dir, 'backend', 'tools', f'{name}.py')),
            })
        return tools

    def dispatch(self, event_name: str, event_data: dict):
        """Dispatch an event via the event stream (non-blocking). Backward compat."""
        from backend.event_stream import event_stream
        event_stream.emit(event_name, event_data)

    def _safe_call(self, plugin_id: str, fn: Callable, event: dict, sdk: PluginSDK):
        """Call a handler function with error isolation."""
        try:
            fn(event, sdk)
        except Exception as e:
            self.add_log(plugin_id, 'error', f"Handler error: {e}")
            _logger.error("Handler error in '%s': %s", plugin_id, e, exc_info=True)

    # ── Discovery & metadata ──

    def list_plugins(self) -> List[Dict[str, Any]]:
        """List all installed plugins with metadata."""
        plugins = []
        if not os.path.isdir(PLUGINS_DIR):
            return plugins
        for name in sorted(os.listdir(PLUGINS_DIR)):
            if name in RETIRED_PLUGIN_IDS:
                continue
            plugin_dir = os.path.join(PLUGINS_DIR, name)
            manifest_path = os.path.join(plugin_dir, 'plugin.json')
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, encoding='utf-8') as f:
                    manifest = json.load(f)
                manifest['_dir'] = plugin_dir
                manifest['event_count'] = len(manifest.get('events', []))
                manifest['enabled'] = self._is_plugin_enabled(name)
                manifest['is_system'] = manifest.get('category') == 'system'
                plugins.append(manifest)
            except (json.JSONDecodeError, KeyError):
                continue
        return plugins

    # ── Plugin-provided agent tools ──

    def _read_json_cached(self, path: str):
        """Parse a JSON file, cached by mtime. Returns a deep copy so callers
        can tag/mutate the result without polluting the cache.  Returns None
        if the file is missing or unparseable.  Unlocked: a concurrent race
        just parses the same file twice, which is harmless."""
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            self._json_file_cache.pop(path, None)
            return None
        cached = self._json_file_cache.get(path)
        if cached is None or cached[0] != mtime:
            try:
                with open(path, encoding='utf-8') as f:
                    data = json.load(f)
            except (json.JSONDecodeError, IOError):
                return None
            cached = (mtime, data)
            self._json_file_cache[path] = cached
        return copy.deepcopy(cached[1])

    def get_all_plugin_tool_defs(self) -> List[Dict[str, Any]]:
        """Load tool definitions from all ENABLED plugins declaring tools_file.

        Mirrors skills_manager.get_all_skill_tool_defs: the tools file is a
        flat JSON array of function defs; each def is tagged with its plugin
        origin and the namespaced ID 'plugin:<plugin_id>:<fn_name>'.
        """
        all_defs = []
        for plugin in self.list_plugins():
            if not plugin.get('enabled'):
                continue
            tools_file = plugin.get('tools_file', '')
            if not tools_file:
                continue
            plugin_id = plugin.get('id', '')
            plugin_dir = plugin.get('_dir', os.path.join(PLUGINS_DIR, plugin_id))
            data = self._read_json_cached(os.path.join(plugin_dir, tools_file))
            if not isinstance(data, list):
                continue
            for d in data:
                if not isinstance(d, dict):
                    continue
                fn_name = d.get('function', {}).get('name', '')
                if not fn_name:
                    continue
                d['id'] = f'plugin:{plugin_id}:{fn_name}'
                d['_plugin_id'] = plugin_id
                d['_plugin_dir'] = plugin_dir
                all_defs.append(d)
        return all_defs

    def find_plugin_tool_backend(self, tool_name: str,
                                 plugin_id: str = None) -> Tuple[Optional[str], Optional[str]]:
        """Locate plugins/<id>/backend/tools/<tool_name>.py in enabled plugins.

        Returns (path, plugin_id) of the first match, or (None, None).
        If plugin_id is given, only that plugin is searched.
        """
        if not re.match(r'^[A-Za-z0-9_]+$', tool_name or ''):
            return None, None
        for plugin in self.list_plugins():
            pid = plugin.get('id', '')
            if plugin_id and pid != plugin_id:
                continue
            if not plugin.get('enabled'):
                continue
            plugin_dir = plugin.get('_dir', os.path.join(PLUGINS_DIR, pid))
            tool_path = _resolve_module_file(
                os.path.join(plugin_dir, 'backend', 'tools'), tool_name)
            if tool_path:
                return tool_path, pid
        return None, None

    def get_nav_items(self) -> List[Dict[str, Any]]:
        """Return nav items declared by all enabled plugins.

        Memoized: called on every page render via a context processor, so
        avoid re-scanning the plugins dir + DB each time. Invalidated on
        plugin load/unload/reload.
        """
        if self._nav_cache is not None:
            return self._nav_cache
        items = []
        for plugin in self.list_plugins():
            if plugin['enabled']:
                for item in plugin.get('nav_items', []):
                    items.append({
                        'label': item.get('label', ''),
                        'path': item.get('path', ''),
                        'plugin_id': plugin['id'],
                        'plugin_name': plugin.get('name') or plugin['id'],
                    })
        self._nav_cache = items
        return items

    def get_agent_tabs(self, agent_id: str) -> List[Dict[str, Any]]:
        """Return agent_detail tabs declared by enabled plugins for a specific agent.

        Memoized per-agent: keyed by (agent_id, panel_config_mtime) so the
        cache invalidates when the panel plugin's config for this agent
        changes. Follows the same architecture as get_nav_items().
        """
        # Get panel plugin's per-agent config to use _updated_at as cache mtime
        panel_config = self.get_agent_plugin_settings("panel", agent_id)
        config_mtime = panel_config.get("_updated_at", 0)
        cache_key = f"{agent_id}:{config_mtime}"

        if cache_key in self._agent_tabs_cache:
            return self._agent_tabs_cache[cache_key]

        items = []
        for plugin in self.list_plugins():
            if not plugin['enabled']:
                continue
            for item in plugin.get('agent_tabs', []):
                items.append({
                    'id': item.get('id', ''),
                    'label': item.get('label', ''),
                    'endpoint': item.get('endpoint', ''),
                    'plugin_id': plugin['id'],
                })

        self._agent_tabs_cache[cache_key] = items
        return items

    def invalidate_agent_tabs(self, agent_id: str = None):
        """Clear agent_tabs cache per-agent or all.

        Args:
            agent_id: If provided, clear only cache entries for this agent.
                      If None, clear all agent_tabs cache.
        """
        if agent_id is None:
            self._agent_tabs_cache.clear()
        else:
            prefix = f"{agent_id}:"
            keys_to_remove = [k for k in self._agent_tabs_cache if k.startswith(prefix)]
            for k in keys_to_remove:
                del self._agent_tabs_cache[k]

    def get_cli_commands(self) -> Dict[str, Any]:
        """Return CLI commands declared by all enabled plugins."""
        result = {}
        for plugin in self.list_plugins():
            if not self._is_plugin_enabled(plugin['id']):
                continue
            cli_commands = plugin.get('cli_commands', [])
            plugin_id = plugin['id']
            module = self._modules.get(plugin_id)
            for cmd in cli_commands:
                cmd_name = cmd.get('name', '')
                if not cmd_name:
                    continue
                cmd_info = {
                    'help': cmd.get('help', ''),
                    'description': cmd.get('description', ''),
                    'handler': cmd.get('handler'),
                    'plugin_id': plugin_id,
                }
                subcommands = {}
                for sub in cmd.get('subcommands', []):
                    sub_name = sub.get('name', '')
                    if not sub_name:
                        continue
                    sub_info = {
                        'help': sub.get('help', ''),
                        'description': sub.get('description', ''),
                        'handler': sub.get('handler'),
                        'arguments': sub.get('arguments', []),
                        'plugin_id': plugin_id,
                    }
                    subcommands[sub_name] = sub_info
                cmd_info['subcommands'] = subcommands
                result[cmd_name] = cmd_info
        return result

    def get_plugin(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        """Get a single plugin's metadata, events, variables, config, and README."""
        manifest = self._read_manifest(plugin_id)
        if not manifest:
            return None
        manifest['enabled'] = self._is_plugin_enabled(plugin_id)
        manifest['events'] = manifest.get('events', [])
        manifest['event_count'] = len(manifest['events'])
        manifest['endpoints'] = self.get_plugin_endpoints(plugin_id)
        manifest['endpoint_count'] = len(manifest['endpoints'])
        manifest['tools'] = self.get_plugin_tools(plugin_id)
        manifest['tool_count'] = len(manifest['tools'])
        manifest['variables'] = manifest.get('variables', [])
        manifest['config'] = self.get_plugin_config(plugin_id)

        # Read README.md if it exists
        readme_path = os.path.join(PLUGINS_DIR, plugin_id, 'README.md')
        if os.path.isfile(readme_path):
            try:
                with open(readme_path, encoding='utf-8') as f:
                    manifest['readme'] = f.read()
            except (IOError, UnicodeDecodeError):
                manifest['readme'] = None
        else:
            manifest['readme'] = None

        return manifest

    def _read_manifest(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        """Read a plugin's manifest file."""
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        manifest_path = os.path.join(plugin_dir, 'plugin.json')
        if not os.path.isfile(manifest_path):
            return None
        try:
            with open(manifest_path, encoding='utf-8') as f:
                manifest = json.load(f)
            manifest['_dir'] = plugin_dir
            return manifest
        except (json.JSONDecodeError, IOError):
            return None

    def _installed_manifest(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        """Manifest of an existing installation, or None when nothing is installed.

        A directory without a readable ``plugin.json`` is not an installation:
        an interrupted install, or a working tree left behind by a branch
        switch, can leave an empty shell behind. Such a leftover must not make
        the next install fail with "already installed" — the caller replaces it.
        """
        manifest = self._read_manifest(plugin_id)
        if manifest is None:
            leftover = os.path.join(PLUGINS_DIR, plugin_id)
            if os.path.isdir(leftover):
                _logger.warning(
                    "Replacing leftover plugin directory without a readable manifest: %s",
                    leftover,
                )
        return manifest

    # ── Install / Uninstall ──

    def install_plugin(self, zip_path: str, force: bool = False) -> Dict[str, Any]:
        """Install a plugin from a zip file."""
        if not zipfile.is_zipfile(zip_path):
            return {'error': 'Not a valid zip file'}

        with tempfile.TemporaryDirectory() as tmp_dir:
            with zipfile.ZipFile(zip_path, 'r') as zf:
                for entry in zf.namelist():
                    if entry.startswith('/') or '..' in entry:
                        return {'error': f'Unsafe path in zip: {entry}'}
                zf.extractall(tmp_dir)

            manifest_path = self._find_manifest(tmp_dir)
            if not manifest_path:
                return {'error': 'No plugin.json found in zip'}

            with open(manifest_path, encoding='utf-8') as f:
                manifest = json.load(f)

            plugin_id = manifest.get('id', '')
            if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
                return {'error': f'Invalid plugin id: {plugin_id}'}
            if plugin_id in RETIRED_PLUGIN_IDS:
                return {'error': f'Plugin "{plugin_id}" is now built into Evonic and cannot be installed.'}

            too_old = minimum_version_error(manifest.get('min_evonic_version'), f'Plugin "{plugin_id}"')
            if too_old:
                return {'error': too_old}

            plugin_src = os.path.dirname(manifest_path)
            plugin_dest = os.path.join(PLUGINS_DIR, plugin_id)

            if self._installed_manifest(plugin_id) and not force:
                return {'error': f'Plugin "{plugin_id}" is already installed. Uninstall it first or use force to overwrite.'}

            if os.path.exists(plugin_dest):
                shutil.rmtree(plugin_dest)
            shutil.copytree(plugin_src, plugin_dest, ignore=copytree_ignore)

            self.reload_plugin(plugin_id)
            return manifest

    def install_plugin_from_dir(self, source_dir: str, force: bool = False) -> Dict[str, Any]:
        """Install a plugin from a directory path (for CLI usage)."""
        manifest_path = os.path.join(source_dir, 'plugin.json')
        if not os.path.isfile(manifest_path):
            return {'error': f'No plugin.json found in {source_dir}'}

        with open(manifest_path, encoding='utf-8') as f:
            manifest = json.load(f)

        plugin_id = manifest.get('id', '')
        if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
            return {'error': f'Invalid plugin id: {plugin_id}'}
        if plugin_id in RETIRED_PLUGIN_IDS:
            return {'error': f'Plugin "{plugin_id}" is now built into Evonic and cannot be installed.'}

        too_old = minimum_version_error(manifest.get('min_evonic_version'), f'Plugin "{plugin_id}"')
        if too_old:
            return {'error': too_old}

        plugin_dest = os.path.join(PLUGINS_DIR, plugin_id)
        source_norm = os.path.normpath(os.path.abspath(source_dir))
        dest_norm = os.path.normpath(os.path.abspath(plugin_dest))

        if source_norm != dest_norm:
            if self._installed_manifest(plugin_id) and not force:
                return {'error': f'Plugin "{plugin_id}" is already installed. Uninstall it first or use force to overwrite.'}
            if os.path.exists(plugin_dest):
                shutil.rmtree(plugin_dest)
            shutil.copytree(source_dir, plugin_dest, ignore=copytree_ignore)

        self.reload_plugin(plugin_id)
        return manifest

    def uninstall_plugin(self, plugin_id: str) -> Dict[str, Any]:
        """Uninstall a plugin: unload handlers then delete directory."""
        if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
            return {'error': 'Invalid plugin id'}

        manifest = self._read_manifest(plugin_id)
        if not manifest:
            return {'error': f'Plugin not found: {plugin_id}'}

        if manifest.get('category') == 'system':
            return {'error': f'Cannot delete system plugin: {plugin_id}'}

        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        if not os.path.isdir(plugin_dir):
            return {'error': f'Plugin not found: {plugin_id}'}

        self._unload_plugin(plugin_id)
        self._sync_flask_routes(plugin_id)
        shutil.rmtree(plugin_dir)
        return {'success': True}

    # ── Enable / Disable ──

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> Dict[str, Any]:
        """Enable or disable a plugin. State is stored in DB, not in plugin.json."""
        manifest = self._read_manifest(plugin_id)
        if not manifest:
            return {'error': f'Plugin not found: {plugin_id}'}
        if enabled:
            too_old = minimum_version_error(manifest.get('min_evonic_version'), f'Plugin "{plugin_id}"')
            if too_old:
                return {'error': too_old}

        from models.db import db
        db.set_setting(f'plugin_enabled:{plugin_id}', '1' if enabled else '0')
        self.reload_plugin(plugin_id)

        manifest = self._read_manifest(plugin_id) or {}
        manifest['enabled'] = enabled
        manifest.pop('_dir', None)
        return manifest

    # ── Configuration ──

    def get_plugin_variables(self, plugin_id: str) -> List[Dict[str, Any]]:
        """Read the variables schema from plugin.json."""
        manifest = self._read_manifest(plugin_id)
        if not manifest:
            return []
        return manifest.get('variables', [])

    def get_plugin_config(self, plugin_id: str) -> Dict[str, Any]:
        """Load raw configuration from DB merged with defaults from variables schema."""
        variables = self.get_plugin_variables(plugin_id)
        config = {}
        for v in variables:
            config[v['name']] = v.get('default', '')

        from models.db import db

        has_db_values = variables and any(
            db.get_setting(f'plugin_config:{plugin_id}:{v["name"]}') is not None
            for v in variables
        )

        if not has_db_values:
            config_path = os.path.join(PLUGINS_DIR, plugin_id, 'config.json')
            if os.path.isfile(config_path):
                try:
                    with open(config_path, encoding='utf-8') as f:
                        file_config = json.load(f)
                    var_names = {v['name'] for v in variables}
                    for name, val in file_config.items():
                        if name in var_names:
                            db.set_setting(f'plugin_config:{plugin_id}:{name}', str(val))
                except (json.JSONDecodeError, IOError):
                    pass

        for v in variables:
            key = f'plugin_config:{plugin_id}:{v["name"]}'
            stored = db.get_setting(key)
            if stored is not None:
                var_type = v.get('type', 'string')
                if var_type == 'boolean':
                    config[v['name']] = stored in ('1', 'true', 'True')
                elif var_type == 'number':
                    try:
                        config[v['name']] = float(stored) if '.' in stored else int(stored)
                    except ValueError:
                        pass
                elif var_type == 'model_list':
                    try:
                        config[v['name']] = parse_model_list(stored)
                    except (ValueError, TypeError):
                        config[v['name']] = []
                else:
                    config[v['name']] = stored

        read_legacy_chain(variables, config,
                          lambda name: db.get_setting(f'plugin_config:{plugin_id}:{name}') is not None)
        return config

    def set_plugin_config(self, plugin_id: str, values: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and save config values to DB."""
        if not re.match(r'^[a-zA-Z0-9_-]+$', plugin_id):
            return {'error': 'Invalid plugin id'}
        plugin_dir = os.path.join(PLUGINS_DIR, plugin_id)
        if not os.path.isdir(plugin_dir):
            return {'error': f'Plugin not found: {plugin_id}'}

        variables = self.get_plugin_variables(plugin_id)
        var_map = {v['name']: v for v in variables}

        clean = {}
        for name, val in values.items():
            if name not in var_map:
                continue
            var_def = var_map[name]
            var_type = var_def.get('type', 'string')
            try:
                if var_type == 'number':
                    clean[name] = float(val) if '.' in str(val) else int(val)
                elif var_type == 'boolean':
                    clean[name] = bool(val)
                elif var_type == 'model_list':
                    clean[name] = check_model_list(val, var_def)
                else:
                    clean[name] = str(val)
            except (ValueError, TypeError):
                return {'error': f'Invalid value for {var_def.get("label", name)}: expected {var_type}'}
            # Variables named *_JSON hold structured config; reject malformed JSON
            # here so a broken value is never persisted and then silently ignored.
            json_error = self._validate_json_variable(name, var_def, clean[name])
            if json_error:
                return {'error': json_error}

        normalize_chains(variables, clean)

        from models.db import db
        for name, val in clean.items():
            db.set_setting(f'plugin_config:{plugin_id}:{name}',
                           json.dumps(val) if isinstance(val, list) else str(val))

        self.reload_plugin(plugin_id)
        return {'success': True, 'config': self.get_plugin_config(plugin_id)}

    @staticmethod
    def _validate_json_variable(name: str, var_def: Dict[str, Any],
                                value: Any) -> Optional[str]:
        """Return an error message when a *_JSON variable does not hold valid JSON."""
        if not str(name).upper().endswith('_JSON'):
            return None
        label = var_def.get('label', name)
        text = str(value if value is not None else '').strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as e:
            return (f'Invalid JSON in {label}: {e.msg} '
                    f'(line {e.lineno}, column {e.colno})')
        if not isinstance(parsed, (dict, list)):
            return (f'Invalid JSON in {label}: expected an object or array, '
                    f'got {type(parsed).__name__}')
        return None

    # ── Per-Agent Plugin Settings ──

    def get_agent_settings_schema(self, plugin_id: str) -> List[Dict[str, Any]]:
        """Read the agent_settings schema from plugin.json."""
        manifest = self._read_manifest(plugin_id)
        if not manifest:
            return []
        return manifest.get('agent_settings', [])

    def get_agent_plugin_settings(self, plugin_id: str, agent_id: str) -> Dict[str, Any]:
        """Load per-agent settings from DB merged with defaults from schema."""
        schema = self.get_agent_settings_schema(plugin_id)
        if not schema:
            return {}
        from models.db import db
        # One prefix query for all settings instead of one query per field
        prefix = f'plugin_agent_setting:{plugin_id}:{agent_id}:'
        stored_map = db.get_settings_by_prefix(prefix)
        result = {}
        for s in schema:
            name = s['name']
            default = s.get('default', '')
            stored = stored_map.get(f'{prefix}{name}')
            if stored is None:
                result[name] = default
            else:
                var_type = s.get('type', 'string')
                if var_type == 'boolean':
                    result[name] = stored in ('1', 'true', 'True')
                elif var_type == 'number':
                    try:
                        result[name] = float(stored) if '.' in stored else int(stored)
                    except ValueError:
                        result[name] = default
                else:
                    result[name] = stored
        return result

    def set_agent_plugin_settings(self, plugin_id: str, agent_id: str, values: Dict[str, Any],
                                  *, validate_only=False) -> Dict[str, Any]:
        """Validate and save per-agent plugin settings to DB."""
        schema = self.get_agent_settings_schema(plugin_id)
        if not schema:
            return {'error': f'No agent_settings defined for plugin {plugin_id}'}
        var_map = {s['name']: s for s in schema}
        from models.db import db
        if plugin_id == 'mcp_client':
            from plugins.mcp_client.backend.config import MCPError, prepare_settings
            try:
                clean = prepare_settings(values, self.get_agent_plugin_settings(plugin_id, agent_id),
                                         self.get_plugin_config(plugin_id))
            except MCPError as exc:
                return {'error': str(exc)}
            if not validate_only:
                db.set_settings_atomic({f'plugin_agent_setting:{plugin_id}:{agent_id}:{key}': str(value)
                                        for key, value in clean.items()})
            return {'success': True}
        if validate_only:
            return {'error': 'Validation unavailable for this plugin'}
        for name, val in values.items():
            if name not in var_map:
                continue
            var_def = var_map[name]
            var_type = var_def.get('type', 'string')
            key = f'plugin_agent_setting:{plugin_id}:{agent_id}:{name}'
            if var_type == 'boolean':
                db.set_setting(key, '1' if val else '0')
            else:
                if var_type == 'select':
                    allowed = [str(o['value'] if isinstance(o, dict) else o)
                               for o in var_def.get('options') or []]
                    if str(val) not in allowed:
                        return {'error': f"Invalid value for {name}: must be one of {', '.join(allowed)}"}
                db.set_setting(key, str(val))
        return {'success': True}

    def get_all_agent_plugin_settings(self, agent_id: str) -> List[Dict[str, Any]]:
        """Collect per-agent settings from all enabled plugins that declare agent_settings."""
        result = []
        for plugin in self.list_plugins():
            plugin_id = plugin['id']
            if not self._is_plugin_enabled(plugin_id):
                continue
            schema = self.get_agent_settings_schema(plugin_id)
            if not schema:
                continue
            values = self.get_agent_plugin_settings(plugin_id, agent_id)
            if plugin_id == 'mcp_client':
                from plugins.mcp_client.backend.config import public_servers
                values['MCP_SERVERS'] = public_servers(values.get('MCP_SERVERS'))
            settings = []
            for s in schema:
                entry = dict(s)
                entry['value'] = values.get(s['name'], s.get('default', ''))
                settings.append(entry)
            result.append({
                'plugin_id': plugin_id,
                'plugin_name': plugin.get('name', plugin_id),
                'settings': settings,
            })
        return result

    # ── Helpers ──

    def _find_manifest(self, directory: str) -> Optional[str]:
        """Find plugin.json at root or one level deep in extracted zip."""
        root_manifest = os.path.join(directory, 'plugin.json')
        if os.path.isfile(root_manifest):
            return root_manifest
        for name in os.listdir(directory):
            sub = os.path.join(directory, name)
            if os.path.isdir(sub):
                sub_manifest = os.path.join(sub, 'plugin.json')
                if os.path.isfile(sub_manifest):
                    return sub_manifest
        return None
