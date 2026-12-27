"""Evonic CLI commands — start, stop, status, plugin, and skill management."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime

# Ensure the project root is on sys.path so we can import backend modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Add bundled libraries to sys.path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for lib_dir in ("lib",):
    lib_path = os.path.join(ROOT, lib_dir)
    if os.path.isdir(lib_path) and lib_path not in sys.path:
        sys.path.insert(0, lib_path)

# Cross-platform advisory file locking (POSIX flock / Windows msvcrt). Imported
# after the sys.path setup above because it lives in the ``backend`` package.
from backend.file_lock import AlreadyLockedError, open_and_lock, release


# PID file location.
#
# Resolve the run/ directory for PID file storage. Supports both legacy
# shared/run/ path (from old release-based layout) and the current run/
# directory at the project root.
def _resolve_pid_dir():
    shared_run = os.path.join(ROOT, "shared", "run")
    if os.path.isdir(shared_run):
        return shared_run
    return os.path.join(ROOT, "run")


PID_DIR = _resolve_pid_dir()
PID_FILE = os.path.join(PID_DIR, "evonic.pid")


# Banner colors by day of week (0=Monday, 1=Tuesday, ...)
_DAY_COLORS = [
    "\033[91m",  # Monday   - Bright Red
    "\033[35m",  # Tuesday  - Magenta
    "\033[32m",  # Wednesday - Green
    "\033[93m",  # Thursday - Bright Yellow
    "\033[34m",  # Friday   - Blue
    "\033[36m",  # Saturday - Cyan
    "\033[93m",  # Sunday   - Bright Yellow (gold)
]
_RESET = "\033[0m"

EVONIC_BANNER = (
    _DAY_COLORS[datetime.now().weekday()]
    + r"""

         ░░░░░░░░░░░░░░░░░░░░░░░░
       ░░▒▒███████████████████▒▒░░
     ░░▒▒██▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓██▒▒░░      ___________                  .__.
     ░░▒▒██▓█████████████████▓██▒▒░░      \_   _____/__  ______   ____ |__| _____
     ░░▒▒██▓█████ ██  ██ ████▓██▒▒░░       |    __)_\  \/ /    \ /    \|  |/ ____\
     ░░▒▒██▓█████████████████▓██▒▒░░       |        \\   (  ()  )   |  \  \  \____
     ░░▒▒███████████████████████▒▒░░      /_______  / \_/ \____/|___|  /__|\___  /
       ░░▒▒░░░░░░░░░░░░░░░░░░▒▒░░                 \/                 \/        \/
        ▓▓ ░░▓▓ ░░ ▓▓ ░░▓▓ ░░▓▓
      ▒▒ ░░ ▒▒ ▓▓  ▒▒  ▓▓   ▒▒▒
        ░░ ░▒░  ▓▓  ▒▒  ▓▓  ░▓
          ▒▒ ▒▒░▒▒  ▒▒░░▒  ▒▒
            ░░    ▓▓▓▓    ▓▓
              ▒▒        ▒▒

"""
    + _RESET
)


def _display_version():
    try:
        from backend.version import get_version
        return get_version()
    except Exception:
        return ""


def print_motd():
    """Banner with live status, shown when `evonic` runs without a command."""
    from cli import ui
    pid = _get_pid()
    running = pid is not None and _is_running(pid)
    url = None
    if running:
        try:
            import config
            url = f"http://localhost:{config.PORT}"
        except Exception:
            pass
    print(ui.motd(version=_display_version(), status="running" if running else "stopped", url=url))


def _is_setup_done():
    """Check if evonic setup has been completed (super agent exists)."""
    try:
        db = _get_db()
        return db.has_super_agent()
    except Exception:
        return False


def _get_pid():
    """Read PID from file. Returns None if not found or file doesn't exist."""
    if not os.path.exists(PID_FILE):
        return None
    try:
        with open(PID_FILE, "r") as f:
            content = f.read().strip()
            if not content:
                return None
            return int(content)
    except (ValueError, IOError):
        return None


def _is_running(pid):
    """Check if a process with the given PID is actually running."""
    if pid is None:
        return False
    try:
        os.kill(pid, 0)  # Signal 0 checks if process exists
        return True
    except OSError:
        return False


def _write_pid(pid, fd=None):
    """Write PID to the PID file.

    When ``fd`` is given the PID is written through that already-open
    descriptor instead of reopening the file. This keeps the write from
    truncating (or conflicting with) a byte-range lock we hold on the same
    file, which is a lock violation on Windows.
    """
    os.makedirs(PID_DIR, exist_ok=True)
    if fd is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, str(pid).encode())
        return
    with open(PID_FILE, "w") as f:
        f.write(str(pid))


def _remove_pid():
    """Remove PID file."""
    if os.path.exists(PID_FILE):
        os.remove(PID_FILE)


def _acquire_pid_lock():
    """Acquire an exclusive lock on the PID file.

    Uses the cross-platform :mod:`backend.file_lock` helper so the guard works
    on Linux, macOS, and Windows. The lock is held for the lifetime of the
    returned file descriptor; if another instance already holds it, exit
    immediately to prevent a second server process from starting.

    Returns:
        The open file descriptor holding the lock. Callers must keep it open
        for as long as the lock should be held.
    """
    if not os.path.exists(PID_DIR):
        os.makedirs(PID_DIR, exist_ok=True)

    try:
        return open_and_lock(PID_FILE)
    except AlreadyLockedError:
        existing_pid = _get_pid()
        msg = "Server is already running"
        if existing_pid:
            msg += f" (PID: {existing_pid})"
        print(msg)
        sys.exit(1)
    except OSError as e:
        print(f"Error: Could not open PID file {PID_FILE}: {e}")
        sys.exit(1)


def _ensure_admin_password():
    from backend.setup import ensure_admin_password
    return ensure_admin_password()


def _announce_generated_password(password):
    """Show a generated admin password prominently; no-op when none was made."""
    if not password:
        return
    import shutil
    from backend.setup import initial_admin_password_path
    from cli import ui
    # Leave room for the indent, the box edges and the label column.
    room = shutil.get_terminal_size((100, 24)).columns - 2 - 4 - 11
    saved_in = ui.fit(ui.home_short(initial_admin_password_path()), room)
    print()
    print(ui.card([
        ui.kv("Password", ui.bold(ui.accent(password))),
        ui.kv("Saved in", ui.dim(saved_in)),
        "",
        ui.dim("Change it any time with ") + ui.accent("evonic pass"),
    ], title="Admin dashboard login"))
    print()


def start_server(port=None, host=None, debug=None, daemon=False):
    """Start the Flask server. Runs in foreground by default; use daemon=True to background."""
    # Check if setup is complete
    # if not _is_setup_done():
    #    print("Evonic has not been set up yet.")
    #    print("Please run 'evonic setup' first to configure your platform.")
    #    sys.exit(1)

    # Acquire exclusive file lock — fail fast if another instance is running.
    # For foreground mode the lock is held for the entire server lifetime.
    # For daemon mode the child process (app.py) will acquire its own lock.
    pid_lock_fd = _acquire_pid_lock()

    # Never start an installed instance without a way to sign in. A fresh one
    # without a super agent is left to the web wizard, which asks for a password.
    from models.db import db as _db
    if _db.has_super_agent():
        _announce_generated_password(_ensure_admin_password())

    # Import config to get defaults
    try:
        import config

        if port is None:
            port = config.PORT
        if host is None:
            host = config.HOST
        if debug is None:
            debug = config.DEBUG
    except Exception:
        pass

    # Daemon (background) mode: spawn detached subprocess
    if daemon:
        env = os.environ.copy()
        if port is not None:
            env["PORT"] = str(port)
        if host is not None:
            env["HOST"] = host
        if debug is not None:
            env["DEBUG"] = "1" if debug else "0"

        # Create run directory for PID file and logs
        os.makedirs(PID_DIR, exist_ok=True)

        app_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "app.py"
        )
        # Release the lock BEFORE spawning — the child process (app.py) will
        # acquire its own via its single-instance guard. Holding the lock here
        # causes a race: the child's non-blocking lock attempt fails because
        # this process still owns the lock, killing the child immediately.
        release(pid_lock_fd)

        proc = subprocess.Popen(
            [sys.executable, app_path],
            env=env,
            stdout=open(os.path.join(PID_DIR, "server.log"), "a"),
            stderr=subprocess.STDOUT,
            start_new_session=True,  # Detach from terminal
        )

        time.sleep(1)

        if _is_running(proc.pid):
            _write_pid(proc.pid)
            print(f"Server started in background (PID: {proc.pid})")
            print(f"Host: {host}")
            print(f"Port: {port}")
            print(f"URL: http://{host if host != '0.0.0.0' else 'localhost'}:{port}")
            if debug:
                print("Debug mode: ON")
        else:
            print("Failed to start server. Check run/server.log for details.")
            sys.exit(1)
        return

    # Foreground mode (default): run in-process
    env = os.environ.copy()
    if port is not None:
        env["PORT"] = str(port)
    if host is not None:
        env["HOST"] = host
    if debug is not None:
        env["DEBUG"] = "1" if debug else "0"
    os.environ.update(env)

    if debug:
        print("Debug mode: ON")

    # We already hold the single-instance flock (acquired above via
    # _acquire_pid_lock). app.py runs in THIS same process, so tell its
    # module-level guard to skip re-acquiring the lock — a second flock on the
    # same file from the same process would self-conflict and abort startup.
    os.environ["EVONIC_PID_LOCK_HELD"] = "1"
    try:
        from app import app
    except ModuleNotFoundError as e:
        print(f"\nError: Missing required dependency: {e.name}")
        print("Please install dependencies first:")
        print("  pip install -r requirements.txt")
        print("\nPlease run the setup:")
        print("  evonic setup")
        sys.exit(1)

    # Write our PID through the locked descriptor (instead of reopening the
    # file) so the write cannot conflict with the byte-range lock we hold on
    # Windows. The fd stays open for the entire server lifetime — the lock is
    # released automatically by the OS on process exit.
    _write_pid(os.getpid(), pid_lock_fd)

    from cli import ui
    shown_url = f"http://{host if host != '0.0.0.0' else 'localhost'}:{port}"
    print(ui.motd(
        version=_display_version(), status="running", url=shown_url,
        extra=[ui.kv("Host", f"{host}:{port}", 6), ui.dim("Press Ctrl+C to stop")],
        tip=False,
    ))

    app.run(host=host, port=port, debug=debug, use_reloader=False, threaded=True)


def _configured_systemd_service():
    """Return the configured systemd unit, or None when self-managed."""
    import config

    if config.SERVICE_SYSTEM != "systemd":
        return None
    if not config.SYSTEMD_SERVICE_NAME:
        print("Error: SYSTEMD_SERVICE_NAME is required when SERVICE_SYSTEM=systemd")
        return ""
    return config.SYSTEMD_SERVICE_NAME


def _run_systemctl(action, service_name):
    command = ["systemctl", action, service_name]
    try:
        subprocess.run(command, check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"Failed to run {' '.join(command)}: {e}")
        return False
    print(f"Systemd service {service_name} {action} requested.")
    return True


def stop_server():
    """Stop the running server."""
    systemd_service = _configured_systemd_service()
    if systemd_service is not None:
        if systemd_service:
            _run_systemctl("stop", systemd_service)
        return

    pid = _get_pid()

    if pid is None:
        print("No PID file found. Server may not be running.")
        # Clean up stale PID file if exists
        _remove_pid()
        return

    if not _is_running(pid):
        print(f"Process {pid} is not running. Cleaning up stale PID file.")
        _remove_pid()
        return

    # Try graceful shutdown first (SIGTERM)
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"Sending SIGTERM to server (PID: {pid})...")
    except OSError as e:
        print(f"Failed to send SIGTERM: {e}")
        _remove_pid()
        return

    # Wait for process to stop (max 10 seconds)
    for i in range(10):
        time.sleep(1)
        if not _is_running(pid):
            print(f"Server stopped (PID: {pid})")
            _remove_pid()
            return

    # Force kill if still running. SIGKILL is POSIX-only, so on Windows we
    # use `taskkill /F`.
    print("Server didn't stop gracefully. Force-killing...")
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        else:
            os.kill(pid, signal.SIGKILL)
        time.sleep(1)
        print(f"Server killed (PID: {pid})")
    except OSError as e:
        print(f"Failed to force-kill: {e}")

    _remove_pid()




def status_server():
    """Check if the server is running."""
    pid = _get_pid()

    if pid is None:
        print("Server is not running (no PID file)")
        return 1

    if _is_running(pid):
        print(f"Server is running (PID: {pid})")
        # Try to get port from config
        try:
            import config

            print(f"Port: {config.PORT}")
            print(f"URL: http://localhost:{config.PORT}")
        except Exception:
            pass
        return 0
    else:
        print(f"Server is not running (stale PID file for PID {pid})")
        _remove_pid()
        return 1


def restart_server():
    """Restart through systemd or use Evonic's self-managed process path."""
    systemd_service = _configured_systemd_service()
    if systemd_service is not None:
        if systemd_service:
            _run_systemctl("restart", systemd_service)
        return

    print("Stopping server...")
    stop_server()

    # Small delay to ensure ports are freed
    time.sleep(1)

    print("Starting server...")
    start_server(daemon=True)


# ─── Plugin Management ────────────────────────────────────────────────────────


def _get_plugin_manager(load_plugins: bool = True):
    """Lazily create a PluginManager instance.

    Metadata-only commands pass load_plugins=False: it skips executing
    plugin handler modules, whose module-level code can mutate state the
    live server owns (e.g. the kanban scanner schedules).
    """
    from backend.plugin_manager import PluginManager

    return PluginManager(load_plugins=load_plugins)


def plugin_list():
    """List all installed plugins in a table format."""
    pm = _get_plugin_manager(load_plugins=False)
    plugins = pm.list_plugins()

    if not plugins:
        print("No plugins installed.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(p.get("id", "")) for p in plugins), default=2))
    name_width = max(
        len("Name"), max((len(p.get("name", "")) for p in plugins), default=4)
    )
    ver_width = max(
        len("Version"),
        max((len(str(p.get("version", ""))) for p in plugins), default=7),
    )
    status_width = len("Status")
    events_width = len("Events")

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Version':<{ver_width}}  "
        f"{'Status':<{status_width}}  {'Events':>{events_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for p in plugins:
        pid = p.get("id", "")
        pname = p.get("name", pid)
        ver = p.get("version", "-")
        status = "enabled" if p.get("enabled") else "disabled"
        events = p.get("event_count", 0)

        print(
            f"{pid:<{id_width}}  {pname:<{name_width}}  {ver:<{ver_width}}  "
            f"{status:<{status_width}}  {events:>{events_width}}"
        )


def plugin_install(source):
    """Install a plugin from a zip file or directory path."""
    if not source:
        print("Error: source path is required.")
        print("Usage: evonic plugin install <path-to-zip-or-directory>")
        sys.exit(1)

    # Resolve to absolute path
    source = os.path.abspath(source)

    if not os.path.exists(source):
        print(f"Error: path not found: {source}")
        sys.exit(1)

    pm = _get_plugin_manager()

    if source.endswith(".zip") and os.path.isfile(source):
        result = pm.install_plugin(source)
    elif os.path.isdir(source):
        result = pm.install_plugin_from_dir(source)
    else:
        # Try as zip first, then as directory
        if os.path.isfile(source):
            result = pm.install_plugin(source)
        else:
            print(f"Error: source is not a valid file or directory: {source}")
            sys.exit(1)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    plugin_id = result.get("id", "unknown")
    plugin_name = result.get("name", plugin_id)
    version = result.get("version", "?")
    print(f"Plugin installed: {plugin_name} ({plugin_id}) v{version}")


def plugin_uninstall(name):
    """Uninstall a plugin by its ID."""
    if not name:
        print("Error: plugin name is required.")
        print("Usage: evonic plugin uninstall <plugin-id>")
        sys.exit(1)

    pm = _get_plugin_manager()
    result = pm.uninstall_plugin(name)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    print(f"Plugin uninstalled: {name}")


def plugin_enable(plugin_id):
    """Enable a plugin by its ID."""
    if not plugin_id:
        print("Error: plugin-id is required.")
        print("Usage: evonic plugin enable <plugin-id>")
        sys.exit(1)

    pm = _get_plugin_manager()
    result = pm.set_plugin_enabled(plugin_id, enabled=True)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    print(f"Plugin enabled: {plugin_id}")


def plugin_disable(plugin_id):
    """Disable a plugin by its ID."""
    if not plugin_id:
        print("Error: plugin-id is required.")
        print("Usage: evonic plugin disable <plugin-id>")
        sys.exit(1)

    pm = _get_plugin_manager()
    result = pm.set_plugin_enabled(plugin_id, enabled=False)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    print(f"Plugin disabled: {plugin_id}")


def plugin_reload(plugin_id):
    """Reload a plugin by its ID (useful during development)."""
    if not plugin_id:
        print("Error: plugin_id is required")
        return
    
    # Prefer the running server: reloading inside this short-lived CLI process
    # would leave the server's loaded module untouched.
    import requests
    import config
    try:
        resp = requests.post(
            f"{_api_base_url()}/api/plugins/{plugin_id}/reload",
            headers={"Authorization": f"Bearer {config.cli_api_token()}"},
            timeout=30,
        )
    except requests.exceptions.ConnectionError:
        print("Evonic server is not running; reloading in this process only.")
    except Exception as exc:
        print(f"Error contacting server: {exc}")
        return
    else:
        if resp.ok:
            print(f"Plugin reloaded in running server: {plugin_id}")
            return
        try:
            detail = resp.json().get("error", resp.text)
        except Exception:
            detail = resp.text
        print(f"Error: server could not reload plugin ({resp.status_code}): {detail}")
        return

    pm = _get_plugin_manager()
    try:
        pm.reload_plugin(plugin_id)
        print(f"Plugin reloaded: {plugin_id}")
    except Exception as e:
        print(f"Error reloading plugin: {e}")


def plugin_hotreload_enable(plugin_id=None):
    """Enable hot reload for a plugin or globally."""
    from backend.plugin_hot_reload import hot_reload_manager
    
    if plugin_id:
        # Enable for specific plugin
        success = hot_reload_manager.enable_for_plugin(plugin_id)
        if success:
            print(f"Hot reload enabled for plugin: {plugin_id}")
            print("Plugin will automatically reload when files change")
        else:
            print(f"Error: Could not enable hot reload for plugin: {plugin_id}")
    else:
        # Enable globally
        hot_reload_manager.enable_globally()
        print("Hot reload enabled globally")
        print("Use 'plugin hotreload-enable <plugin_id>' to watch specific plugins")


def plugin_hotreload_disable(plugin_id=None):
    """Disable hot reload for a plugin or globally."""
    from backend.plugin_hot_reload import hot_reload_manager
    
    if plugin_id:
        # Disable for specific plugin
        success = hot_reload_manager.disable_for_plugin(plugin_id)
        if success:
            print(f"Hot reload disabled for plugin: {plugin_id}")
        else:
            print(f"Hot reload was not enabled for plugin: {plugin_id}")
    else:
        # Disable globally
        hot_reload_manager.disable_globally()
        print("Hot reload disabled globally")


def plugin_hotreload_status():
    """Show hot reload status."""
    from backend.plugin_hot_reload import hot_reload_manager
    
    status = hot_reload_manager.get_status()
    
    print("\n=== Plugin Hot Reload Status ===")
    print(f"Globally enabled: {status['enabled']}")
    print(f"Active watchers: {status['active_watchers']}")
    
    if status['watched_plugins']:
        print(f"\nWatched plugins ({len(status['watched_plugins'])}):")
        for plugin_id in sorted(status['watched_plugins']):
            print(f"  - {plugin_id}")
    else:
        print("\nNo plugins being watched")
    
    if status['pending_reloads']:
        print(f"\nPending reloads ({len(status['pending_reloads'])}):")
        for plugin_id in status['pending_reloads']:
            print(f"  - {plugin_id}")
    
    print()


def plugin_new():
    """Interactive wizard to scaffold a new plugin project."""
    import re

    PLUGINS_DIR = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "plugins"
    )

    print("")
    print("  \u26a1 Evonic Plugin Scaffolder")
    print("  \u2500" * 28)
    print("")

    name = ""
    while not name.strip():
        name = input("  Plugin name (e.g. My Cool Plugin): ").strip()
    plugin_id = re.sub(r"[^a-z0-9_]", "_", name.lower().replace(" ", "_"))
    plugin_id = re.sub(r"_+", "_", plugin_id).strip("_")
    if not plugin_id:
        plugin_id = "unnamed_plugin"

    print(f"  Plugin ID:  {plugin_id}")
    print("")

    description = (
        input("  Description: ").strip() or f"A simple {name} plugin for Evonic"
    )
    author = input("  Author / contact email: ").strip() or "you@example.com"

    dest = os.path.join(PLUGINS_DIR, plugin_id)
    if os.path.exists(dest):
        print(f"\n  Error: Directory already exists: {dest}")
        sys.exit(1)

    os.makedirs(dest)

    manifest = {
        "id": plugin_id,
        "name": name.strip(),
        "version": "1.0.0",
        "description": description,
        "author": author,
        "enabled": True,
        "events": [],
        "nav_items": [],
    }
    import json

    with open(os.path.join(dest, "plugin.json"), "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")

    handler_py = (
        '"""Handler for the ' + name + ' plugin."""\n\n\n'
        "def on_load(sdk):\n"
        '    """Called when the plugin is loaded. Use sdk.log() for logging."""\n'
        '    sdk.log("' + name + ' plugin loaded (v1.0.0)")\n\n\n'
        "def on_unload(sdk):\n"
        '    """Called when the plugin is unloaded."""\n'
        '    sdk.log("' + name + ' plugin unloaded")\n\n\n'
        "def on_tool_call(tool_name, args, sdk):\n"
        '    """Handle a tool call from an agent.\n\n'
        "    Args:\n"
        "        tool_name: Name of the tool being called.\n"
        "        args: Dictionary of arguments passed to the tool.\n"
        "        sdk: Plugin SDK instance for logging, config access, etc.\n\n"
        "    Returns:\n"
        "        A string response to send back to the agent.\n"
        '    """\n'
        '    sdk.log(f"Tool called: {tool_name} with args={args}")\n'
        '    return f"Executed {tool_name} with {len(args)} argument(s)"\n'
    )
    with open(os.path.join(dest, "handler.py"), "w") as f:
        f.write(handler_py)

    readme = f"""# {name}

**Plugin ID:** `{plugin_id}`
**Version:** 1.0.0
**Author:** {author}

## Description

{description}

## Installation

```bash
evonic plugin install plugins/{plugin_id}
```

## Development

### Structure

```
plugins/{plugin_id}/
\u251c\u2500\u2500 plugin.json      # Plugin manifest
\u251c\u2500\u2500 handler.py       # Event and tool handlers
\u2514\u2500\u2500 README.md        # This file
```

### Adding tools

Add tool definitions to the `tools` key in `plugin.json` and implement
the handler logic in `handler.py`.
"""
    with open(os.path.join(dest, "README.md"), "w") as f:
        f.write(readme.lstrip("\n"))

    with open(os.path.join(dest, ".gitignore"), "w") as f:
        f.write("__pycache__/\n*.pyc\n")

    print(f"\n  \u2705 Plugin scaffold created: plugins/{plugin_id}/")
    print(f"     \u251c\u2500\u2500 plugin.json")
    print(f"     \u251c\u2500\u2500 handler.py")
    print(f"     \u251c\u2500\u2500 README.md")
    print(f"     \u2514\u2500\u2500 .gitignore")
    print("")
    print(f"  Next steps:")
    print(f"    1. cd plugins/{plugin_id}")
    print(f"    2. Edit plugin.json to add tools, events, routes, etc.")
    print(f"    3. Implement handlers in handler.py")
    print(f"    4. Install the plugin: evonic plugin install plugins/{plugin_id}")
    print("")


# ─── Skill Management ──────────────────────────────────────────────────────────

# Built-in/core skills that cannot be removed via CLI. Mirrors the backend's
# CORE_SKILL_IDS (which is the real enforcement point for CLI + API + UI).
from backend.skills_manager import CORE_SKILL_IDS as _SKILL_CORE_IDS


def _get_skills_manager():
    """Lazily create a SkillsManager instance."""
    from backend.skills_manager import SkillsManager

    return SkillsManager()


def skill_list():
    """List all installed skills in a table format."""
    sm = _get_skills_manager()
    skills = sm.list_skills()

    if not skills:
        print("No skills installed.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(s.get("id", "")) for s in skills), default=2))
    name_width = max(
        len("Name"), max((len(s.get("name", "")) for s in skills), default=4)
    )
    ver_width = max(
        len("Version"), max((len(str(s.get("version", ""))) for s in skills), default=7)
    )
    status_width = len("Status")
    tools_width = len("Tools")

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Version':<{ver_width}}  "
        f"{'Status':<{status_width}}  {'Tools':>{tools_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for s in skills:
        sid = s.get("id", "")
        sname = s.get("name", sid)
        ver = s.get("version", "-")
        status = "enabled" if s.get("enabled") else "disabled"
        tools = s.get("tool_count", 0)

        print(
            f"{sid:<{id_width}}  {sname:<{name_width}}  {ver:<{ver_width}}  "
            f"{status:<{status_width}}  {tools:>{tools_width}}"
        )


def skill_add(source):
    """Install a skill from local path, zip file, or GitHub URL."""
    import tempfile

    sm = _get_skills_manager()

    # Check if source is a GitHub URL
    temp_dir = None
    temp_zip = None
    actual_source = source

    if source.startswith(
        ("https://github.com/", "http://github.com/", "git@github.com:")
    ):
        print(f"Cloning from GitHub: {source}")
        temp_dir = tempfile.mkdtemp()

        # Convert GitHub URL to git clone URL
        if source.startswith("git@github.com:"):
            git_url = source.replace("git@github.com:", "git@github.com:")
        elif source.startswith(("https://github.com/", "http://github.com/")):
            git_url = source
        else:
            git_url = source

        # Remove .git suffix if present
        git_url = git_url.removesuffix(".git")

        try:
            result = subprocess.run(
                ["git", "clone", git_url, temp_dir],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                print(f"Error cloning repository: {result.stderr.strip()}")
                sys.exit(1)
        except subprocess.TimeoutExpired:
            print("Error: Git clone timed out after 120 seconds")
            sys.exit(1)
        except FileNotFoundError:
            print("Error: git command not found. Please install git first.")
            sys.exit(1)

        actual_source = temp_dir
    elif source.endswith(".zip"):
        if not os.path.isfile(source):
            print(f"Error: File not found: {source}")
            sys.exit(1)
        actual_source = source
    elif os.path.isdir(source):
        actual_source = source
    else:
        print(f"Error: Invalid source. Must be a local path, .zip file, or GitHub URL.")
        print("Examples:")
        print("  evonic skill add ./my-skill")
        print("  evonic skill add /path/to/skill.zip")
        print("  evonic skill add https://github.com/user/repo")
        sys.exit(1)

    # Install the skill
    try:
        if actual_source.endswith(".zip"):
            result = sm.install_skill(actual_source)
        else:
            result = sm.install_skill_from_dir(actual_source)
    finally:
        # Clean up temp dir if we cloned from GitHub
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    skill_id = result.get("id", "unknown")
    skill_name = result.get("name", skill_id)
    version = result.get("version", "?")
    print(f"Skill installed: {skill_name} ({skill_id}) v{version}")


def skill_get(skill_id):
    """Show details of a specific skill."""
    if not skill_id:
        print("Error: skill_id is required.")
        print("Usage: evonic skill get <skill_id>")
        sys.exit(1)

    sm = _get_skills_manager()
    skill = sm.get_skill(skill_id)

    if skill is None:
        print(f"Error: Skill not found: {skill_id}")
        sys.exit(1)

    print(f"ID:        {skill.get('id', '')}")
    print(f"Name:      {skill.get('name', '')}")
    print(f"Version:   {skill.get('version', '-')}")
    print(f"Status:    {'enabled' if skill.get('enabled') else 'disabled'}")
    print(f"Description: {skill.get('description', 'N/A')}")

    # Tools
    tools = skill.get("tools", [])
    if tools:
        print(f"\nTools ({len(tools)}):")
        for t in tools:
            tname = t.get("name", "")
            tdesc = t.get("description", "")
            print(f"  - {tname}")
            if tdesc:
                print(f"    {tdesc}")

    # Variables
    variables = skill.get("variables", [])
    if variables:
        print(f"\nVariables ({len(variables)}):")
        for v in variables:
            vname = v.get("name", v.get("key", ""))
            vdesc = v.get("description", "")
            vdefault = v.get("default", "")
            print(f"  - {vname}")
            if vdesc:
                print(f"    {vdesc}")
            if vdefault is not None:
                print(f"    Default: {vdefault}")


def skill_rm(skill_id):
    """Uninstall a skill by its ID."""
    if not skill_id:
        print("Error: skill_id is required.")
        print("Usage: evonic skill rm <skill_id>")
        sys.exit(1)

    # Protect core/built-in skills
    if skill_id in _SKILL_CORE_IDS:
        print(f"Error: Cannot remove built-in skill: {skill_id}")
        sys.exit(1)

    sm = _get_skills_manager()
    result = sm.uninstall_skill(skill_id)

    if "error" in result:
        print(f"Error: {result['error']}")
        sys.exit(1)

    print(f"Skill uninstalled: {skill_id}")


def skill_export(skill_id, output=None, verbose=False):
    """Export a skill identified by its ID into a structured zip archive.

    Collects all files under the skill's directory (manifest, tools, source
    code, assets, etc.), excluding build artifacts (``__pycache__``), and
    packages them into a zip file with a ``<skill_id>/`` prefix so the
    archive can be re-installed via ``evonic skill add``.

    Args:
        skill_id: The skill ID to export.
        output: Optional output path for the zip file. Defaults to
                ``./<skill_id>.zip`` in the current working directory.
        verbose: If True, prints every file as it is added to the archive.
    """
    import zipfile

    if not skill_id:
        print("Error: skill_id is required.")
        print("Usage: evonic skill export <skill_id> [-o <path>] [-v]")
        sys.exit(1)

    sm = _get_skills_manager()
    skill = sm.get_skill(skill_id)

    if skill is None:
        print(f"Error: Skill not found: {skill_id}")
        sys.exit(1)

    skill_dir = skill.get("_dir")
    if not skill_dir or not os.path.isdir(skill_dir):
        print(f"Error: Skill directory not found for '{skill_id}'.")
        sys.exit(1)

    # Determine output path
    if output is None:
        output = os.path.join(os.getcwd(), f"{skill_id}.zip")
    elif not os.path.isabs(output):
        output = os.path.join(os.getcwd(), output)

    # Ensure parent directory exists
    output_dir = os.path.dirname(output)
    if output_dir and not os.path.isdir(output_dir):
        print(f"Error: Output directory does not exist: {output_dir}")
        sys.exit(1)

    # Collect all files under the skill directory, excluding __pycache__
    file_paths = []
    for root, dirs, files in os.walk(skill_dir):
        # Skip __pycache__ directories
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for fname in files:
            full_path = os.path.join(root, fname)
            # Preserve relative path inside the archive under skill_id/
            rel_path = os.path.relpath(full_path, skill_dir)
            arcname = f"{skill_id}/{rel_path}"
            file_paths.append((full_path, arcname))

    if not file_paths:
        print(f"Error: No files found in skill directory for '{skill_id}'.")
        sys.exit(1)

    # Create the zip archive
    try:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
            for full_path, arcname in sorted(file_paths, key=lambda x: x[1]):
                zf.write(full_path, arcname)
                if verbose:
                    print(f"  + {arcname}")
    except PermissionError:
        print(f"Error: Permission denied writing to '{output}'.")
        sys.exit(1)
    except OSError as e:
        print(f"Error: Could not create zip file '{output}': {e}")
        sys.exit(1)

    skill_name = skill.get("name", skill_id)
    version = skill.get("version", "?")
    file_count = len(file_paths)
    print(f"Skill exported: {skill_name} ({skill_id}) v{version}")
    print(f"Output: {output}")
    print(f"Files:  {file_count}")
    print()
    print("To re-install:")
    print(f"  evonic skill add {output}")
    print()
    print("To extract manually:")
    print(f"  unzip {output} -d <target-dir>")


# ─── Skillset Management ───────────────────────────────────────────────────────────────


def _get_skillsets():
    """Lazily build the skillset view over the canonical template engine.

    Skillsets are plain agent templates (``agent_templates/``); this view
    reproduces the historical ``backend.skillsets`` surface (list / get /
    resolve / apply) on top of :mod:`backend.agent_templates` so the CLI
    handlers keep their shape.
    """
    from backend import agent_templates

    class _SkillsetView:
        @staticmethod
        def list_skillsets():
            return [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "description": s["description"],
                    "tools_count": s["tool_count"],
                    "skills_count": s["skill_count"],
                }
                for s in agent_templates.list_templates()
                if s["valid"]
            ]

        @staticmethod
        def get_skillset(skill_id):
            try:
                return agent_templates.get_template(skill_id)
            except Exception:
                return None

        @staticmethod
        def resolve_skillset(skill_id):
            template = _SkillsetView.get_skillset(skill_id)
            if template is None:
                return None
            try:
                tools = agent_templates.resolve_template(skill_id)["tools"]
                resolved = tools.get("resolved", list(template.get("tools") or []))
                unresolved = tools.get("missing", [])
            except Exception:
                resolved = list(template.get("tools") or [])
                unresolved = []
            result = dict(template)
            result["resolved_tools"] = resolved
            result["unresolved_tools"] = unresolved
            return result

        @staticmethod
        def apply_skillset(skill_id, agent_data):
            template = _SkillsetView.get_skillset(skill_id)
            if template is None:
                return {"error": f"Skillset '{skill_id}' not found."}
            defaults = template.get("defaults") or {}
            result = {}
            result["system_prompt"] = agent_data.get(
                "system_prompt", template.get("system_prompt") or ""
            )
            model = (
                agent_data.get("model_id")
                or agent_data.get("model")
                or defaults.get("model_id")
                or ""
            )
            result["model"] = model or None
            result["tools"] = agent_data.get("tools", template.get("tools") or [])
            result["skills"] = agent_data.get("skills", template.get("skills") or [])
            result["kb_files"] = agent_data.get(
                "kb_files", template.get("kb_files") or {}
            )
            result["id"] = agent_data.get("id", "")
            result["name"] = agent_data.get("name", template.get("name") or "")
            result["description"] = agent_data.get(
                "description", template.get("description") or ""
            )
            return result

    return _SkillsetView


def skillset_list():
    """List all available skillset templates in a table format."""
    mod = _get_skillsets()
    skillsets = mod.list_skillsets()

    if not skillsets:
        print("No skillset templates available.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(s.get("id", "")) for s in skillsets), default=2))
    name_width = max(
        len("Name"), max((len(s.get("name", "")) for s in skillsets), default=4)
    )
    desc_width = max(
        len("Description"),
        max((len(s.get("description", "")) for s in skillsets), default=11),
    )
    tools_width = len("Tools")
    skills_width = len("Skills")

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Description':<{desc_width}}  "
        f"{'Tools':>{tools_width}}  {'Skills':>{skills_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for s in skillsets:
        sid = s.get("id", "")
        sname = s.get("name", sid)
        desc = s.get("description", "")
        tools = s.get("tools_count", 0)
        skills = s.get("skills_count", 0)

        print(
            f"{sid:<{id_width}}  {sname:<{name_width}}  {desc:<{desc_width}}  "
            f"{tools:>{tools_width}}  {skills:>{skills_width}}"
        )


def skillset_get(skillset_id):
    """Show details of a specific skillset template."""
    if not skillset_id:
        print("Error: skillset_id is required.")
        print("Usage: evonic skillset get <skillset_id>")
        sys.exit(1)

    mod = _get_skillsets()
    skillset = mod.get_skillset(skillset_id)

    if skillset is None:
        print(f"Error: Skillset not found: {skillset_id}")
        sys.exit(1)

    print(f"ID:          {skillset.get('id', '')}")
    print(f"Name:        {skillset.get('name', '')}")
    print(f"Description: {skillset.get('description', 'N/A')}")
    _defaults = skillset.get('defaults') or {}
    print(f"Model:       {_defaults.get('model_id') or '(default)'}")

    # System prompt (truncated)
    sp = skillset.get("system_prompt", "")
    if sp:
        if len(sp) > 200:
            print(f"\nSystem Prompt: {sp[:200]}...")
        else:
            print(f"\nSystem Prompt: {sp}")

    # Tools
    tools = skillset.get("tools", [])
    if tools:
        print(f"\nTools ({len(tools)}):")
        for t in tools:
            print(f"  - {t}")

    # Skills
    skills = skillset.get("skills", [])
    if skills:
        print(f"\nSkills ({len(skills)}):")
        for sk in skills:
            print(f"  - {sk}")

    # KB files
    kb_files = skillset.get("kb_files", {})
    if kb_files:
        print(f"\nKB Files ({len(kb_files)}):")
        for k, v in kb_files.items():
            print(f"  - {k}")


def skillset_apply(skillset_id, agent_id, name=None, description=None, model=None):
    """Create a new agent from a skillset template."""
    if not skillset_id:
        print("Error: skillset_id is required.")
        print("Usage: evonic skillset apply <skillset_id> --agent-id <id>")
        sys.exit(1)

    if not agent_id:
        print("Error: --agent-id is required.")
        print("Usage: evonic skillset apply <skillset_id> --agent-id <id>")
        sys.exit(1)

    mod = _get_skillsets()
    skillset = mod.get_skillset(skillset_id)

    if skillset is None:
        print(f"Error: Skillset not found: {skillset_id}")
        sys.exit(1)

    # Build agent data
    agent_data = {
        "id": agent_id,
    }
    if name:
        agent_data["name"] = name
    if description:
        agent_data["description"] = description
    if model:
        agent_data["model_id"] = model

    # Resolve the skillset to get actual tool IDs
    resolved = mod.resolve_skillset(skillset_id)
    if resolved:
        agent_data["tools"] = resolved.get("resolved_tools", [])

        unresolved = resolved.get("unresolved_tools", [])
        if unresolved:
            print(
                f"Warning: {len(unresolved)} tool(s) not found and will be skipped: {', '.join(unresolved)}"
            )

    # Apply skillset defaults
    merged = mod.apply_skillset(skillset_id, agent_data)

    # Create the agent via platform API
    try:
        import requests

        import config

        base_url = f"http://{getattr(config, 'HOST', 'localhost')}:{getattr(config, 'PORT', 8080)}"

        payload = {
            "id": merged.get("id", ""),
            "name": merged.get("name", ""),
            "description": merged.get("description", ""),
            "system_prompt": merged.get("system_prompt", ""),
        }
        if merged.get("model"):
            payload["model_id"] = merged["model"]

        resp = requests.post(
            f"{base_url}/api/agent/create",
            json=payload,
            timeout=15,
        )

        if resp.status_code == 409:
            print(f"Error: Agent '{agent_id}' already exists.")
            sys.exit(1)
        resp.raise_for_status()

        # Assign tools
        tools = merged.get("tools", [])
        if tools:
            resp2 = requests.post(
                f"{base_url}/api/agent/{agent_id}/tools",
                json={"tool_ids": tools},
                timeout=15,
            )
            if resp2.status_code != 200:
                print(f"Warning: Failed to assign tools: {resp2.text}")

        # Enable skills
        skills = merged.get("skills", [])
        for skill_id in skills:
            resp3 = requests.post(
                f"{base_url}/api/agent/{agent_id}/skill/{skill_id}/enable",
                timeout=15,
            )
            if resp3.status_code != 200:
                print(f"Warning: Failed to enable skill '{skill_id}': {resp3.text}")

        agent_name = merged.get("name", agent_id)
        print(f"Agent created: {agent_name} ({agent_id}) from skillset '{skillset_id}'")

    except requests.exceptions.ConnectionError:
        print("Error: Cannot connect to Evonic server. Is it running?")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


# ─── Agent Management ────────────────────────────────────────────────────────────────


def _get_db():
    """Lazily create a Database instance."""
    from models.db import db

    return db


def agent_list():
    """List all agents in a table format."""
    db = _get_db()
    agents = db.get_agents()

    if not agents:
        print("No agents found.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(a.get("id", "")) for a in agents), default=2))
    name_width = max(
        len("Name"), max((len(a.get("name", "")) for a in agents), default=4)
    )
    status_width = len("Status")
    tools_width = len("Tools")
    channels_width = len("Channels")

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Status':<{status_width}}  "
        f"{'Tools':>{tools_width}}  {'Channels':>{channels_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for a in agents:
        aid = a.get("id", "")
        aname = a.get("name", aid)
        status = "enabled" if a.get("enabled", True) else "disabled"
        tool_count = len(db.get_agent_tools(aid))
        channels = db.get_channels(aid)
        channel_count = len(channels)

        print(
            f"{aid:<{id_width}}  {aname:<{name_width}}  {status:<{status_width}}  "
            f"{tool_count:>{tools_width}}  {channel_count:>{channels_width}}"
        )


def agent_get(agent_id):
    """Show details of a specific agent."""
    if not agent_id:
        print("Error: agent_id is required.")
        print("Usage: evonic agent get <agent_id>")
        sys.exit(1)

    db = _get_db()
    agent = db.get_agent(agent_id)

    if agent is None:
        print(f"Error: Agent not found: {agent_id}")
        sys.exit(1)

    print(f"ID:          {agent.get('id', '')}")
    print(f"Name:        {agent.get('name', '')}")
    print(f"Description: {agent.get('description', 'N/A')}")
    print(f"Status:      {'enabled' if agent.get('enabled', True) else 'disabled'}")
    print(f"Super:       {'yes' if agent.get('is_super', False) else 'no'}")
    model = agent.get("model_id") or "(default)"
    print(f"Model:       {model}")

    # System prompt (truncated)
    sp = agent.get("system_prompt", "")
    if sp:
        if len(sp) > 200:
            print(f"\nSystem Prompt: {sp[:200]}...")
        else:
            print(f"\nSystem Prompt: {sp}")

    # Tools
    tools = db.get_agent_tools(agent_id)
    if tools:
        print(f"\nTools ({len(tools)}):")
        for t in tools:
            print(f"  - {t}")

    # Channels
    channels = db.get_channels(agent_id)
    if channels:
        print(f"\nChannels ({len(channels)}):")
        for c in channels:
            cname = c.get("name", c.get("type", ""))
            print(f"  - {cname}")


def agent_export(agent_id, output=None):
    """Export an agent as portable JSON."""
    from backend.agent_portability import AgentPortabilityError, export_agent

    try:
        payload = export_agent(_get_db(), agent_id, ROOT)
        content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        if output:
            output = os.path.abspath(os.path.expanduser(output))
            parent = os.path.dirname(output)
            if parent and not os.path.isdir(parent):
                raise AgentPortabilityError(f"Output directory does not exist: {parent}.")
            with open(output, "w", encoding="utf-8") as handle:
                handle.write(content)
            print(f"Agent exported: {output}")
        else:
            sys.stdout.write(content)
    except (AgentPortabilityError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def agent_import(source, agent_id=None, name=None, confirm=False):
    """Import an agent from portable JSON in a file or stdin."""
    from backend.agent_portability import AgentPortabilityError, import_agent, preflight_import

    try:
        if source == "-":
            content = sys.stdin.read()
        else:
            with open(os.path.expanduser(source), "r", encoding="utf-8") as handle:
                content = handle.read()
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise AgentPortabilityError(
                f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}."
            ) from exc
        db = _get_db()
        preflight = preflight_import(db, payload)
        warning = preflight["warning"]
        if warning["skills"] or warning["tools"]:
            print("Warning: unavailable dependencies will be skipped: " +
                  ", ".join(warning["skills"] + warning["tools"]))
            if not confirm and input("Continue with import? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Import cancelled.")
                return
        imported_id = import_agent(
            db, payload, ROOT, agent_id=agent_id, name=name, confirm_missing=True
        )
        print(f"Agent imported: {imported_id}")
    except (AgentPortabilityError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def agent_add(agent_id, name, description=None, model=None, skillset=None):
    """Create a new agent, optionally from a skillset template."""
    if not agent_id:
        print("Error: agent_id is required.")
        print(
            "Usage: evonic agent add <id> --name <name> [--description] [--model] [--skillset]"
        )
        sys.exit(1)

    if not name:
        print("Error: --name is required.")
        print("Usage: evonic agent add <id> --name <name>")
        sys.exit(1)

    import re

    agent_id = agent_id.strip().lower()
    if not re.match(r"^[a-z0-9_]+$", agent_id):
        print(
            "Error: Invalid ID. Use only lowercase alphanumeric characters and underscores (snake_case)."
        )
        sys.exit(1)

    db = _get_db()
    if db.get_agent(agent_id):
        print(f"Error: Agent '{agent_id}' already exists.")
        sys.exit(1)

    # Resolve skillset if provided
    resolved_tools = []
    system_prompt = ""
    skills = []

    if skillset:
        ss_mod = _get_skillsets()

        skillset_data = ss_mod.get_skillset(skillset)
        if skillset_data is None:
            print(f"Error: Skillset not found: {skillset}")
            sys.exit(1)

        system_prompt = skillset_data.get("system_prompt", "")
        skills = skillset_data.get("skills", [])

        resolved = ss_mod.resolve_skillset(skillset)
        if resolved:
            resolved_tools = resolved.get("resolved_tools", [])
            unresolved = resolved.get("unresolved_tools", [])
            if unresolved:
                print(
                    f"Warning: {len(unresolved)} tool(s) not found and will be skipped: {', '.join(unresolved)}"
                )

    # Create agent directory and KB
    AGENTS_DIR = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agents"
    )
    agent_dir = os.path.join(AGENTS_DIR, agent_id)
    kb_dir = os.path.join(agent_dir, "kb")
    os.makedirs(kb_dir, exist_ok=True)

    # Create workspace directory at shared/agents/[agent-id]
    workspace_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "shared",
        "agents",
        agent_id,
    )
    os.makedirs(workspace_dir, exist_ok=True)

    # Write system prompt file
    sp_path = os.path.join(agent_dir, "SYSTEM.md")
    with open(sp_path, "w", encoding="utf-8") as f:
        f.write(system_prompt)

    # Create in DB
    try:
        db.create_agent(
            {
                "id": agent_id,
                "name": name,
                "description": description or "",
                "system_prompt": system_prompt,
                "model_id": model or None,
                "workspace": workspace_dir,
            }
        )

        # Assign tools from skillset
        if resolved_tools:
            db.set_agent_tools(agent_id, resolved_tools)

        print(f"Agent created: {name} ({agent_id})")
        if skillset:
            print(f"  Applied skillset: {skillset}")

    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def agent_enable(agent_id):
    """Enable an agent."""
    if not agent_id:
        print("Error: agent_id is required.")
        print("Usage: evonic agent enable <agent_id>")
        sys.exit(1)

    db = _get_db()
    if not db.get_agent(agent_id):
        print(f"Error: Agent not found: {agent_id}")
        sys.exit(1)

    db.update_agent(agent_id, {"enabled": True})
    print(f"Agent enabled: {agent_id}")


def agent_disable(agent_id):
    """Disable an agent."""
    if not agent_id:
        print("Error: agent_id is required.")
        print("Usage: evonic agent disable <agent_id>")
        sys.exit(1)

    db = _get_db()
    agent = db.get_agent(agent_id)

    if not agent:
        print(f"Error: Agent not found: {agent_id}")
        sys.exit(1)

    if agent.get("is_super"):
        print("Error: Super agent cannot be disabled.")
        sys.exit(1)

    db.update_agent(agent_id, {"enabled": False})
    print(f"Agent disabled: {agent_id}")


def agent_remove(agent_id):
    """Remove an agent with interactive confirmation."""
    if not agent_id:
        print("Error: agent_id is required.")
        print("Usage: evonic agent remove <agent_id>")
        sys.exit(1)

    db = _get_db()
    agent = db.get_agent(agent_id)

    if not agent:
        print(f"Error: Agent not found: {agent_id}")
        sys.exit(1)

    if agent.get("is_super"):
        print("Error: Super agent cannot be deleted.")
        sys.exit(1)

    # Show agent details and ask for confirmation
    aname = agent.get("name", agent_id)
    status = "enabled" if agent.get("enabled", True) else "disabled"
    print(f"Agent to remove:")
    print(f"  ID:        {agent_id}")
    print(f"  Name:      {aname}")
    print(f"  Status:    {status}")

    try:
        response = input("Are you sure? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        print("Aborted.")
        sys.exit(1)

    if response not in ("y", "yes"):
        print("Aborted.")
        sys.exit(0)

    try:
        db.delete_agent(agent_id)
        agent_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "agents",
            agent_id,
        )
        if os.path.isdir(agent_dir):
            shutil.rmtree(agent_dir)
        try:
            from models.chat import agent_chat_manager
            agent_chat_manager.drop(agent_id)
        except Exception:
            pass
        print(f"Agent removed: {agent_id}")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


# ─── Model Management ────────────────────────────────────────────────────────────────


def model_list():
    """List all LLM models in a table format."""
    db = _get_db()
    models = db.get_llm_models()

    if not models:
        print("No models configured.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(m.get("id", "")) for m in models), default=2))
    name_width = max(
        len("Name"), max((len(m.get("name", "")) for m in models), default=4)
    )
    provider_width = max(
        len("Provider"),
        max((len(str(m.get("provider", ""))) for m in models), default=8),
    )

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Provider':<{provider_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for m in models:
        mid = m.get("id", "")
        mname = m.get("name", mid)
        provider = m.get("provider", "") or ""

        print(f"{mid:<{id_width}}  {mname:<{name_width}}  {provider:<{provider_width}}")


def model_get(model_id):
    """Show details of a specific model."""
    if not model_id:
        print("Error: model_id is required.")
        print("Usage: evonic model get <model_id>")
        sys.exit(1)

    db = _get_db()
    model = db.get_model_by_id(model_id)

    if model is None:
        print(f"Error: Model not found: {model_id}")
        sys.exit(1)

    print(f"ID:          {model.get('id', '')}")
    print(f"Name:        {model.get('name', '')}")
    print(f"Type:        {model.get('type', '')}")
    print(f"Provider:    {model.get('provider', '')}")
    print(f"Model Name:  {model.get('model_name', '')}")
    print(f"Base URL:    {model.get('base_url', '') or '(default)'}")
    print(
        f"API Key:     {'***' + (model.get('api_key', '') or '')[-6:] if model.get('api_key') else '(none)'}"
    )
    print(f"Max Tokens:  {model.get('max_tokens', 32768)}")
    print(f"Timeout:     {model.get('timeout', 60)}")
    print(f"Temperature: {model.get('temperature', 'N/A')}")
    print(f"Thinking:    {'yes' if model.get('thinking', 0) else 'no'}")
    print(f"Default:     {'yes' if model.get('is_default', 0) else 'no'}")


def model_add(model_id, name, provider, api_key=None, base_url=None):
    """Add a new LLM model."""
    if not model_id:
        print("Error: model_id is required.")
        print(
            "Usage: evonic model add <id> --name <name> --provider <provider> [--api-key] [--base-url]"
        )
        sys.exit(1)

    if not name:
        print("Error: --name is required.")
        print("Usage: evonic model add <id> --name <name> --provider <provider>")
        sys.exit(1)

    if not provider:
        print("Error: --provider is required.")
        print("Usage: evonic model add <id> --name <name> --provider <provider>")
        sys.exit(1)

    db = _get_db()
    if db.get_model_by_id(model_id):
        print(f"Error: Model '{model_id}' already exists.")
        sys.exit(1)

    model_data = {
        "id": model_id,
        "name": name,
        "type": "chat",
        "provider": provider,
        "model_name": model_id,
        "api_key": api_key or "",
        "base_url": base_url or "",
        "is_default": 0,
    }

    try:
        created_id = db.create_model(model_data)
        print(f"Model added: {name} ({created_id})")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def model_rm(model_id):
    """Remove a model with interactive confirmation."""
    if not model_id:
        print("Error: model_id is required.")
        print("Usage: evonic model rm <model_id>")
        sys.exit(1)

    db = _get_db()
    model = db.get_model_by_id(model_id)

    if model is None:
        print(f"Error: Model not found: {model_id}")
        sys.exit(1)

    # Show model details and ask for confirmation
    mname = model.get("name", model_id)
    provider = model.get("provider", "")
    print(f"Model to remove:")
    print(f"  ID:        {model_id}")
    print(f"  Name:      {mname}")
    print(f"  Provider:  {provider}")

    try:
        response = input("Are you sure? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        print("Aborted.")
        sys.exit(1)

    if response not in ("y", "yes"):
        print("Aborted.")
        sys.exit(0)

    try:
        db.delete_model(model_id)
        print(f"Model removed: {model_id}")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


# ─── Workplace Management ─────────────────────────────────────────────────────────────────────────────


def workplace_list():
    """List all workplaces in a table format."""
    db = _get_db()
    workplaces = db.get_workplaces()

    if not workplaces:
        print("No workplaces found.")
        return

    # Column widths
    id_width = max(len("ID"), max((len(w.get("id", "")) for w in workplaces), default=2))
    name_width = max(
        len("Name"), max((len(w.get("name", "")) for w in workplaces), default=4)
    )
    type_width = max(
        len("Type"), max((len(w.get("type", "")) for w in workplaces), default=4)
    )
    status_width = len("Status")

    header = (
        f"{'ID':<{id_width}}  {'Name':<{name_width}}  {'Type':<{type_width}}  "
        f"{'Status':<{status_width}}"
    )
    sep = "-" * len(header)

    print(header)
    print(sep)

    for w in workplaces:
        wid = w.get("id", "")
        wname = w.get("name", wid)
        wtype = w.get("type", "-")
        status = w.get("status", "disconnected")

        print(
            f"{wid:<{id_width}}  {wname:<{name_width}}  {wtype:<{type_width}}  "
            f"{status:<{status_width}}"
        )


def workplace_get(workplace_id):
    """Show details of a specific workplace."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace get <workplace_id>")
        sys.exit(1)

    db = _get_db()
    workplace = db.get_workplace(workplace_id)

    if workplace is None:
        print(f"Error: Workplace not found: {workplace_id}")
        sys.exit(1)

    print(f"ID:         {workplace.get('id', '')}")
    print(f"Name:       {workplace.get('name', '')}")
    print(f"Type:       {workplace.get('type', '')}")
    print(f"Status:     {workplace.get('status', 'disconnected')}")
    print(f"Created:    {workplace.get('created_at', 'N/A')}")
    print(f"Updated:    {workplace.get('updated_at', 'N/A')}")

    last_conn = workplace.get("last_connected_at")
    if last_conn:
        print(f"Last Conn:  {last_conn}")

    error_msg = workplace.get("error_msg")
    if error_msg:
        print(f"Error:      {error_msg}")

    # Config
    config = workplace.get("config")
    if config:
        import json
        try:
            cfg = json.loads(config) if isinstance(config, str) else config
            if cfg:
                print(f"\nConfig:")
                for k, v in cfg.items():
                    print(f"  {k}: {v}")
        except (json.JSONDecodeError, TypeError):
            pass

    # Agents
    agents = db.get_workplace_agents(workplace_id)
    if agents:
        print(f"\nAgents ({len(agents)}):")
        for a in agents:
            aname = a.get("name", a.get("id", ""))
            print(f"  - {aname} ({a.get('id', '')})")
    else:
        print(f"\nAgents: none assigned")

    # Connector (tunnel only)
    if workplace.get("type") == "tunnel":
        connector = db.get_connector_by_workplace(workplace_id)
        if connector:
            print(f"\nConnector:")
            print(f"  Device:     {connector.get('device_name', 'N/A')}")
            print(f"  Platform:   {connector.get('platform', 'N/A')}")
            print(f"  Version:    {connector.get('version', 'N/A')}")
            print(f"  Last Seen:  {connector.get('last_seen_at', 'N/A')}")
            pairing = connector.get("pairing_code")
            if pairing:
                print(f"  Pair Code:  {pairing}")
                print(f"  Expires:    {connector.get('pairing_expires_at', 'N/A')}")
        else:
            print(f"\nConnector: not paired")


def workplace_create(name, workplace_type="local", config_str=None):
    """Create a new workplace."""
    if not name:
        print("Error: --name is required.")
        print("Usage: evonic workplace create --name <name> [--type <type>] [--config <json>]")
        sys.exit(1)

    if workplace_type not in ("local", "remote", "tunnel"):
        print("Error: type must be local, remote, or tunnel.")
        sys.exit(1)

    config = {}
    if config_str:
        import json
        try:
            config = json.loads(config_str)
        except json.JSONDecodeError as e:
            print(f"Error: --config must be valid JSON: {e}")
            sys.exit(1)

    db = _get_db()
    try:
        workplace_id = db.create_workplace({"name": name, "type": workplace_type, "config": config})
        print(f"Workplace created: {name} ({workplace_id})")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_update(workplace_id, name=None, config_str=None):
    """Update a workplace name and/or config."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace update <workplace_id> [--name <name>] [--config <json>]")
        sys.exit(1)

    if not name and not config_str:
        print("Error: At least one of --name or --config is required.")
        sys.exit(1)

    db = _get_db()
    workplace = db.get_workplace(workplace_id)
    if workplace is None:
        print(f"Error: Workplace not found: {workplace_id}")
        sys.exit(1)

    updates = {}
    if name:
        updates["name"] = name.strip()

    if config_str:
        import json
        try:
            config = json.loads(config_str)
        except json.JSONDecodeError as e:
            print(f"Error: --config must be valid JSON: {e}")
            sys.exit(1)
        updates["config"] = config

    try:
        db.update_workplace(workplace_id, updates)
        updated = db.get_workplace(workplace_id)
        print(f"Workplace updated: {updated.get('name', workplace_id)} ({workplace_id})")
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_status(workplace_id):
    """Show connection status for a workplace."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace status <workplace_id>")
        sys.exit(1)

    db = _get_db()
    workplace = db.get_workplace(workplace_id)

    if workplace is None:
        print(f"Error: Workplace not found: {workplace_id}")
        sys.exit(1)

    status = workplace.get("status", "disconnected")
    print(f"Workplace: {workplace.get('name', workplace_id)} ({workplace_id})")
    print(f"Type:      {workplace.get('type', '-')}")
    print(f"Status:    {status}")

    if workplace.get("error_msg"):
        print(f"Error:     {workplace['error_msg']}")

    last_conn = workplace.get("last_connected_at")
    if last_conn:
        print(f"Last Conn: {last_conn}")


def _api_base_url():
    """Build the base URL for the Evonic server API."""
    import config
    return f"http://{getattr(config, 'HOST', 'localhost')}:{getattr(config, 'PORT', 8080)}"


def workplace_delete(workplace_id, force=False):
    """Delete a workplace. Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace delete <workplace_id> [--force]")
        sys.exit(1)

    # Check if workplace exists and has agents via DB first
    db = _get_db()
    workplace = db.get_workplace(workplace_id)
    if workplace is None:
        print(f"Error: Workplace not found: {workplace_id}")
        sys.exit(1)

    agents = db.get_workplace_agents(workplace_id)
    if agents:
        names = ", ".join(a["name"] for a in agents[:3])
        extra = f" and {len(agents) - 3} more" if len(agents) > 3 else ""
        print(f"Error: Workplace is still assigned to agent(s): {names}{extra}.")
        print("Remove the workplace assignment from all agents first.")
        sys.exit(1)

    if not force:
        try:
            response = input(f"Delete workplace '{workplace.get('name', workplace_id)}'? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            print("Aborted.")
            sys.exit(1)
        if response not in ("y", "yes"):
            print("Aborted.")
            sys.exit(0)

    # Delete via API
    try:
        import requests
        base_url = _api_base_url()
        resp = requests.delete(
            f"{base_url}/api/workplaces/{workplace_id}",
            timeout=15,
        )
        resp.raise_for_status()
        print(f"Workplace deleted: {workplace_id}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_pairing_code(workplace_id):
    """Generate a pairing code for a tunnel workplace. Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace pairing-code <workplace_id>")
        sys.exit(1)

    try:
        import requests
        base_url = _api_base_url()
        resp = requests.post(
            f"{base_url}/api/workplaces/{workplace_id}/pairing-code",
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        print(f"Pairing code generated for workplace: {workplace_id}")
        print(f"  Code:      {data.get('code', 'N/A')}")
        print(f"  Expires:   {data.get('expires_at', 'N/A')}")
        print(f"  TTL:       {data.get('ttl_seconds', 'N/A')} seconds")
        print(f"  WS Port:   {data.get('ws_port', 'N/A')}")
        print()
        print(f"Run on the remote machine:")
        print(f"  evonet pair --code {data.get('code', 'N/A')}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_unpair(workplace_id):
    """Unpair the connector from a tunnel workplace. Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace unpair <workplace_id>")
        sys.exit(1)

    try:
        import requests
        base_url = _api_base_url()
        resp = requests.delete(
            f"{base_url}/api/workplaces/{workplace_id}/connector",
            timeout=15,
        )
        resp.raise_for_status()
        print(f"Connector unpaired from workplace: {workplace_id}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_download_binary(workplace_id, platform="linux-amd64", output=None):
    """Download a pre-configured evonet binary for a tunnel workplace. Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace download-binary <workplace_id> [--platform <p>] [--output <file>]")
        sys.exit(1)

    try:
        import requests
        base_url = _api_base_url()
        resp = requests.get(
            f"{base_url}/api/workplaces/{workplace_id}/download-binary",
            params={"platform": platform},
            timeout=60,
            stream=True,
        )
        resp.raise_for_status()

        # Determine output filename
        if not output:
            ext = ".exe" if platform == "windows-amd64" else ""
            output = f"evonet-{platform}{ext}"

        total_size = int(resp.headers.get("Content-Length", 0))
        downloaded = 0

        with open(output, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
                downloaded += len(chunk)
                if total_size:
                    pct = int(downloaded / total_size * 100)
                    print(f"\r  Downloading... {pct}%", end="", flush=True)

        print()  # newline after progress
        print(f"Binary downloaded: {output}")
        print(f"Size: {downloaded:,} bytes")

        # Make executable on non-Windows
        if platform != "windows-amd64":
            import stat
            os.chmod(output, os.stat(output).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
            print(f"Made executable: {output}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_connect(workplace_id):
    """Connect a workplace (remote or tunnel). Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace connect <workplace_id>")
        sys.exit(1)

    try:
        import requests
        base_url = _api_base_url()
        resp = requests.post(
            f"{base_url}/api/workplaces/{workplace_id}/connect",
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        print(f"Workplace connected: {workplace_id}")
        if data.get("message"):
            print(f"  {data['message']}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def workplace_disconnect(workplace_id):
    """Disconnect a workplace. Requires server to be running."""
    if not workplace_id:
        print("Error: workplace_id is required.")
        print("Usage: evonic workplace disconnect <workplace_id>")
        sys.exit(1)

    try:
        import requests
        base_url = _api_base_url()
        resp = requests.post(
            f"{base_url}/api/workplaces/{workplace_id}/disconnect",
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        print(f"Workplace disconnected: {workplace_id}")
        if data.get("message"):
            print(f"  {data['message']}")
    except requests.exceptions.ConnectionError:
        print("Error: Evonic server is not running. Start it with: evonic start")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


def setup_command(non_interactive=False):
    """First-time setup wizard: configure LLM provider and create super agent."""
    import getpass

    from models.db import db

    # If already set up, run doctor --fix to keep things healthy
    if db.has_super_agent():
        print("Super agent already exists — running doctor --fix to ensure everything is healthy.\n")
        doctor_command(fix=True)
        return

    import logging
    # Importing the runtime starts workers and sweepers; their INFO lines are
    # noise in the middle of the wizard. Warnings and errors still show.
    logging.disable(logging.INFO)

    from cli import ui

    print()
    print(ui.card([
        ui.dim("Configure your first super agent and default LLM provider."),
        ui.dim("Press Enter to accept the value in (parentheses)."),
    ], title="Evonic setup", min_width=56))
    print()

    # Rebind stdin to /dev/tty for interactive input when called via wrapper
    try:
        sys.stdin = open("/dev/tty", "r")
    except OSError:
        pass

    # --- Provider selection ---
    from backend.setup import PROVIDER_DEFAULTS

    providers = list(PROVIDER_DEFAULTS.keys())
    print(f"  {ui.bold('LLM provider')}")
    _label_w = max(len(PROVIDER_DEFAULTS[p]["label"]) for p in providers)
    for i, p in enumerate(providers, 1):
        cfg = PROVIDER_DEFAULTS[p]
        mark = ui.accent(f"{i:>2}")
        print(f"   {mark}  {cfg['label'].ljust(_label_w)}  {ui.dim(cfg['description'])}")

    if non_interactive:
        provider = "openrouter"
        print(f"\n  [non-interactive] Using default provider: {provider}")
    else:
        try:
            choice = input(f"\n  › Provider [1-{len(providers)}] (1): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Setup aborted.")
            return
        try:
            idx = int(choice) - 1 if choice else 0
            if idx < 0 or idx >= len(providers):
                print(f"  Invalid choice, using default (1. {PROVIDER_DEFAULTS[providers[0]]['label']})")
                idx = 0
        except ValueError:
            idx = 0
        provider = providers[idx]

    provider_cfg = PROVIDER_DEFAULTS[provider]
    print(f"  {ui.ok('✓')} {provider_cfg['label']}\n")

    # --- API key ---
    api_key = ""
    if provider_cfg["api_key_required"]:
        if non_interactive:
            print("  [non-interactive] Skipping API key — you can set it later in .env")
        else:
            try:
                api_key = getpass.getpass(
                    f"  › {provider_cfg['label']} API key (optional, Enter to add later): "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                print("\n  Setup aborted.")
                return

    # --- Model name ---
    default_model = provider_cfg["placeholder_model"]
    if non_interactive:
        model_name = default_model
        print(f"  [non-interactive] Using default model: {model_name}")
    else:
        try:
            inp = input(f"  › Model ({default_model}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Setup aborted.")
            return
        model_name = inp if inp else default_model

    # --- Agent name ---
    from backend.setup import DEFAULT_SUPER_AGENT_NAME

    if non_interactive:
        agent_name = DEFAULT_SUPER_AGENT_NAME
        print(f"  [non-interactive] Using default agent name: {agent_name}")
    else:
        try:
            agent_name = input(f"  › Agent name ({DEFAULT_SUPER_AGENT_NAME}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Setup aborted.")
            return
        agent_name = agent_name or DEFAULT_SUPER_AGENT_NAME

    # --- Language ---
    if non_interactive:
        language = "english"
    else:
        try:
            lang = input("  › Language [english/indonesian/adaptive] (english): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  Setup aborted.")
            return
        language = lang if lang in ("english", "indonesian", "adaptive") else "english"

    # --- Timezone ---
    from backend.setup import validate_timezone
    timezone_name = "Asia/Jakarta"
    if non_interactive:
        print(f"  [non-interactive] Using default timezone: {timezone_name}")
    else:
        while True:
            try:
                tz = input(f"  › Timezone ({timezone_name}): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n  Setup aborted.")
                return
            tz = tz if tz else timezone_name
            try:
                timezone_name = validate_timezone(tz)
                break
            except ValueError:
                print(f"  Invalid timezone: {tz} \u2014 must be a valid IANA name (e.g. Asia/Jakarta, Europe/London)")

    # --- Admin password ---
    # Always ends with a password the user knows: typed here, or generated and
    # shown after setup when the field is left empty.
    password = ""
    if non_interactive:
        print("  [non-interactive] No admin password given — one will be generated")
    else:
        print(f"  {ui.dim('Admin password: min 6 characters, leave empty to auto-generate')}")
        while True:
            try:
                pw1 = getpass.getpass("  › Password: ")
                if not pw1:
                    break
                if len(pw1) < 6:
                    print("  Password must be at least 6 characters — try again.")
                    continue
                pw2 = getpass.getpass("  › Confirm: ")
            except (EOFError, KeyboardInterrupt):
                print("\n  Setup aborted.")
                return
            if pw1 != pw2:
                print("  Passwords do not match — try again.")
                continue
            password = pw1
            break

    # --- Confirm ---
    print()
    print(ui.card([
        ui.kv("Provider", provider_cfg["label"]),
        ui.kv("Model", model_name),
        ui.kv("Agent", agent_name),
        ui.kv("Language", language),
        ui.kv("Timezone", timezone_name),
        ui.kv("Password", "(set)" if password else ui.dim("(auto-generated)")),
    ], title="Summary", min_width=56))
    print()

    if not non_interactive:
        try:
            confirm = input("  › Proceed? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  Setup aborted.")
            return
        if confirm in ("n", "no"):
            print("  Setup cancelled.")
            return

    # --- Execute setup ---
    from backend.setup import run_setup

    result = run_setup(
        provider=provider,
        model_name=model_name,
        base_url="",
        api_key=api_key,
        agent_name=agent_name,
        agent_id="",
        description="Evonic Super Agent",
        language=language,
        sandbox_enabled=False,
        password=password,
        timezone_name=timezone_name,
    )

    if "error" in result:
        print(f"\n  Error: {result['error']}")
        sys.exit(1)

    # --- Memory engine (evomem) ---
    # Offered interactively only (default yes). Headless/scripted runs
    # (--non-interactive) skip the prompt; install.sh provisions evomem directly
    # via `python -m backend.evomem_provision`. ensure_evomem() is idempotent, so
    # the prompt is safe even when the installer already fetched the binary.
    from backend.evomem_provision import default_binary_path
    _evomem_bin = default_binary_path()
    if os.path.isfile(_evomem_bin) and os.access(_evomem_bin, os.X_OK):
        if not os.environ.get("EVONIC_INSTALLER"):
            _info(f"evomem memory engine ready ({ui.home_short(_evomem_bin)})")
    elif not non_interactive:
        try:
            reply = input("\n  Install evomem memory engine? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            reply = ""
        if reply not in ("n", "no"):
            print("  Installing evomem memory engine...")
            from backend.evomem_provision import ensure_evomem
            ev = ensure_evomem()
            if ev["ok"]:
                _ok(ev["msg"]) if ev["installed"] else _info(ev["msg"])
            else:
                _warn(ev["msg"])
                _info("Run 'evonic evomem install' to retry.")

    generated_password = _ensure_admin_password()
    # install.sh sets EVONIC_INSTALLER and shows the password and next steps in
    # its own closing card, so the wizard stays quiet about them there.
    from_installer = bool(os.environ.get("EVONIC_INSTALLER"))
    if not from_installer:
        _announce_generated_password(generated_password)

    print(f"  {ui.ok('✓')} {ui.bold('Setup complete')} {ui.dim('· super agent')} {result['agent_id']}")
    if not from_installer:
        print(f"  {ui.dim('Run')} {ui.accent('evonic start -d')} {ui.dim('to start the platform.')}")
    print()


def pass_setup():
    """Set or change the admin password used for web dashboard authentication."""
    import getpass

    from werkzeug.security import check_password_hash, generate_password_hash

    env_path = os.path.join(ROOT, ".env")

    try:
        import config

        current_hash = config.ADMIN_PASSWORD_HASH
    except Exception:
        current_hash = os.getenv("ADMIN_PASSWORD_HASH", "")

    if not current_hash:
        print("No admin password is set. Create a new password.")
        pw1 = getpass.getpass("New password: ")
        if not pw1:
            print("Error: Password cannot be empty.")
            sys.exit(1)
        if len(pw1) < 6:
            print("Error: Password must be at least 6 characters.")
            sys.exit(1)
        pw2 = getpass.getpass("Confirm password: ")
        if pw1 != pw2:
            print("Error: Passwords do not match.")
            sys.exit(1)
        new_hash = generate_password_hash(pw1, method="pbkdf2:sha256")
        _update_env_var(env_path, "ADMIN_PASSWORD_HASH", new_hash)
        _clear_generated_password()
        print("Password set successfully.")
        _warn_password_needs_restart()
    else:
        print("Admin password is already configured.")
        # Rebind stdin to /dev/tty so input() works when called via
        # the evonic wrapper script (which pipes code through a heredoc).
        try:
            sys.stdin = open("/dev/tty", "r")
        except OSError:
            pass
        try:
            choice = input("Change password? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if choice not in ("y", "yes"):
            print("No changes made.")
            return

        old_pw = getpass.getpass("Current password: ")
        if not check_password_hash(current_hash, old_pw):
            print("Error: Incorrect password.")
            sys.exit(1)

        pw1 = getpass.getpass("New password: ")
        if not pw1:
            print("Error: Password cannot be empty.")
            sys.exit(1)
        if len(pw1) < 6:
            print("Error: Password must be at least 6 characters.")
            sys.exit(1)
        pw2 = getpass.getpass("Confirm password: ")
        if pw1 != pw2:
            print("Error: Passwords do not match.")
            sys.exit(1)

        new_hash = generate_password_hash(pw1, method="pbkdf2:sha256")
        _update_env_var(env_path, "ADMIN_PASSWORD_HASH", new_hash)
        _clear_generated_password()
        print("Password changed successfully.")
        _warn_password_needs_restart()


def _clear_generated_password():
    from backend.setup import clear_initial_admin_password
    clear_initial_admin_password()


def _warn_password_needs_restart():
    """Tell the operator when the new password becomes effective.

    A running server re-reads ADMIN_PASSWORD_HASH from .env at sign-in, so no
    restart is needed.
    """
    pid = _get_pid()
    if pid is not None and _is_running(pid):
        print(f"\nThe server is running (PID {pid}); the new password applies at the next sign-in.")
    else:
        print("\nThe next server start will use the new password.")


def _update_env_var(env_path, key, value):
    """Update or add an environment variable in a .env file.

    Delegates to backend.setup._update_env_var which uses atomic
    write (write-to-temp-then-rename) to prevent partial .env writes.
    """
    from backend.setup import _update_env_var as _impl
    _impl(env_path, key, value)


# ─── Update / Self-Update ──────────────────────────────────────────────────────


def update_server(
    check_only=False, force=False, tag=None, rollback_flag=False, nightly=False
):
    """
    Update evonic to the latest release tag via the shared apply pipeline
    (reset → reinstall deps → doctor --fix → smoke test → auto-rollback on
    failure), so the CLI and the web updater behave identically.

    In the flat-repo architecture, the project root IS the live directory.

    Modes:
    - check_only: fetch and report current version vs latest tag
    - default: update to the latest vX.Y.Z tag GREATER than the current version
    - tag=X: update to a specific tag
    - nightly: track origin/main instead of release tags
    - rollback_flag: restore the previously recorded commit
    """
    import re

    def _git(args):
        """Run a git command in the project root."""
        proc = subprocess.run(
            ["git"] + args,
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def _parse_semver(s):
        m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", (s or "").strip())
        return tuple(int(x) for x in m.groups()) if m else None

    def _vstr(ver):
        return "v%d.%d.%d" % ver if ver else "unknown"

    def _current_version():
        """Current version from the VERSION file, falling back to git describe."""
        try:
            with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
                ver = _parse_semver(f.read())
                if ver:
                    return ver
        except Exception:
            pass
        rc, out, _ = _git(["describe", "--tags", "--abbrev=0"])
        return _parse_semver(out) if rc == 0 else None

    def _latest_tag():
        """Highest vX.Y.Z tag known to git, as (name, version_tuple)."""
        rc, out, _ = _git(["tag", "-l", "--sort=-v:refname"])
        if rc != 0:
            return None, None
        for line in out.splitlines():
            ver = _parse_semver(line)
            if ver:
                return line.strip(), ver
        return None, None

    # Rollback to the previous version. Reuses the shared rollback core so the
    # CLI and the web UI restore the same recorded commit and repair identically.
    if rollback_flag:
        print("Rolling back to the previous version...")
        from backend import update_manager
        result = update_manager.apply_rollback()
        if "error" in result:
            print(result["error"])
            sys.exit(1)
        print(f"Rollback complete — now at {result['target'][:8]}.")
        return

    # Nightly channel: track origin/main instead of release tags.
    if nightly:
        print("Fetching origin/main (nightly)...")
        rc, _, err = _git(["fetch", "origin", "main", "--tags"])
        if rc != 0:
            print(f"Git fetch failed: {err}")
            sys.exit(1)
        if check_only:
            rc, cur, _ = _git(["rev-parse", "--short", "HEAD"])
            rc2, rem, _ = _git(["rev-parse", "--short", "origin/main"])
            print(f"Current     : {cur if rc == 0 else 'unknown'}")
            print(f"origin/main : {rem if rc2 == 0 else 'unknown'}")
            return
        print("Applying update (origin/main)...")
        from backend import update_manager
        result = update_manager.apply_update("origin/main")
        if "error" in result:
            print(result["error"])
            sys.exit(1)
        print("Update complete.")
        return

    # Release channel: update to a release tag (vX.Y.Z).
    # --force so a locally-diverged release tag ("would clobber existing tag")
    # is re-synced to the remote rather than aborting the update.
    print("Fetching tags from origin...")
    rc, _, err = _git(["fetch", "--tags", "--force", "origin"])
    if rc != 0:
        print(f"Git fetch failed: {err}")
        sys.exit(1)

    current = _current_version()

    if tag:
        target_name = tag if tag.startswith("v") else "v" + tag
        target_ver = _parse_semver(target_name)
        if not target_ver:
            print(f"Invalid tag '{tag}'. Expected format vX.Y.Z (e.g. v0.8.0).")
            sys.exit(1)
    else:
        target_name, target_ver = _latest_tag()
        if not target_name:
            print("No release tags (vX.Y.Z) found on origin.")
            sys.exit(1)

    print(f"Current    : {_vstr(current)}")
    print(f"Latest tag : {target_name}")

    is_newer = bool(target_ver and current and target_ver > current)

    if check_only:
        if is_newer:
            print(f"Update available: {_vstr(current)} -> {target_name}")
        else:
            print("Already up to date.")
        return

    # The default (latest) path only proceeds when the tag is strictly newer
    # than the current version. An explicit --tag bypasses this (allows pinning).
    if not tag and not is_newer:
        print(f"Already up to date (current {_vstr(current)}, latest {target_name}).")
        return

    print(f"Updating to {target_name}...")
    from backend import update_manager
    result = update_manager.apply_update(target_name)
    if "error" in result:
        print(result["error"])
        print("Resolve local changes/conflicts, then re-run `evonic update`.")
        sys.exit(1)

    print(f"Update complete — now at {target_name}.")


# ═══════════════════════════════════════════════════════════════════
# Doctor — system diagnostics
# ═══════════════════════════════════════════════════════════════════

# ANSI helpers
_G = "\033[32m"  # green
_R = "\033[31m"  # red
_Y = "\033[33m"  # yellow
_B = "\033[34m"  # blue
_C = "\033[36m"  # cyan
_W = "\033[37m"  # white (bright)
_BOLD = "\033[1m"
_DIM = "\033[2m"
_RESET = "\033[0m"

_PASS = f"{_G}✓{_RESET}"
_FAIL = f"{_R}✗{_RESET}"
_WARN = f"{_Y}⚠{_RESET}"
_INFO = f"{_B}ℹ{_RESET}"
_DOCTOR_ACTIVE = False
_DOCTOR_VERBOSE = False
_doctor_section = None  # {"title", "lines": [(kind, msg)], "printed"} while a doctor section is being collected
_DOCTOR_WIDTH = 72
_KIND_ICON = {"pass": _PASS, "fail": _FAIL, "warn": _WARN, "info": _INFO}


def _split_title(title):
    """'10b. Foo Check' -> ('10b', 'Foo Check'); titles without a number keep an empty one."""
    num, dot, rest = title.partition(". ")
    if dot and num[:1].isdigit() and len(num) <= 4:
        return num, rest
    return "", title


def _flush_section(partial=False):
    """Print the section collected so far. Collapsed to one line when everything passed; warnings and failures
    are listed under it (everything with --verbose). ``partial`` is for callers about to print raw output
    (docker build, install scripts) that must come after the section header."""
    global _doctor_section
    sec = _doctor_section
    if sec is None:
        return
    lines = sec["lines"]
    counts = {k: sum(1 for kind, _ in lines if kind == k) for k in ("pass", "warn", "fail")}
    shown = [(k, m) for k, m in lines if _DOCTOR_VERBOSE or k in ("warn", "fail")]
    if not sec["printed"]:
        num, name = _split_title(sec["title"])
        label = f"{_DIM}{num:>3}{_RESET}  {name}" if num else f"     {name}"
        pad = " " * max(1, 54 - len(name))
        if partial:
            print(f"\n  {_DIM}▸{_RESET}  {label}")
        else:
            if counts["fail"]:
                icon = _FAIL
            elif counts["warn"]:
                icon = _WARN
            elif counts["pass"]:
                icon = _PASS
            else:
                icon = f"{_DIM}–{_RESET}"
            parts = []
            if counts["pass"]:
                parts.append(f"{_G}{counts['pass']} ok{_RESET}")
            if counts["warn"]:
                parts.append(f"{_Y}{counts['warn']} warn{_RESET}")
            if counts["fail"]:
                parts.append(f"{_R}{counts['fail']} fail{_RESET}")
            summary = f"{_DIM} · {_RESET}".join(parts) if parts else f"{_DIM}skipped{_RESET}"
            print(f"  {icon}  {label}{pad}{summary}")
        sec["printed"] = True
    for kind, msg in shown:
        print(f"       {_KIND_ICON[kind]}  {msg}" if msg else f"       {_KIND_ICON[kind]}")
    sec["lines"] = []
    if not partial:
        _doctor_section = None


def _section(title):
    global _doctor_section
    if not _DOCTOR_ACTIVE:
        print(f"\n{_BOLD}{_C}══ {title} ══{_RESET}")
        return
    _flush_section()
    _doctor_section = {"title": title, "lines": [], "printed": False}


def _emit(kind, msg):
    if _DOCTOR_ACTIVE and _doctor_section is not None:
        _doctor_section["lines"].append((kind, msg))
    else:
        print(f"  {_KIND_ICON[kind]}  {msg}" if msg else f"  {_KIND_ICON[kind]}")


def _ok(msg=""):
    _emit("pass", msg)
    return "pass"


def _fail(msg=""):
    _emit("fail", msg)
    return "fail"


def _warn(msg=""):
    _emit("warn", msg)
    return "warn"


def _info(msg):
    _emit("info", msg)


def evomem_install(force=False):
    """Download and install the evomem memory-engine binary (latest release)."""
    from backend.evomem_provision import ensure_evomem
    result = ensure_evomem(force=force)
    if result["ok"]:
        _ok(result["msg"]) if result["installed"] else _info(result["msg"])
    else:
        _warn(result["msg"])
    return 0 if result["ok"] else 1


def doctor_command(quick=False, fix=False, with_llm_provider=False, verbose=False):
    """Run comprehensive system health diagnostics."""
    import importlib
    import json
    import platform

    global _DOCTOR_ACTIVE, _DOCTOR_VERBOSE, _doctor_section
    _DOCTOR_ACTIVE, _DOCTOR_VERBOSE, _doctor_section = True, verbose, None

    title = "Evonic Doctor (fix mode)" if fix else "Evonic Doctor"
    print(f"\n  🩺  {_BOLD}{_C}{title}{_RESET}")
    print(f"      {_DIM}System diagnostics & health check{_RESET}")

    results = []
    fixes_applied = []

    # ── 1. Environment Check ──────────────────────────────────
    _section("1. Environment Check")

    # Python version
    py_ver = platform.python_version()
    major, minor, *_ = py_ver.split(".")
    if int(major) >= 3 and int(minor) >= 9:
        results.append(_ok(f"Python {py_ver}"))
    else:
        results.append(_warn(f"Python {py_ver} — 3.9+ recommended"))

    # OS info
    os_info = f"{platform.system()} {platform.release()} ({platform.machine()})"
    _info(f"OS: {os_info}")

    # Key environment variables
    important_vars = [
        "PORT",
        "HOST",
        "SECRET_KEY",
        "DEBUG",
        "ADMIN_PASSWORD_HASH",
    ]
    for var in important_vars:
        val = os.getenv(var)
        if val is None:
            results.append(_warn(f"Env {var} not set"))
        else:
            masked = (
                "***"
                if var in ("SECRET_KEY", "ADMIN_PASSWORD_HASH") and len(val) > 4
                else val
            )
            _info(f"  {var}={masked}")

    # Dependencies check
    try:
        import flask

        flask_ver = getattr(flask, "__version__", "?")
        _info(f"  flask=={flask_ver}")
    except ImportError:
        results.append(_fail("flask not installed"))

    try:
        import requests

        requests_ver = getattr(requests, "__version__", "?")
        _info(f"  requests=={requests_ver}")
    except ImportError:
        results.append(_fail("requests not installed"))

    try:
        import anthropic

        anthro_ver = getattr(anthropic, "__version__", "?")
        _info(f"  anthropic=={anthro_ver}")
    except ImportError:
        _info("  anthropic (optional, not installed)")

    # DB driver check
    try:
        import sqlite3

        results.append(_ok("sqlite3 available"))
    except ImportError:
        results.append(_fail("sqlite3 not available"))

    # ── 2. Configuration Check ────────────────────────────────
    _section("2. Configuration Check")

    config_files = {
        ".env": "Environment variables",
        "config.py": "App configuration",
    }

    for fname, desc in config_files.items():
        fpath = os.path.join(ROOT, fname)
        if os.path.isfile(fpath):
            _info(f"  {fname} — {desc} (found)")
            if fname == ".env":
                try:
                    with open(fpath) as f:
                        lines = [
                            l.strip() for l in f if l.strip() and not l.startswith("#")
                        ]
                    if lines:
                        results.append(_ok(f"{fname} ({len(lines)} vars)"))
                    else:
                        results.append(_warn(f"{fname} is empty"))
                except Exception as e:
                    results.append(_fail(f"Cannot read {fname}: {e}"))
        else:
            results.append(_warn(f"{fname} not found — {desc}"))

    # Config.py integrity check
    try:
        import config

        required_attrs = ["BASE_DIR", "DB_PATH", "PORT", "HOST", "SECRET_KEY"]
        missing = [a for a in required_attrs if not hasattr(config, a)]
        if missing:
            results.append(_warn(f"config.py missing: {', '.join(missing)}"))
        else:
            results.append(_ok("config.py valid"))
    except Exception as e:
        results.append(_fail(f"config.py error: {e}"))

    # .env valid UTF-8
    env_path = os.path.join(ROOT, ".env")
    if os.path.isfile(env_path):
        try:
            with open(env_path, encoding="utf-8") as f:
                f.read()
            results.append(_ok(".env readable (UTF-8)"))
        except UnicodeDecodeError:
            results.append(_fail(".env encoding error — not valid UTF-8"))
        except Exception as e:
            results.append(_fail(f".env read error: {e}"))

    # ── 3. Connection Check ───────────────────────────────────
    _section("3. Connection Check")

    # Database
    try:
        from models.db import db

        db_path = getattr(db, "db_path", config.DB_PATH)
        if os.path.isfile(db_path):
            try:
                with db._connect() as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
                results.append(_ok(f"Database ({db_path})"))
            except Exception as e:
                results.append(_fail(f"Database query failed: {e}"))
        else:
            results.append(_warn(f"Database file not found: {db_path}"))
    except Exception as e:
        results.append(_fail(f"Database init failed: {e}"))

    # Redis (check if configured)
    redis_url = os.getenv("REDIS_URL", "")
    if redis_url:
        try:
            import redis

            r = redis.from_url(redis_url)
            r.ping()
            results.append(_ok(f"Redis ({redis_url})"))
        except ImportError:
            results.append(_warn("Redis configured but redis-py not installed"))
        except Exception as e:
            results.append(_fail(f"Redis error: {e}"))
    else:
        _info("  Redis not configured (ok if not needed)")

    # External internet connectivity
    try:
        r = requests.get("https://httpbin.org/status/200", timeout=5)
        if r.status_code == 200:
            results.append(_ok("Internet connectivity"))
        else:
            results.append(_warn(f"Internet check HTTP {r.status_code}"))
    except requests.exceptions.Timeout:
        results.append(_warn("Internet check timed out"))
    except Exception as e:
        results.append(_warn(f"Internet check failed: {e}"))

    # ── 4. Service Check ──────────────────────────────────────
    _section("4. Service Check")

    pid = _get_pid()
    if pid and _is_running(pid):
        results.append(_ok(f"Server running (PID {pid})"))

        import config

        port = getattr(config, "PORT", 8080)
        _info(f"  Port: {port}")

        # Try health endpoint
        try:
            hr = requests.get(f"http://localhost:{port}/api/health", timeout=5)
            if hr.status_code == 200:
                results.append(_ok("Health endpoint OK"))
            else:
                results.append(_warn(f"Health endpoint HTTP {hr.status_code}"))
        except Exception:
            # Try Flisk health route
            try:
                hr = requests.get(f"http://localhost:{port}/health", timeout=5)
                if hr.status_code == 200:
                    results.append(_ok("Health endpoint OK"))
                else:
                    results.append(_warn(f"Health endpoint HTTP {hr.status_code}"))
            except Exception:
                results.append(
                    _warn("Health endpoint unreachable (server may be starting)")
                )

        # Port binding check
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(("localhost", port))
            s.close()
            results.append(_ok(f"Port {port} is bound"))
        except Exception:
            results.append(_warn(f"Port {port} check failed"))
    else:
        results.append(_info("Server not running — skipping live checks"))
        _info("  Port binding: not checked")

    # ── 5. File/Folder Check ──────────────────────────────────
    _section("5. File/Folder Check")

    important_dirs = {
        "logs": "Application logs",
        "data": "Persistent data",
        "plugins": "Plugin directory",
        "skills": "Skills directory",
        "agents": "Agent data",
        "templates": "Web templates",
    }

    for dname, desc in important_dirs.items():
        dpath = os.path.join(ROOT, dname)
        if os.path.isdir(dpath):
            readable = os.access(dpath, os.R_OK)
            writable = os.access(dpath, os.W_OK)
            if readable and writable:
                _info(f"  {dname}/ — {desc} (rw)")
            elif readable:
                results.append(_warn(f"{dname}/ — {desc} (read-only)"))
            else:
                results.append(_fail(f"{dname}/ — {desc} (no read access)"))
        else:
            results.append(_warn(f"{dname}/ missing — {desc}"))

    # PID directory (run/)
    pid_dir = os.path.join(ROOT, "run")
    if os.path.isdir(pid_dir):
        _info(f"  run/ — PID files (exists)")
    else:
        _info(f"  run/ — PID files (not created yet)")

    # ── 6. Agent & Skill Health Check ─────────────────────────
    _section("6. Agent & Skill Health Check")

    try:
        from models.db import db

        agents = db.get_agents()
        if not agents:
            results.append(_warn("No agents configured"))
        else:
            enabled = [a for a in agents if a.get("enabled")]
            disabled = [a for a in agents if not a.get("enabled")]
            super_agents = [a for a in agents if a.get("is_super")]

            results.append(
                _ok(
                    f"{len(agents)} agent(s) — {len(enabled)} enabled, {len(disabled)} disabled"
                )
            )

            for a in agents:
                aid = a.get("id", "?")
                aname = a.get("name", aid)
                status = "enabled" if a.get("enabled") else "disabled"
                sicon = _PASS if a.get("enabled") else _WARN
                tools = db.get_agent_tools(aid)
                skills = (
                    db.get_agent_skills(aid) if hasattr(db, "get_agent_skills") else []
                )
                model_id = a.get("model_id") or "none"
                has_model = "✓" if model_id and model_id != "none" else "✗"
                _info(
                    f"    {sicon} {aname} ({aid}) — model:{has_model} tools:{len(tools)} skills:{len(skills)}"
                )

                if not a.get("enabled"):
                    results.append("skip")
                elif not model_id or model_id == "none":
                    results.append(_warn(f"Agent '{aid}' has no model assigned"))
    except Exception as e:
        results.append(_fail(f"Agent check failed: {e}"))

    # Skills check
    try:
        from backend.skills_manager import SkillsManager

        sm = SkillsManager()
        skills = sm.list_skills()
        if not skills:
            results.append(_info("No skills installed"))
        else:
            enabled_skills = [s for s in skills if s.get("enabled")]
            disabled_skills = [s for s in skills if not s.get("enabled")]
            results.append(
                _ok(
                    f"{len(skills)} skill(s) — {len(enabled_skills)} enabled, {len(disabled_skills)} disabled"
                )
            )

            for s in skills:
                sid = s.get("id", "?")
                sname = s.get("name", sid)
                status = "enabled" if s.get("enabled") else "disabled"
                sicon = _PASS if s.get("enabled") else _WARN
                tools = s.get("tool_count", 0)
                _info(f"    {sicon} {sname} ({sid}) — tools:{tools}")

            # Check for corrupted manifests
            skills_dir = os.path.join(ROOT, "skills")
            if os.path.isdir(skills_dir):
                for entry in os.listdir(skills_dir):
                    epath = os.path.join(skills_dir, entry)
                    manifest = os.path.join(epath, "skill.json")
                    if os.path.isdir(epath) and os.path.isfile(manifest):
                        try:
                            with open(manifest) as f:
                                json.load(f)
                        except json.JSONDecodeError:
                            results.append(
                                _fail(f"Corrupted skill manifest: {entry}/skill.json")
                            )
    except Exception as e:
        results.append(_fail(f"Skill check failed: {e}"))


    # ── 6b. Sandbox Availability Check ─────────────────────────────────
    _section("6b. Sandbox Availability Check")

    try:
        from models.db import db
        agents = db.get_agents()
        sandbox_agents = [
            a for a in agents
            if a.get("sandbox_enabled") and a.get("enabled")
        ]

        backend = (os.getenv("SANDBOX_BACKEND", "docker") or "docker").strip().lower()
        runtime_label = {
            "docker": "Docker",
            "podman": "Podman",
            "bwrap": "bubblewrap",
        }.get(backend, backend)

        if not sandbox_agents:
            results.append(_ok(
                f"No agents have sandbox enabled — skipping {runtime_label} check"
            ))
        elif backend == "bwrap":
            if shutil.which("bwrap"):
                results.append(_ok(
                    f"{runtime_label} is available (SANDBOX_BACKEND=bwrap)"
                ))
            else:
                results.append(_warn(
                    f"{runtime_label} is not installed or not in PATH "
                    f"(SANDBOX_BACKEND=bwrap)"
                ))
        else:
            runtime_bin = "podman" if backend == "podman" else "docker"
            runtime_available = False
            try:
                result = subprocess.run(
                    [runtime_bin, "info"],
                    capture_output=True, text=True, timeout=10
                )
                if result.returncode == 0:
                    runtime_available = True
                    results.append(_ok(
                        f"{runtime_label} is available and responsive "
                        f"(SANDBOX_BACKEND={backend})"
                    ))
                    from config import SANDBOX_IMAGE, SANDBOX_PODMAN_IMAGE, BASE_DIR
                    image = SANDBOX_PODMAN_IMAGE if backend == "podman" else SANDBOX_IMAGE
                    image_check = subprocess.run(
                        [runtime_bin, "image", "inspect", image],
                        capture_output=True, text=True, timeout=30
                    )
                    if image_check.returncode == 0:
                        results.append(_ok(f"Sandbox image '{image}' is present"))
                    else:
                        results.append(_warn(
                            f"Sandbox image '{image}' not found — bash/runpy "
                            f"will fail for sandbox-enabled agents"
                        ))
                        if fix:
                            build = subprocess.run(
                                [runtime_bin, "build", "-t", image,
                                 os.path.join(BASE_DIR, "docker", "tools")],
                                capture_output=True, text=True
                            )
                            if build.returncode == 0:
                                fixes_applied.append(f"Built sandbox image '{image}'")
                            else:
                                tail = (build.stderr or build.stdout).strip().splitlines()[-1:]
                                results.append(_fail(
                                    f"{runtime_bin} build failed for '{image}'"
                                    + (f": {tail[0][:160]}" if tail else "")))
                else:
                    results.append(_warn(
                        f"{runtime_label} CLI found but `{runtime_bin} info` returned "
                        f"exit code {result.returncode}"
                    ))
            except FileNotFoundError:
                results.append(_warn(
                    f"{runtime_label} is not installed or not in PATH "
                    f"(SANDBOX_BACKEND={backend})"
                ))
            except subprocess.TimeoutExpired:
                results.append(_warn(
                    f"{runtime_label} daemon timed out — may be unresponsive"
                ))
            except Exception as e:
                results.append(_warn(f"{runtime_label} check failed: {e}"))

            if not runtime_available:
                names = [f"{a.get('name', a.get('id'))} ({a['id']})" for a in sandbox_agents]
                results.append(_warn(
                    f"{runtime_label} unavailable but {len(sandbox_agents)} agent(s) have "
                    f"sandbox enabled: {', '.join(names)}"
                ))
    except Exception as e:
        results.append(_fail(f"Sandbox agent check failed: {e}"))
    # ── 7. LLM Provider Check ────────────────────────────────
    _section("7. LLM Provider Check")

    if quick or not with_llm_provider:
        reason = "--quick mode" if quick else "use --with-llm-provider to enable"
        _info(f"  Skipped ({reason})")
        results.append("skip")
    else:
        try:
            from models.db import db

            models = db.get_llm_models()
            if not models:
                results.append(_warn("No LLM models configured"))
            else:
                tested = 0
                for m in models:
                    mid = m.get("id", "?")
                    mname = m.get("name", mid)
                    base_url = m.get("base_url")
                    provider = m.get("provider", "?")

                    if not base_url:
                        _info(f"  {_WARN} {mname} ({provider}) — no base_url, skipping")
                        continue

                    _info(f"  Testing: {mname} ({provider}) → {base_url}")
                    try:
                        models_url = f"{base_url.rstrip('/')}/models"
                        headers = {"Content-Type": "application/json"}
                        if m.get("api_key"):
                            headers["Authorization"] = f"Bearer {m['api_key']}"

                        resp = requests.get(models_url, headers=headers, timeout=10)
                        if resp.status_code == 200:
                            data = resp.json()
                            available = data.get("data") or data.get("models") or []
                            results.append(_ok(f"  {mname} — {len(available)} models"))
                        elif resp.status_code in (401, 403):
                            results.append(
                                _warn(
                                    f"  {mname} — auth error (HTTP {resp.status_code})"
                                )
                            )
                        else:
                            results.append(
                                _warn(
                                    f"  {mname} — HTTP {resp.status_code}: {resp.text[:100]}"
                                )
                            )
                        tested += 1
                    except requests.exceptions.Timeout:
                        results.append(_fail(f"  {mname} — timed out"))
                    except requests.exceptions.ConnectionError as e:
                        results.append(
                            _fail(f"  {mname} — connection error: {str(e)[:80]}")
                        )
                    except Exception as e:
                        results.append(_fail(f"  {mname} — {str(e)[:80]}"))

                if tested == 0:
                    results.append(_info("  No models with base_url to test"))
        except Exception as e:
            results.append(_fail(f"LLM check failed: {e}"))
    # ── 8. Artifact Tool Consistency Check ───────────────────────────────────
    _section("8. Artifact Tool Consistency Check")

    try:
        from models.db import db

        agents = db.get_agents()
        missing_save = []
        spurious_save = []
        missing_list = []
        spurious_list = []
        missing_fetch = []
        spurious_fetch = []

        for a in agents:
            aid = a.get("id", "?")
            aname = a.get("name", aid)
            artifacts_on = a.get("artifacts_enabled") not in (False, 0, None)
            agent_tools = db.get_agent_tools(aid)
            has_save = "save_artifact" in agent_tools
            has_list = "list_artifacts" in agent_tools
            has_fetch = "fetch_artifact" in agent_tools

            if artifacts_on and not has_save:
                missing_save.append((aid, aname))
            elif not artifacts_on and has_save:
                spurious_save.append((aid, aname))

            if artifacts_on and not has_list:
                missing_list.append((aid, aname))
            elif not artifacts_on and has_list:
                spurious_list.append((aid, aname))

            needs_fetch = a.get('workplace_id') is not None or a.get('sandbox_enabled', 0) == 1
            if artifacts_on and needs_fetch and not has_fetch:
                missing_fetch.append((aid, aname))
            elif artifacts_on and not needs_fetch and has_fetch:
                spurious_fetch.append((aid, aname))
            elif not artifacts_on and has_fetch:
                spurious_fetch.append((aid, aname))

        if missing_save:
            for aid, aname in missing_save:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=1 but "
                    f"missing 'save_artifact' tool assignment"
                ))
            if fix:
                for aid, aname in missing_save:
                    try:
                        db.add_agent_tool(aid, "save_artifact")
                        fixes_applied.append(
                            f"Added 'save_artifact' tool to agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to add save_artifact to '{aid}': {e}"
                        ))
        else:
            results.append(_ok("All artifacts-enabled agents have save_artifact tool"))

        if missing_list:
            for aid, aname in missing_list:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=1 but "
                    f"missing 'list_artifacts' tool assignment"
                ))
            if fix:
                for aid, aname in missing_list:
                    try:
                        db.add_agent_tool(aid, "list_artifacts")
                        fixes_applied.append(
                            f"Added 'list_artifacts' tool to agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to add list_artifacts to '{aid}': {e}"
                        ))
        else:
            results.append(_ok("All artifacts-enabled agents have list_artifacts tool"))

        if missing_fetch:
            for aid, aname in missing_fetch:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=1 but "
                    f"missing 'fetch_artifact' tool assignment"
                ))
            if fix:
                for aid, aname in missing_fetch:
                    try:
                        db.add_agent_tool(aid, "fetch_artifact")
                        fixes_applied.append(
                            f"Added 'fetch_artifact' tool to agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to add fetch_artifact to '{aid}': {e}"
                        ))
        else:
            results.append(_ok("All artifacts-enabled agents have fetch_artifact tool"))

        if spurious_save:
            for aid, aname in spurious_save:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=0 but "
                    f"has 'save_artifact' tool assigned (should be removed)"
                ))
            if fix:
                for aid, aname in spurious_save:
                    try:
                        db.remove_agent_tool(aid, "save_artifact")
                        fixes_applied.append(
                            f"Removed 'save_artifact' tool from agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to remove save_artifact from '{aid}': {e}"
                        ))
        if spurious_list:
            for aid, aname in spurious_list:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=0 but "
                    f"has 'list_artifacts' tool assigned (should be removed)"
                ))
            if fix:
                for aid, aname in spurious_list:
                    try:
                        db.remove_agent_tool(aid, "list_artifacts")
                        fixes_applied.append(
                            f"Removed 'list_artifacts' tool from agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to remove list_artifacts from '{aid}': {e}"
                        ))
        if spurious_fetch:
            for aid, aname in spurious_fetch:
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has artifacts_enabled=0 but "
                    f"has 'fetch_artifact' tool assigned (should be removed)"
                ))
            if fix:
                for aid, aname in spurious_fetch:
                    try:
                        db.remove_agent_tool(aid, "fetch_artifact")
                        fixes_applied.append(
                            f"Removed 'fetch_artifact' tool from agent '{aname}' ({aid})"
                        )
                    except Exception as e:
                        results.append(_fail(
                            f"Failed to remove fetch_artifact from '{aid}': {e}"
                        ))

        all_clear = (not missing_save and not spurious_save and
                     not missing_list and not spurious_list and
                     not missing_fetch and not spurious_fetch)
        if all_clear:
            _info("  All agents have consistent artifact tool assignment (save/list/fetch)")

    except Exception as e:
        results.append(_fail(f"Artifact tool check failed: {e}"))

    # ── 9. Non-Lazy Skill Tool Consistency Check ─────────────────────────────
    _section("9. Non-Lazy Skill Tool Consistency Check")

    try:
        from models.db import db
        from backend.skills_manager import SkillsManager

        agents = db.get_agents()
        sm = SkillsManager()
        any_issues = False

        for a in agents:
            aid = a.get("id", "?")
            aname = a.get("name", aid)
            agent_skills = db.get_agent_skills(aid)

            if not agent_skills:
                continue

            agent_tools = set(db.get_agent_tools(aid))

            for skill_id in agent_skills:
                # Check if skill directory exists (stale skill ID)
                skill_dir = os.path.join(ROOT, "skills", skill_id)
                if not os.path.isdir(skill_dir):
                    continue

                # Load manifest
                manifest_path = os.path.join(skill_dir, "skill.json")
                try:
                    with open(manifest_path) as f:
                        manifest = json.load(f)
                except (json.JSONDecodeError, IOError):
                    results.append(_warn(
                        f"Skill '{skill_id}' manifest is corrupted, skipping tool check"
                    ))
                    continue

                # Skip lazy skills (tools injected on-demand via use_skill())
                if manifest.get("lazy_tools"):
                    continue

                # Skip disabled skills
                if not sm.is_skill_enabled(skill_id):
                    continue

                # Get expected tool defs
                tool_defs = sm.get_skill_tool_defs(skill_id)
                if not tool_defs:
                    continue

                # Build expected tool IDs: skill:<skill_id>:<fn_name>
                expected_tools = set()
                for td in tool_defs:
                    fn_name = td.get("function", {}).get("name", "")
                    if fn_name:
                        expected_tools.add(f"skill:{skill_id}:{fn_name}")

                # Find missing tool assignments
                missing = expected_tools - agent_tools

                if missing:
                    any_issues = True
                    missing_list = sorted(missing)
                    missing_preview = ", ".join(missing_list)
                    results.append(_warn(
                        f"Agent '{aname}' ({aid}) has non-lazy skill '{skill_id}' assigned but\n"
                        f"    missing {len(missing_list)} tool(s): {missing_preview}"
                    ))

                    if fix:
                        for tool_id in missing_list:
                            try:
                                db.add_agent_tool(aid, tool_id)
                                fixes_applied.append(
                                    f"Added tool '{tool_id}' to agent '{aname}' ({aid})"
                                )
                            except Exception as e:
                                results.append(_fail(
                                    f"Failed to add tool '{tool_id}' to agent '{aid}': {e}"
                                ))

        if not any_issues:
            results.append(_ok("All non-lazy skill tools are correctly assigned"))

    except Exception as e:
        results.append(_fail(f"Non-lazy skill tool check failed: {e}"))

    # ── 10. Orphaned Tool Assignment Check ───────────────────────────────────
    _section("10. Orphaned Tool Assignment Check")

    try:
        from models.db import db
        from backend.tools.registry import ToolRegistry, BUILTIN_TOOL_IDS
        from backend.skills_manager import SkillsManager
        from models.schema import LEGACY_TOOL_IDS

        agents = db.get_agents()
        _tr = ToolRegistry()
        _sm = SkillsManager()

        # Build the set of all valid tool IDs
        valid_tool_ids = set(BUILTIN_TOOL_IDS)

        # Built-in factory tools (auto-injected, but may also appear in agent_tools)
        for builtin_id in _tr._builtins:
            # builtin_id is e.g. 'builtin:remember' → function name is 'remember'
            fn_name = builtin_id.split(":", 1)[-1] if ":" in builtin_id else builtin_id
            valid_tool_ids.add(fn_name)

        # Regular tools from tools/*.json
        for td in _tr.get_tool_defs_from_json():
            tid = td.get("id") or td.get("function", {}).get("name")
            if tid:
                valid_tool_ids.add(tid)

        # Skill tools: skill:<skill_id>:<fn_name>
        for skill in _sm.list_skills():
            skill_id = skill.get("id", "")
            if not skill_id:
                continue
            skill_dir = os.path.join(ROOT, "skills", skill_id)
            if not os.path.isdir(skill_dir):
                continue
            for td in _sm.get_skill_tool_defs(skill_id):
                fn_name = td.get("function", {}).get("name", "")
                if fn_name:
                    valid_tool_ids.add(f"skill:{skill_id}:{fn_name}")

        # Agent messaging tools are injected by the runtime but may also be
        # assigned explicitly
        from backend.tools.agent_messaging import get_agent_messaging_tool_defs
        for td in get_agent_messaging_tool_defs():
            fn_name = td.get("function", {}).get("name", "")
            if fn_name:
                valid_tool_ids.add(fn_name)

        # Plugin tools: plugin:<plugin_id>:<fn_name>. Disabled plugins count too,
        # so their assignments survive until the plugin is re-enabled.
        from backend.plugin_manager import plugin_manager
        for plugin in plugin_manager.list_plugins():
            plugin_id = plugin.get("id", "")
            tools_file = plugin.get("tools_file", "")
            if not plugin_id or not tools_file:
                continue
            plugin_dir = plugin.get("_dir", os.path.join(ROOT, "plugins", plugin_id))
            try:
                with open(os.path.join(plugin_dir, tools_file), encoding="utf-8") as f:
                    plugin_defs = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(plugin_defs, list):
                continue
            for d in plugin_defs:
                fn_name = d.get("function", {}).get("name", "") if isinstance(d, dict) else ""
                if fn_name:
                    valid_tool_ids.add(f"plugin:{plugin_id}:{fn_name}")

        orphan_count = 0
        for a in agents:
            aid = a.get("id", "?")
            aname = a.get("name", aid)
            agent_tools = db.get_agent_tools(aid)

            orphans = [t for t in agent_tools if t not in valid_tool_ids]
            if orphans:
                orphan_count += len(orphans)
                orphan_list = ", ".join(sorted(orphans))
                results.append(_warn(
                    f"Agent '{aname}' ({aid}) has {len(orphans)} orphaned tool(s): "
                    f"{orphan_list}"
                ))

                if fix:
                    for tool_id in orphans:
                        try:
                            new_id = LEGACY_TOOL_IDS.get(tool_id)
                            if new_id:
                                db.add_agent_tool(aid, new_id)
                                db.remove_agent_tool(aid, tool_id)
                                fixes_applied.append(
                                    f"Renamed tool '{tool_id}' to '{new_id}' for agent "
                                    f"'{aname}' ({aid})"
                                )
                                continue
                            db.remove_agent_tool(aid, tool_id)
                            fixes_applied.append(
                                f"Removed orphaned tool '{tool_id}' from agent "
                                f"'{aname}' ({aid})"
                            )
                        except Exception as e:
                            results.append(_fail(
                                f"Failed to remove tool '{tool_id}' from '{aid}': {e}"
                            ))

        if orphan_count == 0:
            results.append(_ok("No orphaned tool assignments found"))

    except Exception as e:
        results.append(_fail(f"Orphaned tool check failed: {e}"))

    # ── 10b. Super Agent Core Skills Migration ──
    _section("10b. Super Agent Core Skills Migration")

    try:
        from models.db import db

        agents = db.get_agents()
        super_agents = [a for a in agents if a.get("is_super")]
        core_skills = ["explorer"]

        if not super_agents:
            results.append(_ok("No super agents found — nothing to migrate"))
        else:
            migrated = 0
            needs_fix = 0

            for a in super_agents:
                aid = a.get("id", "?")
                aname = a.get("name", aid)
                current_skills = db.get_agent_skills(aid)
                missing = [s for s in core_skills if s not in current_skills]

                if not missing:
                    continue

                needs_fix += 1
                if fix:
                    merged = current_skills + missing
                    db.set_agent_skills(aid, merged)
                    results.append(_ok(
                        f"Super agent '{aname}' ({aid}): added missing "
                        f"core skills: {', '.join(missing)}"
                    ))
                    fixes_applied.append(
                        f"Added core skills {', '.join(missing)} to "
                        f"super agent '{aname}' ({aid})"
                    )
                    migrated += 1
                else:
                    results.append(_warn(
                        f"Super agent '{aname}' ({aid}) is missing core "
                        f"skills: {', '.join(missing)}. Run "
                        f"`evonic doctor --fix` to auto-add them."
                    ))

            if migrated > 0:
                results.append(_ok(
                    f"Migrated {migrated} super agent(s) with missing core skills"
                ))
            elif needs_fix == 0:
                results.append(_ok("All super agents have required core skills"))

    except Exception as e:
        results.append(_fail(f"Super agent core skills migration check failed: {e}"))

    # ── 10c. Default KB File Backfill ────────────────────────────────────────
    _section("10c. Default KB File Backfill")

    try:
        from backend.default_kb import DEFAULT_KB_FILES, backfill_default_kb
        from models.db import db

        agents = db.get_agents()
        missing_by_agent = {}

        for a in agents:
            aid = a.get("id", "")
            if not aid:
                continue
            kb_dir = os.path.join(ROOT, "agents", aid, "kb")
            missing = [
                target_name
                for target_name, _source_name in DEFAULT_KB_FILES
                if not os.path.exists(os.path.join(kb_dir, target_name))
            ]
            if missing:
                missing_by_agent[aid] = missing

        if not agents:
            results.append(_warn("No agents configured — nothing to backfill"))
        elif not missing_by_agent:
            results.append(_ok("All agents have the default KB files"))
        elif fix:
            applied = backfill_default_kb(ROOT, list(missing_by_agent))
            per_agent = {}
            for entry in applied:
                per_agent.setdefault(entry["agent_id"], []).append(entry["file"])
            if not applied:
                results.append(_warn(
                    "Default KB files are missing but no source file exists in defaults/"
                ))
            else:
                results.append(_ok(
                    f"Copied {len(applied)} default KB file(s) into "
                    f"{len(per_agent)} agent(s)"
                ))
                fixes_applied.append(
                    f"Copied {len(applied)} default KB file(s) into "
                    f"{len(per_agent)} agent(s)"
                )
                for aid, copied in per_agent.items():
                    _info(f"  Agent '{aid}': copied {', '.join(copied)}")
        else:
            results.append(_warn(
                f"{len(missing_by_agent)} agent(s) are missing default KB files. "
                f"Run `evonic doctor --fix` to copy them."
            ))
            for aid, missing in missing_by_agent.items():
                _info(f"  Agent '{aid}' is missing: {', '.join(missing)}")

    except Exception as e:
        results.append(_fail(f"Default KB backfill check failed: {e}"))

    # ── 11. Evomem Memory Engine Check ──────────────────────────────────────
    _section("11. Evomem Memory Engine Check")

    try:
        from cli import evomem_update as _evup

        engine = os.environ.get("EVONIC_MEMORY_ENGINE", "evomem").strip().lower()
        engine_explicit = "EVONIC_MEMORY_ENGINE" in os.environ
        binary_path = os.environ.get("EVOMEM_BINARY", "shared/bin/evomem")
        binary_full = os.path.join(ROOT, binary_path) if not os.path.isabs(binary_path) else binary_path
        binary_ok = os.path.isfile(binary_full) and os.access(binary_full, os.X_OK)

        # Check custom EVOMEM_BINARY path
        custom_binary = "EVOMEM_BINARY" in os.environ
        if custom_binary and not binary_ok:
            results.append(_warn(
                f"EVOMEM_BINARY is set to '{binary_path}' but binary not found "
                f"or not executable at {binary_full}"
            ))

        # Consult GitHub for the latest release (best-effort, networked). Skipped
        # in quick mode or when EVONIC_SKIP_EVOMEM_UPDATE_CHECK is set.
        update_check = (
            engine != "fts5"
            and not quick
            and os.environ.get("EVONIC_SKIP_EVOMEM_UPDATE_CHECK", "").strip().lower()
            not in ("1", "true", "yes")
        )
        release = _evup.latest_release() if update_check else None

        def _install_latest(action):
            """Download + install the latest asset for this host. Returns True on
            success. `action` is 'Updated'/'Installed' for the status line."""
            target = _evup.host_target()
            url = (release.get("assets") or {}).get(target) if release else None
            if not url:
                results.append(_warn(
                    f"No evomem release asset for this platform "
                    f"({target or 'unsupported'}); update/install manually."
                ))
                return False
            try:
                _evup.download_and_install(url, binary_full)
                results.append(_ok(f"{action} evomem to {release['version']}"))
                fixes_applied.append(f"{action} evomem to {release['version']}")
                return True
            except Exception as e:  # noqa: BLE001 — keep existing binary on failure
                results.append(_warn(f"evomem {action.lower()} failed: {e}; "
                                     f"existing binary kept."))
                return False

        if engine == "fts5":
            _info("  Memory engine is FTS5 (evomem not used)")
        elif binary_ok:
            cur = _evup.current_version(binary_full)
            if release and cur and _evup.is_outdated(cur, release["version"]):
                latest = release["version"]
                if fix:
                    _install_latest("Updated")
                else:
                    results.append(_warn(
                        f"evomem {cur} installed; {latest} available — run "
                        f"`evonic doctor --fix` to update."
                    ))
            elif release and cur:
                results.append(_ok(f"Evomem memory engine available (latest: {cur})"))
            else:
                results.append(_ok("Evomem memory engine available"))
                if update_check and release is None:
                    _info("  (could not check latest evomem version)")
        else:
            # Binary missing. Under --fix, try to install the latest first.
            installed = fix and _install_latest("Installed")
            if not installed:
                if engine_explicit:
                    results.append(_fail(
                        f"EVONIC_MEMORY_ENGINE=evomem is set but binary not found at "
                        f"{binary_full}. Set EVONIC_MEMORY_ENGINE=fts5 to use fallback, "
                        f"or install the evomem binary."
                    ))
                else:
                    results.append(_warn(
                        f"Evomem is the default memory engine but binary not found at "
                        f"{binary_full}. Evomem features (think, graph_query) will "
                        f"silently fall back to FTS5."
                    ))
                if fix:
                    _info(
                        "  To install evomem: place the static binary at "
                        "shared/bin/evomem and make it executable (chmod +x)."
                    )
                    bin_dir = os.path.dirname(binary_full)
                    if not os.path.isdir(bin_dir):
                        os.makedirs(bin_dir, exist_ok=True)
                        fixes_applied.append(f"Created directory {bin_dir} for evomem binary")

    except Exception as e:
        results.append(_fail(f"Evomem check failed: {e}"))

    # ── 11b. KB Organizer Config Check ────────────────────────
    _section("11b. KB Organizer Config Check")
    try:
        env_path = os.path.join(ROOT, ".env")
        key = "EVOMEM_KB_ORGANIZER_MIN_INTERVAL_SECONDS"
        default_val = "1800"  # 30 minutes

        in_file = False
        if os.path.isfile(env_path):
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith(key + "=") or s.startswith("export " + key + "="):
                        in_file = True
                        break

        if in_file:
            results.append(_ok(f"{key} set in .env"))
        elif fix:
            _update_env_var(env_path, key, default_val)
            results.append(_ok(
                f"Added {key}={default_val} to .env "
                f"(KB organizer min interval between filing runs — 30 min)"))
            fixes_applied.append(f"Added {key}={default_val} to .env")
        else:
            results.append(_warn(
                f"{key} not in .env (KB organizer min interval between filing runs; "
                f"defaults to {default_val}s). Run `evonic doctor --fix` to add it."))
    except Exception as e:
        results.append(_fail(f"KB organizer config check failed: {e}"))

    # ── 11c. Memory Engine + KB Organizer Compatibility ───
    _section("11c. Memory Engine / KB Organizer Compatibility")
    try:
        from models.db import db as _db

        global_engine = os.environ.get("EVONIC_MEMORY_ENGINE", "evomem").strip().lower()
        global_kb_mode = os.environ.get("EVOMEM_KB_ORGANIZER", "sefton").strip().lower()

        _evomem_required_modes = {"agentic", "sefton"}

        _kb_mode_aliases = {
            "on": "agentic", "1": "agentic", "yes": "agentic", "true": "agentic",
            "nonagentic": "non-agentic", "legacy": "non-agentic",
            "off": "off", "no": "off", "0": "off", "false": "off", "none": "off",
        }
        norm_global_kb = _kb_mode_aliases.get(global_kb_mode, global_kb_mode)

        if global_engine == "fts5" and norm_global_kb in _evomem_required_modes:
            results.append(_warn(
                f"EVONIC_MEMORY_ENGINE=fts5 but EVOMEM_KB_ORGANIZER={global_kb_mode} "
                f"— '{norm_global_kb}' mode requires evomem. Agents without a per-agent "
                f"override will skip KB filing."
            ))
        else:
            results.append(_ok(
                f"Global defaults compatible "
                f"(engine={global_engine}, kb_organizer={norm_global_kb})"
            ))

        agents = _db.get_agents() or []
        bad_agents = []
        for ag in agents:
            ag_engine = (ag.get("memory_engine") or "").strip().lower() or global_engine
            ag_kb = (ag.get("kb_organizer_mode") or "").strip().lower()
            ag_kb_norm = _kb_mode_aliases.get(ag_kb, ag_kb) if ag_kb else norm_global_kb
            if ag_engine == "fts5" and ag_kb_norm in _evomem_required_modes:
                bad_agents.append((ag.get("name") or ag.get("id", "?"), ag_kb_norm))

        if bad_agents:
            for name, mode in bad_agents:
                results.append(_warn(
                    f"Agent '{name}': memory_engine=fts5 but "
                    f"kb_organizer_mode={mode} (requires evomem)"
                ))
        elif agents:
            results.append(_ok(
                f"All {len(agents)} agent(s) have compatible engine/organizer settings"
            ))
    except Exception as e:
        results.append(_fail(f"Engine/organizer compatibility check failed: {e}"))

    # ── 11d. System Settings Consistency Check ──
    _section("11d. System Settings Consistency Check")

    import config as _cfg

    _EXPECTED_SETTINGS = {
        "theme": "system",
        "vision_model_id": "",
        "kb_organizer_model_id": "",
        "task_classifier_enabled": "0",
        "agent_timeout_retries": str(getattr(_cfg, "AGENT_TIMEOUT_RETRIES", 2)),
        "llm_max_retries": "5",
        "max_concurrent_llm_per_agent": "1",
        "max_concurrent_llm_per_model": "0",
        "max_concurrent_llm_global": "1",
        "agent_queue_workers": str(getattr(_cfg, "AGENT_QUEUE_WORKERS", 5)),
        "max_tool_iterations": str(getattr(_cfg, "AGENT_MAX_TOOL_ITERATIONS", 100)),
        "agent_sidebar_limit": str(getattr(_cfg, "AGENT_SIDEBAR_LIMIT", 10)),
        "public_history": "0",
        "long_running_guard_enabled": (
            "1" if getattr(_cfg, "LONG_RUNNING_GUARD_ENABLED", True) else "0"
        ),
        "root_fs_scan_guard_enabled": (
            "1" if getattr(_cfg, "ROOT_FS_SCAN_GUARD_ENABLED", True) else "0"
        ),
        "message_wrapper_enabled": "1",
        "events_dispatch_enabled": "1",
    }

    try:
        from models.db import db as _ctl_db
        missing = []
        present = 0
        for key, default_val in _EXPECTED_SETTINGS.items():
            val = _ctl_db.get_setting(key)
            if val is None:
                missing.append((key, default_val))
            else:
                present += 1

        if missing:
            keys_str = ", ".join(k for k, _ in missing)
            results.append(_warn(
                f"{len(missing)} system setting(s) not initialized: {keys_str}"
            ))
            if fix:
                fixed_count = 0
                for key, default_val in missing:
                    try:
                        _ctl_db.set_setting(key, default_val)
                        fixed_count += 1
                    except Exception:
                        pass
                if fixed_count:
                    fixes_applied.append(
                        f"Seeded {fixed_count} missing system setting(s) with defaults"
                    )
                    results.append(_ok(
                        f"Seeded {fixed_count} missing system setting(s)"
                    ))
            else:
                _info(
                    "  Run `evonic doctor --fix` to seed missing settings with "
                    "defaults."
                )
        else:
            results.append(_ok(
                f"All {present} system settings present and accounted for"
            ))
    except Exception as e:
        results.append(_fail(f"System settings check failed: {e}"))

    # ── 12. PromptPurify ML Safety Check ──
    _section("12. PromptPurify ML Safety Check")

    try:
        from models.db import db

        # 1. Check onnxruntime
        onnx_available = False
        try:
            import onnxruntime  # noqa: F401
            onnx_available = True
            _info("  onnxruntime available")
        except ImportError:
            pass

        # 2. Check model files
        model_path = os.path.join(ROOT, "backend", "promptpurify", "model.int8.onnx")
        vocab_path = os.path.join(ROOT, "backend", "promptpurify", "vocab.txt")
        contract_path = os.path.join(ROOT, "backend", "promptpurify", "l5e.json")
        model_ok = os.path.isfile(model_path)
        vocab_ok = os.path.isfile(vocab_path)
        contract_ok = os.path.isfile(contract_path)
        files_ok = model_ok and vocab_ok and contract_ok

        # 3. onnxruntime check (hard requirement — ML is always-on)
        if not onnx_available:
            results.append(_fail(
                "onnxruntime not installed — PromptPurify ML safety unavailable. "
                "Install with: pip install onnxruntime"
            ))

        # 4. Model file checks (hard requirement)
        if not model_ok:
            results.append(_fail(
                "PromptPurify model not found at "
                "backend/promptpurify/model.int8.onnx. "
                "Run: cd backend/promptpurify && bash download_model.sh"
            ))

        if not vocab_ok:
            results.append(_fail(
                "PromptPurify vocab not found at backend/promptpurify/vocab.txt. "
                "Run: cd backend/promptpurify && bash download_model.sh"
            ))

        if not contract_ok:
            results.append(_fail(
                "PromptPurify contract not found at backend/promptpurify/l5e.json. "
                "Run: cd backend/promptpurify && bash download_model.sh"
            ))

        # 5. All good
        if onnx_available and files_ok:
            results.append(_ok("PromptPurify ML safety available (always-on)"))

        # 8. Fixes
        if fix:
            # Fix onnxruntime
            if not onnx_available:
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "onnxruntime"],
                        capture_output=True, text=True, timeout=120
                    )
                    if result.returncode == 0:
                        fixes_applied.append("Installed onnxruntime via pip")
                    else:
                        fixes_applied.append(
                            f"pip install onnxruntime failed: "
                            f"{result.stderr.strip()[:200]}"
                        )
                except Exception as e:
                    fixes_applied.append(f"pip install onnxruntime error: {e}")

            # Fix model files
            if not files_ok:
                download_script = os.path.join(
                    ROOT, "backend", "promptpurify", "download_model.sh"
                )
                if os.path.isfile(download_script):
                    try:
                        result = subprocess.run(
                            ["bash", download_script],
                            cwd=ROOT, capture_output=True, text=True, timeout=300
                        )
                        if result.returncode == 0:
                            fixes_applied.append(
                                "Ran backend/promptpurify/download_model.sh"
                            )
                        else:
                            fixes_applied.append(
                                f"download_model.sh failed: "
                                f"{result.stderr.strip()[:200]}"
                            )
                    except Exception as e:
                        fixes_applied.append(
                            f"download_model.sh error: {e}"
                        )
                else:
                    fixes_applied.append(
                        "download_model.sh not found — cannot auto-download "
                        "PromptPurify model"
                    )

    except Exception as e:
        results.append(_fail(f"PromptPurify ML check failed: {e}"))


    # ── 13. Asset Build Check ───────────────────────────────────────────────
    _section("13. Asset Build Check")

    try:
        asset_checks = [
            {
                "name": "Chat UI JS",
                "output": "static/js/chat-ui.js",
                "sources": ["static/js/chat-ui"],
                "build_cmd": ["python3", "scripts/build_chat_ui.py"],
            },
            {
                "name": "Evonic CSS",
                "output": "static/css/evonic.css",
                "sources": [
                    "static/style.css",
                    "static/css/recap-prose.css",
                    "static/css/agent-sidebar.css",
                ],
                "build_cmd": ["python3", "scripts/build_css.py"],
            },
            {
                "name": "Tailwind CSS",
                "output": "static/css/tailwind.css",
                "sources": ["static/css/tailwind-input.css"],
                "build_cmd": ["./scripts/build_tailwind.sh"],
            },
        ]

        all_ok = True

        for asset in asset_checks:
            output_path = os.path.join(ROOT, asset["output"])
            exists = os.path.isfile(output_path)
            stale = False

            if exists:
                output_mtime = os.path.getmtime(output_path)
                for src_pattern in asset["sources"]:
                    src_path = os.path.join(ROOT, src_pattern)
                    if os.path.isfile(src_path):
                        if os.path.getmtime(src_path) > output_mtime:
                            stale = True
                            break
                    elif os.path.isdir(src_path):
                        for dirpath, _, filenames in os.walk(src_path):
                            for fn in filenames:
                                fp = os.path.join(dirpath, fn)
                                if os.path.getmtime(fp) > output_mtime:
                                    stale = True
                                    break
                            if stale:
                                break

            if not exists:
                all_ok = False
                n = asset['name']
                o = asset['output']
                results.append(_fail(f"{n} ─ {o} is missing"))
            elif stale:
                all_ok = False
                n = asset['name']
                o = asset['output']
                results.append(_warn(f"{n} ─ {o} is stale (sources newer)"))
            else:
                n = asset['name']
                o = asset['output']
                results.append(_ok(f"{n} ─ {o} is up to date"))

            if fix and (not exists or stale):
                n = asset['name']
                cmd_str = ' '.join(asset['build_cmd'])
                _info(f'  Running: cd /workspace && ' + cmd_str)
                try:
                    proc = subprocess.run(
                        asset['build_cmd'], cwd=ROOT,
                        capture_output=True, text=True, timeout=120,
                    )
                    if proc.returncode == 0:
                        status = 'built' if not exists else 'rebuilt'
                        n = asset['name']
                        o = asset['output']
                        results.append(_ok(f"{n} ─ {status} successfully"))
                        fixes_applied.append(status.title() + ' ' + o + ' (' + n + ')')
                    else:
                        n = asset['name']
                        err = (proc.stderr.strip() or proc.stdout.strip())[:300]
                        results.append(_fail(f"{n} build failed (exit {proc.returncode}):\n    {err}"))
                except subprocess.TimeoutExpired:
                    results.append(_fail(f"{n} build timed out (120s)"))
                except Exception as exc:
                    results.append(_fail(f"{n} build error: {exc}"))

        if all_ok:
            results.append(_ok('All static assets are present and up to date'))

    except Exception as e:
        results.append(_fail(f"Asset build check failed: {e}"))


    # ── 14. Database Schema / Query Health Check ──────────────
    _section("14. Database Schema / Query Health Check")
    try:
        import sqlite3 as _sqlite3
        from models.db import db as _schema_db

        dashboard_queries = [
            ("dashboard stats", _schema_db.get_dashboard_stats),
            ("model usage", _schema_db.get_model_usage),
            ("model leaderboard", _schema_db.get_model_leaderboard),
            ("recent agents", _schema_db.get_recent_agents),
            ("recent runs", _schema_db.get_recent_runs),
        ]
        schema_ok = True
        for q_name, q_fn in dashboard_queries:
            try:
                q_fn()
            except _sqlite3.OperationalError as qe:
                schema_ok = False
                results.append(_fail(f"{q_name} query failed — schema mismatch: {qe}"))
            except Exception as qe:
                results.append(_warn(f"{q_name} query raised {type(qe).__name__}: {qe}"))
        if schema_ok:
            results.append(_ok("Dashboard queries match the current database schema"))
        else:
            _info("  A column referenced by a query is missing from the schema "
                  "(commonly a rename/drop that left a query un-updated).")
    except Exception as e:
        results.append(_fail(f"Database schema check failed: {e}"))


    # ── 15. Core Explore Skills Check ─────────────────────────
    _section("15. Core Explore Skills Check")
    try:
        from backend.skills_manager import SkillsManager, CORE_SKILL_IDS

        sm = SkillsManager()
        for sid in sorted(CORE_SKILL_IDS):
            manifest_path = os.path.join(ROOT, "skills", sid, "skill.json")
            if not os.path.isfile(manifest_path):
                results.append(_fail(
                    f"Core skill '{sid}' is missing — the Explore agent requires it. "
                    f"Reinstall it under skills/{sid}/."
                ))
            elif not sm.is_skill_enabled(sid):
                results.append(_fail(
                    f"Core skill '{sid}' is installed but disabled — the Explore agent "
                    f"requires it. Re-enable it (it cannot normally be disabled)."
                ))
            else:
                results.append(_ok(f"Core skill '{sid}' present and enabled"))
    except Exception as e:
        results.append(_fail(f"Core skill check failed: {e}"))


    # ── 16. Skill/Plugin Requirements Check ───────────────────
    _section("16. Skill/Plugin Requirements Check")
    try:
        import logging as _logging
        from cli import requirements_check as _rc

        # gather_requirements() imports the plugin manager, which emits noisy
        # apscheduler INFO logs on first import — quiet them for a clean report.
        _aps = _logging.getLogger("apscheduler")
        _aps_level = _aps.level
        _aps.setLevel(_logging.WARNING)
        try:
            records = _rc.gather_requirements()
        finally:
            _aps.setLevel(_aps_level)

        if not records:
            _info("  No additional skill/plugin requirements declared")
        for rec in records:
            binary = rec["binary"]
            name = binary["name"]
            src = f"{rec['source_type']} '{rec['source_id']}'"
            res = _rc.check_binary(binary, rec["dir"])

            if res["status"] == "ok":
                ver = f" {res['current']}" if res["current"] else ""
                results.append(_ok(f"{name}{ver} — required by {src}"))
                continue

            if res["status"] == "outdated":
                problem = (f"{name} {res['current']} installed; {res['required']}+ "
                           f"required by {src}")
            elif res["status"] == "unknown":
                problem = (f"{name} found but its version could not be determined "
                           f"({res['required']}+ required by {src})")
            else:  # missing
                problem = f"{name} not found on PATH — required by {src}"

            has_script = bool(binary.get("fix_script"))
            if fix and has_script:
                # Stream the fix_script's real-time stdout/stderr in a left-rail
                # gutter — a clean header, a dim "│" margin per line, and a
                # closing tick. A gutter (vs. a closed box) stays aligned even
                # when long lines wrap.
                _flush_section(partial=True)
                print(f"  {_DIM}╭─{_RESET} {_BOLD}{name}{_RESET} {_DIM}install · {rec['source_id']}/{binary['fix_script']}{_RESET}")
                # Truncate each streamed line to the terminal width so long lines
                # (URLs, paths) stay on one row instead of wrapping and breaking
                # the rail. Prefix "  │ " is 4 visible columns.
                _rail_w = max(20, shutil.get_terminal_size((100, 24)).columns - 4)

                def _rail(ln):
                    if len(ln) > _rail_w:
                        ln = ln[:_rail_w - 1] + "…"
                    print(f"  {_DIM}│{_RESET} {ln}")

                outcome = _rc.run_fix_script(binary, rec["dir"], on_output=_rail)
                recheck = _rc.check_binary(binary, rec["dir"])
                # Close the rail with the outcome — the rail terminator doubles
                # as the result line, so there's no duplicate status line.
                if outcome.get("ran") and recheck["status"] == "ok":
                    ver = f" {recheck['current']}" if recheck["current"] else ""
                    print(f"  {_DIM}╰─{_RESET} {_G}✓{_RESET} Installed {name}{ver} "
                          f"(required by {src})")
                    results.append("pass")
                    fixes_applied.append(f"Installed {name} for {src}")
                else:
                    detail = outcome.get("error") or "see output above"
                    print(f"  {_DIM}╰─{_RESET} {_Y}⚠{_RESET} {problem}; "
                          f"fix_script did not resolve it ({detail})")
                    results.append("warn")
            else:
                results.append(_warn(problem))
                if has_script:
                    _info(f"  Run `evonic doctor --fix` to install {name} automatically.")
                else:
                    _info(f"  Install {name} manually (no fix_script declared by {src}).")
    except Exception as e:
        results.append(_fail(f"Requirements check failed: {e}"))


    # ── 17. Channel Integrations Check ────────────────────────
    _section("17. Channel Integrations Check")
    try:
        from models.db import db as _chan_db

        # Map channel type -> (import module, pip package) for dependency checks.
        _channel_deps = {
            'telegram': ('telegram', 'python-telegram-bot'),
            'discord': ('discord', 'discord.py'),
        }
        configured_types = set()
        for agent in _chan_db.get_agents():
            for ch in _chan_db.get_channels(agent['id']):
                if ch.get('enabled'):
                    configured_types.add(ch.get('type'))

        if not configured_types:
            _info("  No channels configured — skipping")
        else:
            for ctype in sorted(configured_types):
                dep = _channel_deps.get(ctype)
                if not dep:
                    _info(f"  {ctype}: no dependency check available")
                    continue
                module_name, pkg_name = dep
                try:
                    mod = importlib.import_module(module_name)
                    ver = getattr(mod, "__version__", "?")
                    results.append(_ok(f"{ctype} library available ({pkg_name}=={ver})"))
                except ImportError:
                    results.append(_fail(
                        f"{ctype} channel enabled but {pkg_name} not installed "
                        f"— run: pip install {pkg_name}"
                    ))
            if 'discord' in configured_types:
                _info("  Discord requires the Message Content Intent "
                      "(Bot → Privileged Gateway Intents in the Developer Portal).")
    except Exception as e:
        results.append(_warn(f"Channel integrations check failed: {e}"))

    # ── 17b. WhatsApp Bridge Check ────────────────────────────
    _section("17b. WhatsApp Bridge Check")
    try:
        from models.db import db as _wa_db

        _wa_channels = []
        for agent in _wa_db.get_agents():
            for ch in _wa_db.get_channels(agent['id']):
                if ch.get('type') in ('whatsapp', 'whatsapp_shared') and ch.get('enabled'):
                    _wa_channels.append((agent, ch))

        if not _wa_channels:
            _info("  No enabled WhatsApp channels — skipping")
        else:
            # node runtime
            node_path = shutil.which('node')
            if node_path:
                try:
                    node_ver = subprocess.check_output(
                        ['node', '--version'], text=True, timeout=10).strip()
                    results.append(_ok(f"node available ({node_ver})"))
                except Exception:
                    results.append(_ok("node available"))
            else:
                results.append(_fail("node not found in PATH — WhatsApp bridge cannot start"))

            # bridge npm dependencies
            _bridge_dir = os.path.join(ROOT, 'backend', 'channels', 'whatsapp-bridge')
            if os.path.isdir(os.path.join(_bridge_dir, 'node_modules')):
                results.append(_ok("whatsapp-bridge npm dependencies installed"))
            else:
                results.append(_warn(
                    "whatsapp-bridge node_modules missing — will npm install on first start"))

            import requests as _wa_requests
            for agent, ch in _wa_channels:
                label = f"{agent.get('name') or agent['id']} ({str(ch['id'])[:8]})"
                cfg = ch.get('config') if isinstance(ch.get('config'), dict) else {}
                port = int(cfg.get('bridge_port', 3001))

                # Session / pairing state
                creds_file = os.path.join(
                    ROOT, 'data', 'whatsapp-sessions', ch['id'], 'creds.json')
                if os.path.isfile(creds_file):
                    try:
                        with open(creds_file) as f:
                            _creds = json.load(f)
                        if (_creds.get('me') or {}).get('lid'):
                            results.append(_ok(f"{label}: session paired (LID present)"))
                        else:
                            results.append(_warn(
                                f"{label}: session paired but creds lack LID — group "
                                f"@mentions may not be detected; re-scan QR to refresh"))
                    except Exception:
                        results.append(_warn(f"{label}: creds.json unreadable"))
                else:
                    results.append(_warn(f"{label}: no session — QR scan required"))

                # Live bridge probe (works cross-process — bridge listens on 127.0.0.1)
                try:
                    _st = _wa_requests.get(
                        f"http://127.0.0.1:{port}/status", timeout=3).json().get('status')
                    if _st == 'connected':
                        results.append(_ok(f"{label}: bridge connected (port {port})"))
                    elif _st == 'qr_pending':
                        results.append(_warn(
                            f"{label}: bridge waiting for QR scan (port {port}) — "
                            f"open the agent page and scan"))
                    else:
                        results.append(_warn(
                            f"{label}: bridge running but disconnected (port {port})"))
                except Exception:
                    results.append(_warn(
                        f"{label}: bridge not reachable on port {port} "
                        f"(server not running, or channel failed to start)"))

                # Group reachability in restricted mode
                if cfg.get('mode') == 'restricted':
                    _allowed = cfg.get('allowed_users') or []
                    _has_group = any(
                        '-' in str(u) or str(u).startswith('120')
                        for u in _allowed)
                    if not _has_group:
                        results.append(_warn(
                            f"{label}: restricted mode with no group ID in allowed_users "
                            f"— group messages will be dropped silently"))
    except Exception as e:
        results.append(_warn(f"WhatsApp bridge check failed: {e}"))


    # ── 18. Plugin & Skill Checks ────────────────────────────────────
    # Plugins and skills both expose doctor hooks (doctor_check / doctor_fix in
    # handler.py resp. backend/doctor.py). Each source is guarded separately so
    # a broken hook in one cannot hide the other's report.
    plugin_reports = []
    skill_reports = []
    try:
        from backend.plugin_doctor import run_plugin_doctor
        plugin_reports = run_plugin_doctor(fix=fix)
    except Exception as e:
        results.append(_fail(f"Plugin doctor failed: {e}"))
    try:
        from backend.skill_doctor import run_skill_doctor
        skill_reports = run_skill_doctor(fix=fix)
    except Exception as e:
        results.append(_fail(f"Skill doctor failed: {e}"))

    if not plugin_reports and not skill_reports:
        _section("18. Plugin & Skill Checks")
        _info("No enabled plugin or skill provides doctor checks")
    for rep in plugin_reports:
        _section(f"Plugin · {rep['name']}")
        for finding in rep["findings"]:
            results.append({"ok": _ok, "warn": _warn, "fail": _fail}[finding.level](finding.message))
        fixes_applied.extend(f"[{rep['name']}] {line}" for line in rep["fixes"])
    for rep in skill_reports:
        _section(f"Skill · {rep['name']}")
        for finding in rep["findings"]:
            results.append({"ok": _ok, "warn": _warn, "fail": _fail}[finding.level](finding.message))
        fixes_applied.extend(f"[{rep['name']}] {line}" for line in rep["fixes"])

    _flush_section()
    _DOCTOR_ACTIVE = False

    # Filter out "skip" entries
    real = [r for r in results if r != "skip"]
    passed = sum(1 for r in real if r == "pass")
    failed = sum(1 for r in real if r == "fail")
    warnings = sum(1 for r in real if r == "warn")
    total = passed + failed + warnings

    print(f"\n  {_DIM}{'─' * (_DOCTOR_WIDTH - 4)}{_RESET}")
    parts = [f"{_G}{passed} passed{_RESET}"]
    if warnings:
        parts.append(f"{_Y}{warnings} warning{'s' if warnings != 1 else ''}{_RESET}")
    if failed:
        parts.append(f"{_R}{failed} failed{_RESET}")
    print(f"  {f' {_DIM}·{_RESET} '.join(parts)}  {_DIM}({total} checks){_RESET}")

    if fixes_applied:
        print(f"\n  {_BOLD}{_C}Fixes applied{_RESET} {_DIM}({len(fixes_applied)}){_RESET}")
        for fix_msg in fixes_applied:
            print(f"    {_G}→{_RESET} {fix_msg.splitlines()[0][:_DOCTOR_WIDTH + 30]}")

    if failed > 0:
        print(f"\n  {_R}{_BOLD}System has issues that need attention.{_RESET}")
    elif warnings > 0:
        print(f"\n  {_Y}{_BOLD}System is operational with minor warnings.{_RESET}")
    else:
        print(f"\n  {_G}{_BOLD}All checks passed. System is healthy!{_RESET}")

    if not fix and (failed > 0 or warnings > 0):
        print(f"  {_DIM}Tip: run{_RESET} {_BOLD}evonic doctor --fix{_RESET} {_DIM}to auto-fix fixable issues.{_RESET}")
    if not verbose:
        print(f"  {_DIM}Use{_RESET} {_BOLD}--verbose{_RESET} {_DIM}to list every passing check.{_RESET}")

    print()
    return 0 if failed == 0 else 1


# ─── Sandbox Management ───────────────────────────────────────────────────────


def clear_sandbox():
    """Destroy all running evonic sandbox containers (force sweep)."""
    result = subprocess.run(
        ['docker', 'ps', '--filter', 'label=evonic.managed=1', '--format', '{{.Names}}'],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f'Error querying Docker: {result.stderr.strip()}')
        sys.exit(1)

    names = [n.strip() for n in result.stdout.splitlines() if n.strip()]
    if not names:
        print('No evonic sandbox containers running.')
        return

    print(f'Found {len(names)} sandbox container(s):')
    for name in names:
        print(f'  {name}')
    print()

    destroyed = 0
    failed = 0
    for name in names:
        rm = subprocess.run(['docker', 'rm', '-f', name], capture_output=True, text=True)
        if rm.returncode == 0:
            print(f'  ✓ Destroyed {name}')
            destroyed += 1
        else:
            print(f'  ✗ Failed to destroy {name}: {rm.stderr.strip()}')
            failed += 1

    print()
    print(f'Done: {destroyed} destroyed, {failed} failed.')
    if failed:
        sys.exit(1)


# ─── Channel Management ───────────────────────────────────────────────────────


def channel_approve(pair_code):
    """Approve a pending channel pairing request by pair code."""
    if not pair_code:
        print("Error: pair_code is required.")
        print("Usage: evonic channel approve <pair_code>")
        sys.exit(1)

    # Accept both XXX-XXX and XXXXXX formats
    pair_code = pair_code.replace("-", "").strip().upper()

    db = _get_db()
    pending = db.get_pending_approval_by_code(pair_code)

    if pending is None:
        print("❌ Pairing code invalid or expired.")
        sys.exit(1)

    success = db.approve_pending(pending["id"])
    if success:
        print(
            f"✅ User {pending['external_user_id']} has been added to the allowlist"
        )
    else:
        print("❌ Failed to approve pairing request.")
        sys.exit(1)


# ============================================================
# Backup & Restore System
# ============================================================

import hashlib
import json as _json
import sqlite3
import tarfile
import glob
import shutil
from datetime import datetime as _datetime

try:
    from backend.version import get_version as _get_evonic_version
except ImportError:
    def _get_evonic_version():
        return _datetime.now().strftime("%Y%m%d")

# ---------------------------------------------------------------------------
# Backup source definitions
# ---------------------------------------------------------------------------
# Each entry: (relative_path_from_root, description, is_db, is_glob)
# is_db: use sqlite3.backup() for atomic snapshot
# is_glob: expand glob pattern

def _build_backup_sources():
    """Return the list of backup sources as (rel_path, label, is_db, is_glob)."""
    backup_sources = [
        # 1. Agent runtime data
        ("agents/", "Agent runtime data", False, True),
        # 2. Shared agent KB files
        ("agents/shared/kb/", "Shared agent KB", False, True),
        # 3. Agent artifacts (shared/agents/<id>/artifacts/)
        ("shared/agents/", "Agent artifacts", False, True),
        # 4. Main platform DB (with WAL files)
        ("shared/db/evonic.db", "Main platform DB (evonic)", True, False),
        ("shared/db/evonic.db-wal", "Main DB WAL", False, False),
        ("shared/db/evonic.db-shm", "Main DB SHM", False, False),
        # 5. Plugin databases
        ("shared/data/db/plugins/*.db", "Plugin databases", True, True),
        # 6. Avatars
        ("shared/avatars/", "Agent avatars", False, True),
        # 7. Environment configs
        (".env", "Root .env config", False, False),
        ("shared/.env", "Shared .env config", False, False),
        # 8. Update state
        ("shared/update/update_state.json", "Update state", False, False),
        # 9. Server log
        ("shared/run/server.log", "Server runtime log", False, False),
        # 10. Plugin data dirs
        ("plugins/", "Plugin data directories", False, True),
        # 11. Plugin configs (handled separately via pattern)
        ("plugins/*/config.json", "Plugin configurations", False, True),
        # 12. Skill config
        ("skills/config.json", "Skill configuration", False, False),
        # 13. SSH keys
        ("keys/", "SSH keys", False, True),
        # 14. Plan files
        ("plan/", "Agent plan files", False, True),
    ]
    return backup_sources


# Excluded paths (relative to ROOT)
_EXCLUDED_PATTERNS = [
    "backend/", "cli/", "app.py", "config.py", "routes/",
    "plugins/",  # source code excluded; data + config.json included via specific patterns
    "skills/",   # source code excluded; config.json included via specific pattern
    "skills/*/.git/", "shared/data/icd10_*",
    ".git/", ".venv/", "__pycache__/", "*.pyc",
    "logs/", ".claude/", ".claude/settings.local.json",
]


def _should_exclude(rel_path, extra_excludes=None):
    """Check if a relative path matches any exclusion pattern."""
    import fnmatch
    all_excludes = list(_EXCLUDED_PATTERNS)
    if extra_excludes:
        all_excludes.extend(extra_excludes)
    normalized = rel_path.replace("\\", "/").rstrip("/")
    for pat in all_excludes:
        pat = pat.replace("\\", "/").rstrip("/")
        if normalized.startswith(pat.rstrip("/") + "/") or normalized == pat.rstrip("/"):
            return True
        if fnmatch.fnmatch(normalized, pat):
            return True
        # Also match individual files in excluded dirs
        for part in normalized.split("/"):
            if fnmatch.fnmatch(part, pat):
                return True
    return False


def _should_exclude_file(filepath, extra_excludes=None):
    """Check if a specific file should be excluded."""
    # Exclude plugin source files but keep data/ and config.json
    if "/plugins/" in filepath:
        plugin_parts = filepath.split("/plugins/", 1)
        if len(plugin_parts) == 2:
            inner = plugin_parts[1]
            # Keep data/ directories and config.json
            if inner.startswith("data/") or inner.endswith("/config.json") or inner == "config.json":
                return False
            return True
    
    # Exclude skill source files but keep config.json
    if "/skills/" in filepath:
        skill_parts = filepath.split("/skills/", 1)
        if len(skill_parts) == 2:
            inner = skill_parts[1]
            if inner == "config.json":
                return False
            if "/" in inner:
                sub = inner.split("/")[0]
                if inner == f"{sub}/config.json":
                    return False
            return True
    
    return _should_exclude(filepath, extra_excludes)


# ---------------------------------------------------------------------------
# SHA-256 utilities
# ---------------------------------------------------------------------------

def _sha256_file(filepath):
    """Compute SHA-256 hash of a file. Returns hex string."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data):
    """Compute SHA-256 hash of bytes."""
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Database utilities
# ---------------------------------------------------------------------------

def _wal_checkpoint(db_path):
    """Run WAL checkpoint on a SQLite database to flush pending writes."""
    if not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except Exception:
        pass


def _snapshot_db(db_path, staging_path):
    """Create atomic zero-downtime snapshot of SQLite DB using backup API."""
    if not os.path.exists(db_path):
        return False
    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(staging_path)
        src.backup(dst)
        src.close()
        dst.close()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Source collection
# ---------------------------------------------------------------------------

def _collect_files_for_source(rel_pattern, is_glob, staging_dir, quiet=False):
    """
    Collect files matching a source pattern into the staging directory.
    Returns list of (rel_path, abs_src_path, abs_staging_path).
    """
    collected = []
    abs_pattern = os.path.join(ROOT, rel_pattern)

    if is_glob and ("*" in rel_pattern or "?" in rel_pattern):
        # Glob expansion
        matches = glob.glob(abs_pattern, recursive=False)
        for match in sorted(matches):
            rel = os.path.relpath(match, ROOT)
            if _should_exclude_file(rel):
                continue
            if os.path.isfile(match):
                dst = os.path.join(staging_dir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.copy2(match, dst)
                    collected.append((rel, match, dst))
                except (OSError, FileNotFoundError) as e:
                    if not quiet:
                        print(f"  Warning: Skipping {rel}: {e}")
    elif is_glob and os.path.isdir(abs_pattern):
        # Directory: walk recursively
        for dirpath, dirnames, filenames in os.walk(abs_pattern):
            # Skip excluded dirs
            dirnames[:] = [d for d in dirnames if not _should_exclude(
                os.path.relpath(os.path.join(dirpath, d), ROOT)
            )]
            for fname in sorted(filenames):
                src = os.path.join(dirpath, fname)
                rel = os.path.relpath(src, ROOT)
                if _should_exclude_file(rel):
                    continue
                dst = os.path.join(staging_dir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.copy2(src, dst)
                    collected.append((rel, src, dst))
                except (OSError, FileNotFoundError) as e:
                    if not quiet:
                        print(f"  Warning: Skipping {rel}: {e}")
    elif os.path.isfile(abs_pattern):
        # Single file
        rel = rel_pattern
        if _should_exclude_file(rel):
            return collected
        dst = os.path.join(staging_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # DB files get special treatment via _snapshot_db
        try:
            shutil.copy2(abs_pattern, dst)
            collected.append((rel, abs_pattern, dst))
        except (OSError, FileNotFoundError) as e:
            if not quiet:
                print(f"  Warning: Skipping {rel}: {e}")

    return collected


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

def _create_manifest(staging_dir, file_list, version, archive_sha256=None):
    """
    Create backup-manifest.json with metadata, file list, and SHAs.
    file_list: list of (rel_path, staging_path, file_size)
    """
    manifest = {
        "version": "1.0",
        "evonic_version": version,
        "created_at": _datetime.now().isoformat(),
        "created_by": "evonic backup",
        "file_count": len(file_list),
        "total_size_bytes": sum(info[2] for info in file_list),
        "archive_sha256": archive_sha256,
        "files": []
    }

    for rel_path, staging_path, file_size in file_list:
        sha = _sha256_file(staging_path)
        manifest["files"].append({
            "path": rel_path,
            "size_bytes": file_size,
            "sha256": sha,
        })

    manifest_path = os.path.join(staging_dir, "backup-manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        _json.dump(manifest, f, indent=2)

    return manifest_path, manifest


def _update_manifest_sha256(archive_path, sha256_value):
    """Re-open tar archive and update the manifest's archive_sha256 field."""
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            # Extract manifest
            members = tar.getmembers()
            for m in members:
                if m.name.endswith("backup-manifest.json"):
                    manifest_data = _json.loads(tar.extractfile(m).read().decode("utf-8"))
                    manifest_data["archive_sha256"] = sha256_value
                    manifest_bytes = _json.dumps(manifest_data, indent=2).encode("utf-8")
                    break
            else:
                return False

        # Replace manifest in archive
        # tarfile doesn't support in-place update, so we rebuild
        import io
        new_archive = archive_path + ".tmp"
        with tarfile.open(archive_path, "r:gz") as tar_in:
            with tarfile.open(new_archive, "w:gz", format=tarfile.PAX_FORMAT) as tar_out:
                for member in tar_in.getmembers():
                    if member.name.endswith("backup-manifest.json"):
                        # Create a new TarInfo for the updated manifest
                        info = tarfile.TarInfo(name=member.name)
                        info.size = len(manifest_bytes)
                        info.mtime = member.mtime
                        tar_out.addfile(info, io.BytesIO(manifest_bytes))
                    else:
                        fobj = tar_in.extractfile(member)
                        tar_out.addfile(member, fobj)
        os.replace(new_archive, archive_path)
        return True
    except Exception as e:
        print(f"Warning: Could not update manifest SHA-256 in archive: {e}")
        return False


# ---------------------------------------------------------------------------
# Archive utilities
# ---------------------------------------------------------------------------

def _create_archive(staging_dir, output_path, fmt="gz"):
    """Create compressed tar archive from staging directory."""
    mode_map = {"gz": "w:gz", "bz2": "w:bz2", "zip": None}
    if fmt == "zip":
        # Use shutil for zip
        base = output_path
        if base.endswith(".tar.gz"):
            base = base[:-7] + ".zip"
        elif base.endswith(".tar.bz2"):
            base = base[:-8] + ".zip"
        else:
            base = base + ".zip"
        shutil.make_archive(base.replace(".zip", ""), "zip", staging_dir)
        return base

    mode = mode_map.get(fmt, "w:gz")
    with tarfile.open(output_path, mode, format=tarfile.PAX_FORMAT) as tar:
        for root, dirs, files in os.walk(staging_dir):
            for fname in files:
                full_path = os.path.join(root, fname)
                arcname = os.path.relpath(full_path, staging_dir)
                tar.add(full_path, arcname=arcname)
    return output_path


def _archive_sha256(archive_path):
    """Compute SHA-256 of the archive file."""
    return _sha256_file(archive_path)


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------

def _read_manifest_from_archive(archive_path):
    """Read backup-manifest.json from inside a tar.gz archive."""
    if not os.path.exists(archive_path):
        return None, "Backup file not found"
    
    try:
        with tarfile.open(archive_path, "r:*") as tar:
            for member in tar.getmembers():
                if member.name.endswith("backup-manifest.json"):
                    return _json.loads(tar.extractfile(member).read().decode("utf-8")), None
            return None, "No backup-manifest.json found in archive"
    except tarfile.ReadError as e:
        return None, f"Invalid or corrupt archive: {e}"
    except Exception as e:
        return None, f"Error reading archive: {e}"


def _verify_archive(archive_path, manifest):
    """Verify all files in archive match manifest SHAs."""
    if not os.path.exists(archive_path):
        return False, "Archive not found"
    
    # Note: archive-level SHA-256 is stored in manifest as metadata but
    # cannot be self-referentially verified. File-level SHA-256 verification
    # provides equivalent integrity guarantees for all backed-up data.
    
    # Extract to temp and verify each file
    tmpdir = tempfile.mkdtemp(prefix="evonic-verify-")
    try:
        with tarfile.open(archive_path, "r:*") as tar:
            tar.extractall(tmpdir, filter="data")
        
        for finfo in manifest.get("files", []):
            fpath = os.path.join(tmpdir, finfo["path"])
            if not os.path.exists(fpath):
                return False, f"Missing file in archive: {finfo['path']}"
            computed = _sha256_file(fpath)
            expected = finfo["sha256"]
            if computed != expected:
                return False, f"SHA-256 mismatch: {finfo['path']} (expected {expected}, got {computed})"
        
        return True, "All files verified successfully"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _list_archive_contents(archive_path, manifest=None):
    """List contents of a backup archive."""
    if manifest is None:
        manifest, err = _read_manifest_from_archive(archive_path)
        if err:
            print(f"Error: {err}")
            return
    
    print(f"Backup: {os.path.basename(archive_path)}")
    print(f"Created: {manifest.get('created_at', 'unknown')}")
    print(f"Evonic version: {manifest.get('evonic_version', 'unknown')}")
    print(f"Files: {manifest.get('file_count', 0)}")
    print(f"Total size: {manifest.get('total_size_bytes', 0):,} bytes")
    print(f"Archive SHA-256: {manifest.get('archive_sha256', 'not present')}")
    print()
    print(f"{'Path':<60} {'Size':>12} {'SHA-256'}")
    print("-" * 140)
    for finfo in manifest.get("files", []):
        sha_short = finfo["sha256"][:16] + "..."
        print(f"{finfo['path']:<60} {finfo['size_bytes']:>12,} {sha_short}")


# ---------------------------------------------------------------------------
# Path traversal safety
# ---------------------------------------------------------------------------

def _safe_extract(tar, dest_dir):
    """Extract tar archive safely, preventing path traversal."""
    dest_dir = os.path.abspath(dest_dir)
    for member in tar.getmembers():
        # Resolve the target path
        target = os.path.abspath(os.path.join(dest_dir, member.name))
        # Reject any path outside dest_dir
        if not target.startswith(dest_dir + os.sep) and target != dest_dir:
            print(f"WARNING: Rejecting path traversal: {member.name}")
            continue
        if member.isdir():
            os.makedirs(target, exist_ok=True)
        elif member.isfile():
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with tar.extractfile(member) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
        # Handle symlinks (reject for safety)
        elif member.issym() or member.islnk():
            print(f"WARNING: Skipping symlink/hardlink in backup: {member.name}")


# ---------------------------------------------------------------------------
# Rollback system
# ---------------------------------------------------------------------------

def _create_rollback_copies(file_list):
    """Create .bak copies of all files that will be overwritten during restore."""
    rollbacks = []
    for rel_path in file_list:
        target = os.path.join(ROOT, rel_path)
        if os.path.exists(target):
            bak = target + ".evonic-rollback"
            try:
                if os.path.isdir(target):
                    shutil.copytree(target, bak, symlinks=False)
                else:
                    shutil.copy2(target, bak)
                rollbacks.append((target, bak))
            except Exception as e:
                print(f"Warning: Could not create rollback for {rel_path}: {e}")
    return rollbacks


def _fixup_avatar_paths():
    """Normalize avatar_path from absolute to relative in the restored database.

    Old backups store absolute file paths (e.g. /home/user/evonic/shared/avatars/...)
    which break when restored to a different machine or directory.  This rewrites
    them to relative paths (shared/avatars/...) so the server can resolve them
    against the current ROOT on startup.
    """
    db_path = os.path.join(ROOT, "shared", "db", "evonic.db")
    if not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path)
        cur = conn.execute("SELECT id, avatar_path FROM agents WHERE avatar_path IS NOT NULL AND avatar_path != ''")
        rows = cur.fetchall()
        fixed = 0
        for agent_id, avatar_path in rows:
            if os.path.isabs(avatar_path):
                if 'shared/avatars/' in avatar_path:
                    idx = avatar_path.find('shared/avatars/')
                    rel_path = avatar_path[idx:]
                else:
                    rel_path = os.path.join('shared', 'avatars', agent_id, os.path.basename(avatar_path))
                conn.execute("UPDATE agents SET avatar_path = ? WHERE id = ?", (rel_path, agent_id))
                fixed += 1
        if fixed:
            conn.commit()
            print(f"  Fixed {fixed} avatar path(s) in restored database")
        conn.close()
    except Exception as e:
        print(f"  Warning: avatar path fixup failed: {e}")


def _rollback_restore(rollbacks):
    """Restore all .bak copies (reverse the restore)."""
    restored = 0
    failed = 0
    for target, bak in rollbacks:
        try:
            if os.path.isdir(bak):
                if os.path.exists(target):
                    shutil.rmtree(target, ignore_errors=True)
                shutil.move(bak, target)
            else:
                shutil.move(bak, target)
            restored += 1
        except Exception as e:
            print(f"Rollback failed for {target}: {e}")
            failed += 1
    return restored, failed


def _cleanup_rollback_copies(rollbacks):
    """Remove leftover .bak files after successful restore."""
    for _, bak in rollbacks:
        if os.path.exists(bak):
            try:
                if os.path.isdir(bak):
                    shutil.rmtree(bak, ignore_errors=True)
                else:
                    os.remove(bak)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Post-restore validation
# ---------------------------------------------------------------------------

def _validate_restored_db():
    """Validate the restored database integrity."""
    db_path = os.path.join(ROOT, "shared", "db", "evonic.db")
    if not os.path.exists(db_path):
        return False, "Database file not found after restore"

    try:
        conn = sqlite3.connect(db_path)
        
        # Check agent count
        cur = conn.execute("SELECT count(*) FROM agents")
        count = cur.fetchone()[0]
        if count == 0:
            conn.close()
            return False, "Database has zero agents after restore"
        
        # Integrity check
        cur = conn.execute("PRAGMA integrity_check")
        result = cur.fetchone()[0]
        conn.close()
        
        if result.lower() != "ok":
            return False, f"Database integrity check failed: {result}"
        
        return True, f"Database valid ({count} agents, integrity OK)"
    except Exception as e:
        return False, f"Database validation error: {e}"


# ---------------------------------------------------------------------------
# Backup command
# ---------------------------------------------------------------------------

def backup_command(output=None, fmt="gz", quiet=False, exclude=None):
    """Create a full Evonic backup archive."""
    
    # Parse options
    extra_excludes = list(exclude) if exclude else []
    
    # Get version
    version = _get_evonic_version()
    
    # Generate default output filename
    timestamp = _datetime.now().strftime("%Y%m%d-%H%M")
    ext_map = {"gz": ".tar.gz", "bz2": ".tar.bz2", "zip": ".zip"}
    ext = ext_map.get(fmt, ".tar.gz")
    default_name = f"evonic-backup-{timestamp}{ext}"

    if output is None:
        output = default_name
    elif os.path.isdir(output):
        # -o points to a directory — place backup inside with default filename
        output = os.path.join(output, default_name)

    output = os.path.abspath(output)
    
    if not quiet:
        print(f"Evonic Backup v{version}")
        print(f"Output: {output}")
        print(f"Format: {fmt}")
        print()
    
    # Step 1: WAL checkpoint on main DB
    if not quiet:
        print("Running WAL checkpoint on main database...")
    evonic_db = os.path.join(ROOT, "shared", "db", "evonic.db")
    _wal_checkpoint(evonic_db)
    
    # Also checkpoint plugin databases
    plugin_db_pattern = os.path.join(ROOT, "shared", "data", "db", "plugins", "*.db")
    for pdb in glob.glob(plugin_db_pattern):
        _wal_checkpoint(pdb)
    
    # Step 2: Create staging directory
    staging_dir = tempfile.mkdtemp(prefix="evonic-backup-")
    if not quiet:
        print(f"Staging directory: {staging_dir}")
    
    try:
        # Step 3: Collect all sources
        backup_sources = _build_backup_sources()
        all_files = []  # (rel_path, staging_path, size_bytes)
        db_files_collected = []  # DB files needing snapshot
        
        for rel_pattern, label, is_db, is_glob in backup_sources:
            if is_db:
                # DB files get atomic snapshot
                abs_src = os.path.join(ROOT, rel_pattern)
                if os.path.exists(abs_src):
                    staging_path = os.path.join(staging_dir, rel_pattern)
                    os.makedirs(os.path.dirname(staging_path), exist_ok=True)
                    if not quiet:
                        print(f"  Snapshot DB: {rel_pattern}")
                    if _snapshot_db(abs_src, staging_path):
                        size = os.path.getsize(staging_path)
                        all_files.append((rel_pattern, staging_path, size))
                    else:
                        if not quiet:
                            print(f"  Warning: Failed to snapshot {rel_pattern}")
            else:
                # Regular files/directories
                if not quiet:
                    print(f"  Collecting: {label}")
                collected = _collect_files_for_source(
                    rel_pattern, is_glob, staging_dir, quiet
                )
                for rel, src, dst in collected:
                    if _should_exclude_file(rel, extra_excludes):
                        continue
                    size = os.path.getsize(src)
                    all_files.append((rel, dst, size))
        
        # Deduplicate (in case glob patterns overlap)
        seen = set()
        unique_files = []
        for rel, path, size in all_files:
            if rel not in seen:
                seen.add(rel)
                unique_files.append((rel, path, size))
        all_files = unique_files
        
        if not all_files:
            print("Error: No files collected. Check that Evonic is properly installed.")
            sys.exit(1)
        
        if not quiet:
            print(f"\nCollected {len(all_files)} files, "
                  f"{sum(f[2] for f in all_files):,} bytes total")
        
        # Step 4: Create manifest
        if not quiet:
            print("Creating manifest...")
        manifest_path, manifest = _create_manifest(staging_dir, all_files, version)
        # Add manifest itself to the file list for archive inclusion
        manifest_size = os.path.getsize(manifest_path)
        manifest_rel = "backup-manifest.json"
        all_files.append((manifest_rel, manifest_path, manifest_size))
        
        # Step 5: Create tar archive
        if not quiet:
            print(f"Creating archive ({fmt})...")
        
        archive_path = _create_archive(staging_dir, output, fmt)
        archive_sha = _archive_sha256(archive_path)
        # Update manifest with archive SHA, then recompute
        _update_manifest_sha256(archive_path, archive_sha)
        archive_sha = _archive_sha256(output)
    
        archive_size = os.path.getsize(output)
        
        print(f"\n  Backup complete!")
        print(f"  Path:      {output}")
        print(f"  Size:      {archive_size:,} bytes")
        print(f"  SHA-256:   {archive_sha}")
        print(f"  Files:     {len(all_files)}")
        
    finally:
        # Step 6: Cleanup staging
        if not quiet:
            print("Cleaning up staging directory...")
        shutil.rmtree(staging_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Restore command
# ---------------------------------------------------------------------------

def restore_command(backup_file, dry_run=False, force=False, no_restart=False):
    """Restore Evonic from a backup archive."""
    
    backup_file = os.path.abspath(backup_file)
    
    if not os.path.exists(backup_file):
        print(f"Error: Backup file not found: {backup_file}")
        sys.exit(1)
    
    print(f"Evonic Restore")
    print(f"Backup file: {backup_file}")
    print()
    
    # Reject anything that is not a plain gzip/bzip2/zip archive. Encrypted
    # backup archives are no longer supported (see CHANGELOG.md).
    with open(backup_file, "rb") as _f:
        _header = _f.read(4)
    if not (_header[:2] == b"\x1f\x8b" or _header[:3] == b"BZh" or _header[:2] == b"PK"):
        print("Error: Unsupported backup archive format.")
        print("Only plain gzip (.tar.gz), bzip2 (.tar.bz2) and zip (.zip) archives are supported.")
        print("Encrypted backups are no longer supported: the --encrypt option was removed.")
        print("Use gpg or age to encrypt backup archives at the file level instead.")
        sys.exit(1)

    # Step 1: Verify archive
    print("Verifying backup...")
    manifest, err = _read_manifest_from_archive(backup_file)
    if err:
        print(f"Error: {err}")
        sys.exit(1)
    
    verified, verify_msg = _verify_archive(backup_file, manifest)
    if not verified:
        print(f"Error: Verification failed: {verify_msg}")
        print("The backup may be corrupted. Restore aborted.")
        sys.exit(1)
    print(f"Verification: OK ({manifest.get('file_count', 0)} files verified)")
    
    # Step 2: Show contents
    print()
    _list_archive_contents(backup_file, manifest)
    
    # Step 3: Dry run handling
    if dry_run:
        print("\nDry run complete. No changes were made.")
        return
    
    # Step 4: Confirmation
    if not force:
        print(f"\nThis will stop the server and restore {manifest.get('file_count', 0)} files.")
        response = input("Continue? [y/N] ").strip().lower()
        if response not in ("y", "yes"):
            print("Restore cancelled.")
            return
    
    # Step 5: Extract to staging
    staging_dir = tempfile.mkdtemp(prefix="evonic-restore-")
    print(f"\nExtracting to staging: {staging_dir}")
    
    try:
        with tarfile.open(backup_file, "r:*") as tar:
            _safe_extract(tar, staging_dir)
        
        # Read manifest from staging
        manifest_path = None
        for root, dirs, files in os.walk(staging_dir):
            if "backup-manifest.json" in files:
                manifest_path = os.path.join(root, "backup-manifest.json")
                break
        
        if manifest_path is None:
            print("Error: No manifest found in extracted archive")
            sys.exit(1)
        
        with open(manifest_path, "r") as f:
            staged_manifest = _json.load(f)
        
        file_list = staged_manifest.get("files", [])
        
        # Step 6: Create rollback copies
        print("Creating rollback copies...")
        file_paths = [f["path"] for f in file_list if f["path"] != "backup-manifest.json"]
        rollbacks = _create_rollback_copies(file_paths)
        print(f"  {len(rollbacks)} rollback copies created")
        
        # Step 7: Stop server
        # Find the extracted manifest's source directory
        # The staging dir has the same structure as ROOT
        extract_root = staging_dir
        if manifest_path:
            extract_root = os.path.dirname(manifest_path)
        
        print("Stopping server...")
        stop_server()
        time.sleep(2)
        
        # Step 8: Restore files
        print(f"Restoring {len(file_paths)} files...")
        restored = 0
        skipped = 0
        for finfo in file_list:
            rel_path = finfo["path"]
            if rel_path == "backup-manifest.json":
                continue
            src = os.path.join(extract_root, rel_path)
            dst = os.path.join(ROOT, rel_path)
            if os.path.exists(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.copy2(src, dst)
                    restored += 1
                except Exception as e:
                    print(f"  Error restoring {rel_path}: {e}")
                    skipped += 1
        
        print(f"  {restored} files restored" + (f", {skipped} skipped" if skipped else ""))
        
        # Fixup avatar paths from absolute to relative for portability
        _fixup_avatar_paths()

        # Step 9: Post-restore validation
        print("Validating restored database...")
        valid, msg = _validate_restored_db()
        
        if not valid:
            print(f"ERROR: {msg}")
            print("Auto-rolling back restore...")
            _rollback_restore(rollbacks)
            print("Rollback complete. System is in pre-restore state.")
            sys.exit(1)
        
        print(f"  {msg}")
        
        # Cleanup rollback copies
        _cleanup_rollback_copies(rollbacks)
        
        # Step 10: Restart server
        if not no_restart:
            print("Restarting server...")
            start_server(daemon=True)
            time.sleep(3)
            
            # Health check
            pid = _get_pid()
            if _is_running(pid):
                print(f"Server restarted successfully (PID: {pid})")
            else:
                print("Warning: Server may not have started. Check 'evonic status'.")
        else:
            print("Server restart skipped (--no-restart). Run 'evonic start -d' to start.")
        
        print("\n  Restore complete!")
        
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verify command
# ---------------------------------------------------------------------------

def verify_command(backup_file):
    """Verify a backup archive's integrity against its manifest."""
    backup_file = os.path.abspath(backup_file)
    
    if not os.path.exists(backup_file):
        print(f"Error: Backup file not found: {backup_file}")
        sys.exit(1)
    
    print(f"Verifying backup: {backup_file}")
    print()
    
    manifest, err = _read_manifest_from_archive(backup_file)
    if err:
        print(f"ERROR: {err}")
        sys.exit(1)
    
    print(f"Backup metadata:")
    print(f"  Created:      {manifest.get('created_at', 'unknown')}")
    print(f"  Version:      {manifest.get('evonic_version', 'unknown')}")
    print(f"  Files:        {manifest.get('file_count', 0)}")
    print(f"  Total size:   {manifest.get('total_size_bytes', 0):,} bytes")
    print(f"  Archive SHA:  {manifest.get('archive_sha256', 'not present')}")
    print()
    
    verified, msg = _verify_archive(backup_file, manifest)
    
    if verified:
        print("VERIFICATION PASSED")
        print(f"All {manifest.get('file_count', 0)} files verified.")
    else:
        print(f"VERIFICATION FAILED: {msg}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# List command
# ---------------------------------------------------------------------------

def list_command(backup_file):
    """List contents of a backup archive."""
    backup_file = os.path.abspath(backup_file)
    
    if not os.path.exists(backup_file):
        print(f"Error: Backup file not found: {backup_file}")
        sys.exit(1)
    
    manifest, err = _read_manifest_from_archive(backup_file)
    if err:
        print(f"Error: {err}")
        sys.exit(1)
    
    _list_archive_contents(backup_file, manifest)
