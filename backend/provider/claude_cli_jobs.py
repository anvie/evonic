"""Detached ``claude -p`` jobs, run inside tmux.

The provider used to hold one ``subprocess.run`` per completion, which capped a
call at a fixed wall-clock timeout and showed nothing while the model was
thinking.  A Claude subscription turn can legitimately deliberate for many
minutes, so the CLI now runs detached in a tmux session while the caller tails
its ``--output-format stream-json`` file:

* a job survives an Evonic restart; the CLI keeps writing to ``out.jsonl``
* the caller sees every event as it happens (thinking tokens included)
* a stalled job is killed by *idle* timeout, not by a fixed wall clock
* the tmux session can be killed instantly on cancel

Job layout (``/tmp/evonic-claude/<job_id>/``)::

    argv.json    full CLI argv (no shell quoting involved)
    env.json     extra environment for the child
    stdin.txt    transcript handed to the CLI
    out.jsonl    stdout (stream-json events)
    err.log      stderr
    exit         exit code, written when the CLI ends
    meta.json    pid, tmux session, model, start time

Nothing is scraped from the tmux pane: output is read from ``out.jsonl``.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

JOB_ROOT = os.environ.get("EVONIC_CLAUDE_CLI_JOB_ROOT", "/tmp/evonic-claude")
SESSION_PREFIX = "evonic-cc-"
LAUNCHER = "launcher.py"

# repo root (…/backend/provider/claude_cli_jobs.py -> …), where scripts/ lives
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# How long a job directory is kept after it finished (the reaper removes it).
KEEP_FINISHED_JOB_SECONDS = 24 * 3600
POLL_INTERVAL = 0.15

# Jobs running in this process (job id -> handle).  A caller that is no longer waiting for a job (its
# turn was stopped) cannot reach it otherwise; /stop needs exactly that, so it never has to wait for
# the idle or wall timeout of a model that keeps generating.
_LIVE: Dict[str, Dict[str, Any]] = {}
_LIVE_LOCK = threading.Lock()

_LAUNCHER_SOURCE = '''\
import json, os, subprocess, sys

job = sys.argv[1]
with open(os.path.join(job, "argv.json"), encoding="utf-8") as fh:
    argv = json.load(fh)
env = dict(os.environ)
try:
    with open(os.path.join(job, "env.json"), encoding="utf-8") as fh:
        env.update(json.load(fh))
except OSError:
    pass
code = -1
try:
    with open(os.path.join(job, "stdin.txt"), "rb") as stdin, \\
         open(os.path.join(job, "out.jsonl"), "w", encoding="utf-8", buffering=1) as out, \\
         open(os.path.join(job, "err.log"), "w", encoding="utf-8", buffering=1) as err:
        proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=err, env=env)
        try:
            meta_path = os.path.join(job, "meta.json")
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
            meta["pid"] = proc.pid
            with open(meta_path, "w", encoding="utf-8") as fh:
                json.dump(meta, fh)
        except OSError:
            pass
        code = proc.wait()
except Exception as exc:  # noqa: BLE001 - the exit file must always be written
    code = -1
    try:
        with open(os.path.join(job, "err.log"), "a", encoding="utf-8") as err:
            err.write("launcher error: %r\\n" % (exc,))
    except OSError:
        pass
finally:
    try:
        with open(os.path.join(job, "exit"), "w", encoding="utf-8") as fh:
            fh.write(str(code))
    except OSError:
        pass
'''


def tmux_available() -> bool:
    return bool(shutil.which("tmux"))


def _run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=15, **kwargs)


def new_job(*, argv: List[str], stdin_text: str, env: Optional[Dict[str, str]] = None,
            model: str = "", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Materialise a job directory. Returns its handle (a plain dict)."""
    job_id = uuid.uuid4().hex[:12]
    path = os.path.join(JOB_ROOT, job_id)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "argv.json"), "w", encoding="utf-8") as fh:
        json.dump(argv, fh, ensure_ascii=False)
    with open(os.path.join(path, "env.json"), "w", encoding="utf-8") as fh:
        json.dump(env or {}, fh)
    with open(os.path.join(path, "stdin.txt"), "w", encoding="utf-8") as fh:
        fh.write(stdin_text)
    with open(os.path.join(path, "out.jsonl"), "w", encoding="utf-8") as fh:
        fh.write("")
    with open(os.path.join(path, "err.log"), "w", encoding="utf-8") as fh:
        fh.write("")
    with open(os.path.join(path, LAUNCHER), "w", encoding="utf-8") as fh:
        fh.write(_LAUNCHER_SOURCE)
    info = {
        "id": job_id,
        "path": path,
        "session": SESSION_PREFIX + job_id,
        "model": model,
        "started_at": time.time(),
        "cwd": os.getcwd(),
    }
    info.update(meta or {})
    with open(os.path.join(path, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh)
    return info


def start(job: Dict[str, Any], cwd: str) -> None:
    """Launch the job's launcher script inside a detached tmux session."""
    launcher = os.path.join(job["path"], LAUNCHER)
    # sys.executable, not "python3": the tmux server may hold a different PATH.
    proc = _run(["tmux", "new-session", "-d", "-s", job["session"], "-n", "job",
                 sys.executable or "python3", launcher, job["path"]], cwd=cwd)
    if proc.returncode != 0:
        raise OSError(f"tmux new-session failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    _add_log_window(job, cwd)
    _register(job)


def _add_log_window(job: Dict[str, Any], cwd: str) -> None:
    """Give the session a read-only ``log`` window and make it the one you land on.

    The job window stays blank on purpose: the CLI's stdout goes to ``out.jsonl``,
    not to the terminal (nothing is scraped from the pane).  Attaching without this
    window therefore shows an empty screen, which looks like a hung job.  The window
    renders the same file through ``scripts/claude_jobs.py`` and exits when the job
    writes its exit code, so it never keeps the session alive on its own.
    """
    monitor = os.path.join(_REPO_ROOT, "scripts", "claude_jobs.py")
    if not os.path.exists(monitor):
        return
    try:
        made = _run(["tmux", "new-window", "-d", "-t", job["session"], "-n", "log",
                     sys.executable or "python3", monitor, "watch", str(job["id"]),
                     "--exit-on-finish"], cwd=cwd)
        if made.returncode == 0:
            _run(["tmux", "select-window", "-t", job["session"] + ":log"])
    except Exception:  # noqa: BLE001 - a missing monitor must never fail a call
        pass


def cancel(job: Dict[str, Any]) -> None:
    """Kill the job's tmux session (and its process group) immediately."""
    try:
        _run(["tmux", "kill-session", "-t", job["session"]])
    except Exception:  # noqa: BLE001 - best effort
        pass
    try:
        with open(os.path.join(job["path"], "meta.json"), encoding="utf-8") as fh:
            pid = int(json.load(fh).get("pid") or 0)
    except (OSError, ValueError, TypeError):
        pid = 0
    if pid > 0:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def _register(job: Dict[str, Any]) -> None:
    with _LIVE_LOCK:
        _LIVE[job["id"]] = job


def _unregister(job: Dict[str, Any]) -> None:
    with _LIVE_LOCK:
        _LIVE.pop(job.get("id"), None)


def _cancel_where(match: Callable[[Dict[str, Any]], bool]) -> int:
    with _LIVE_LOCK:
        found = [job for job in _LIVE.values() if match(job)]
        for job in found:
            _LIVE.pop(job.get("id"), None)
    for job in found:
        cancel(job)
    return len(found)


def cancel_for_session(session_id: str) -> int:
    """Kill every detached CLI call running for a chat session; returns how many."""
    if not session_id:
        return 0
    return _cancel_where(lambda job: job.get("session_id") == session_id)


def cancel_for_agent(agent_id: str, session_id: Optional[str] = None) -> int:
    """Kill every detached CLI call running for an agent, or for one of its sessions."""
    if not agent_id:
        return 0
    return _cancel_where(lambda job: job.get("agent_id") == agent_id
                         and (session_id is None or job.get("session_id") == session_id))


def _read_exit(path: str) -> Optional[int]:
    try:
        with open(os.path.join(path, "exit"), encoding="utf-8") as fh:
            return int((fh.read() or "").strip())
    except (OSError, ValueError):
        return None


def _session_alive(job: Dict[str, Any]) -> bool:
    """Alive unless both the CLI process and the tmux session are gone.

    The process check comes first: ``tmux has-session`` can fail transiently
    (server busy, socket hiccup) and a single false negative used to kill a
    healthy job mid-thought.
    """
    try:
        with open(os.path.join(job["path"], "meta.json"), encoding="utf-8") as fh:
            pid = int(json.load(fh).get("pid") or 0)
    except (OSError, ValueError, TypeError):
        pid = 0
    if pid > 0:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            pass
    try:
        proc = _run(["tmux", "has-session", "-t", job["session"]])
        return proc.returncode == 0
    except Exception:  # noqa: BLE001 - treat "cannot ask" as alive, the idle timeout covers it
        return True


def _read_new(handle, offset: int) -> tuple:
    handle.seek(offset)
    chunk = handle.read()
    return chunk, offset + len(chunk)


def run(job: Dict[str, Any], *, on_event: Callable[[Dict[str, Any]], Any],
        idle_timeout: float = 120.0, wall_timeout: float = 1800.0,
        is_cancelled: Optional[Callable[[], bool]] = None,
        poll: float = POLL_INTERVAL) -> Dict[str, Any]:
    """Start the job and wait for its result, tailing ``out.jsonl``.

    ``on_event`` receives every parsed JSON event and may return ``True`` to stop
    waiting early (the caller saw its ``result`` event).  Returns a dict with
    ``stdout``, ``stderr``, ``returncode``, ``timed_out``, ``cancelled``,
    ``duration_ms`` and ``events``.
    """
    started = time.time()
    out_path = os.path.join(job["path"], "out.jsonl")
    err_path = os.path.join(job["path"], "err.log")
    offset = 0
    partial = ""
    events = 0
    last_activity = started
    dead_polls = 0
    timed_out = False
    stopped_early = False
    cancelled = False

    with open(out_path, encoding="utf-8", errors="replace") as handle:
        while True:
            chunk, offset = _read_new(handle, offset)
            if chunk:
                partial += chunk
                *lines, partial = partial.split("\n")
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    events += 1
                    last_activity = time.time()
                    try:
                        if on_event(event) is True:
                            stopped_early = True
                    except Exception:  # noqa: BLE001 - a bad consumer must not kill the job
                        pass
                if stopped_early:
                    break

            now = time.time()
            if is_cancelled and is_cancelled():
                cancelled = True
                break
            exit_code = _read_exit(job["path"])
            if exit_code is not None and not chunk:
                # The CLI finished; give the file one more read then stop.
                chunk, offset = _read_new(handle, offset)
                if not chunk:
                    break
                continue
            if exit_code is None and now - last_activity > 2.0 and not _session_alive(job):
                # Nothing new and the CLI looks gone. Confirm on the next poll
                # before concluding it died without writing an exit file.
                dead_polls += 1
                if dead_polls >= 2:
                    chunk, offset = _read_new(handle, offset)
                    if not chunk:
                        break
                continue
            dead_polls = 0
            if now - last_activity > idle_timeout:
                timed_out = True
                break
            if now - started > wall_timeout:
                timed_out = True
                break
            time.sleep(poll)

        stdout = ""
        try:
            with open(out_path, encoding="utf-8", errors="replace") as fh:
                stdout = fh.read()
        except OSError:
            pass
        stderr = ""
        try:
            with open(err_path, encoding="utf-8", errors="replace") as fh:
                stderr = fh.read()
        except OSError:
            pass

    if stopped_early:
        # The result event is already in hand; give the launcher a moment to
        # record the exit code before the session is torn down.
        for _ in range(20):
            if _read_exit(job["path"]) is not None:
                break
            time.sleep(0.05)
    if cancelled or timed_out or (_read_exit(job["path"]) is None):
        cancel(job)
    _unregister(job)
    return {
        "stdout": stdout,
        "stderr": stderr,
        "returncode": _read_exit(job["path"]) or 0,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "stopped_early": stopped_early,
        "events": events,
        "duration_ms": int((time.time() - started) * 1000),
    }


def reap(*, wall_timeout: float = 1800.0, keep_seconds: float = KEEP_FINISHED_JOB_SECONDS) -> Dict[str, int]:
    """Kill tmux sessions left behind by a previous process and drop old job dirs."""
    killed = 0
    removed = 0
    now = time.time()
    if tmux_available():
        try:
            listing = _run(["tmux", "list-sessions", "-F", "#{session_name}"])
            names = [n.strip() for n in (listing.stdout or "").splitlines() if n.strip()]
        except Exception:  # noqa: BLE001 - no server running is the normal case
            names = []
        for name in names:
            if not name.startswith(SESSION_PREFIX):
                continue
            job_dir = os.path.join(JOB_ROOT, name[len(SESSION_PREFIX):])
            age = now - _mtime(job_dir)
            if age > wall_timeout:
                try:
                    _run(["tmux", "kill-session", "-t", name])
                    killed += 1
                except Exception:  # noqa: BLE001
                    pass
    try:
        entries = os.listdir(JOB_ROOT)
    except OSError:
        entries = []
    for entry in entries:
        path = os.path.join(JOB_ROOT, entry)
        if not os.path.isdir(path):
            continue
        if now - _mtime(path) > keep_seconds:
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return {"sessions_killed": killed, "jobs_removed": removed}


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0
