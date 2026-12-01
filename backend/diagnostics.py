"""In-process stack dumps for a running server.

``py-spy`` needs ``ptrace`` on the target process. A hardened host refuses that
(``kernel.yama.ptrace_scope=1``) and profiling must not require root, which
leaves a spinning server un-diagnosable from the outside. Everything here runs
*inside* the process instead:

* :func:`install_signal_handler` — one ``SIGUSR1`` dumps every thread's Python
  stack to stderr (the PM2 error log) and leaves the process running.
* :func:`thread_stacks` — the same dump as data, for the admin endpoint.
"""

import faulthandler
import signal
import sys
import threading
import traceback

_installed = False


def install_signal_handler(signum: int = getattr(signal, "SIGUSR1", None)) -> bool:
    """Dump all thread stacks on ``SIGUSR1``. Returns False where unavailable.

    ``chain=False`` matters: the default action for ``SIGUSR1`` is to terminate
    the process, so chaining the previous handler would turn a diagnostic into a
    crash.
    """
    global _installed
    if _installed:
        return True
    if signum is None:
        return False
    try:
        faulthandler.register(signum, file=sys.stderr, all_threads=True, chain=False)
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False
    _installed = True
    return True


def thread_stacks(limit_frames: int = 25) -> list:
    """Every live thread's Python stack, newest frame last."""
    meta = {}
    for thread in threading.enumerate():
        meta[thread.ident] = {"name": thread.name, "daemon": thread.daemon}

    out = []
    for ident, frame in sys._current_frames().items():
        info = meta.get(ident, {"name": "?", "daemon": None})
        out.append({
            "thread_id": ident,
            "thread_name": info["name"],
            "daemon": info["daemon"],
            "stack": [line.rstrip("\n") for line in
                      traceback.format_stack(frame, limit=limit_frames)],
        })
    out.sort(key=lambda item: (item["thread_name"], item["thread_id"]))
    return out
