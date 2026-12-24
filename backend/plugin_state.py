"""In-memory state a plugin keeps across its own reloads.

A reload (install, update, enable, settings save) re-imports the plugin's modules, so their module-level
variables start empty again while threads of the previous import are still filling the old ones. State
that must outlive that (running jobs, dedupe sets, their locks) is asked for here instead:

    _jobs = keep(PLUGIN_ID, 'jobs', dict)
    _jobs_lock = keep(PLUGIN_ID, 'jobs_lock', threading.Lock)

The same object comes back on every import until the server process ends.
"""
import threading
from typing import Any, Callable

_kept: dict = {}
_lock = threading.Lock()


def keep(plugin_id: str, name: str, make: Callable[[], Any]) -> Any:
    """The plugin's object under ``name``; ``make()`` builds it the first time only."""
    with _lock:
        key = (plugin_id, name)
        if key not in _kept:
            _kept[key] = make()
        return _kept[key]
