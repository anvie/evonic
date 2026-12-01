"""Detached claude-cli jobs: job directory, event tailing, idle timeout, reaper."""

import json
import os
import time
from unittest.mock import patch

import pytest

from backend.provider import claude_cli_jobs as jobs


@pytest.fixture()
def job_root(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOB_ROOT", str(tmp_path))
    return tmp_path


def _job(root, *, lines=(), exit_code=None, name="ab12cd34ef56"):
    path = root / name
    path.mkdir(parents=True)
    (path / "out.jsonl").write_text("".join(l + "\n" for l in lines), encoding="utf-8")
    (path / "err.log").write_text("", encoding="utf-8")
    if exit_code is not None:
        (path / "exit").write_text(str(exit_code), encoding="utf-8")
    (path / "meta.json").write_text(json.dumps({"id": name, "session": jobs.SESSION_PREFIX + name}),
                                    encoding="utf-8")
    return {"id": name, "path": str(path), "session": jobs.SESSION_PREFIX + name}


def test_new_job_writes_argv_stdin_and_launcher(job_root):
    job = jobs.new_job(argv=["claude", "-p", "--model", "m"], stdin_text="[user]\nhi\n",
                       env={"DISABLE_AUTO_COMPACT": "1"}, model="m")
    path = job["path"]
    assert os.path.isdir(path)
    assert json.load(open(os.path.join(path, "argv.json"))) == ["claude", "-p", "--model", "m"]
    assert open(os.path.join(path, "stdin.txt")).read() == "[user]\nhi\n"
    assert os.path.exists(os.path.join(path, jobs.LAUNCHER))
    assert json.load(open(os.path.join(path, "env.json")))["DISABLE_AUTO_COMPACT"] == "1"


def test_run_collects_events_and_stops_on_result(job_root):
    events = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}),
        json.dumps({"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 50}),
        json.dumps({"type": "result", "result": "done"}),
    ]
    job = _job(job_root, lines=events)
    seen = []

    outcome = jobs.run(job, on_event=lambda ev: seen.append(ev) or ev.get("type") == "result",
                       idle_timeout=30, wall_timeout=30)
    assert [e["type"] for e in seen] == ["system", "system", "result"]
    assert outcome["stopped_early"] is True
    assert outcome["timed_out"] is False
    assert '"result": "done"' in outcome["stdout"]


def test_run_returns_when_the_cli_exits_without_a_result(job_root):
    job = _job(job_root, lines=[json.dumps({"type": "system", "subtype": "init"})], exit_code=1)
    with patch.object(jobs, "cancel"):
        outcome = jobs.run(job, on_event=lambda ev: False, idle_timeout=30, wall_timeout=30)
    assert outcome["returncode"] == 1
    assert outcome["timed_out"] is False


def test_idle_timeout_fires_without_any_event(job_root):
    job = _job(job_root, lines=[])
    killed = []
    started = time.time()
    with patch.object(jobs, "cancel", side_effect=lambda j: killed.append(j["id"])), \
         patch.object(jobs, "_session_alive", return_value=True):
        outcome = jobs.run(job, on_event=lambda ev: False, idle_timeout=0.4, wall_timeout=30, poll=0.05)
    assert outcome["timed_out"] is True
    assert killed == [job["id"]]
    assert time.time() - started < 5


def test_wall_timeout_caps_a_chatty_job(job_root):
    # A job that keeps emitting events never trips the idle timeout; the wall
    # clock is the safety net.
    job = _job(job_root, lines=[])
    out = os.path.join(job["path"], "out.jsonl")

    def on_event(_ev):
        return False

    with patch.object(jobs, "cancel"), patch.object(jobs, "_session_alive", return_value=True):
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "system", "subtype": "thinking_tokens"}) + "\n")
        outcome = jobs.run(job, on_event=on_event, idle_timeout=30, wall_timeout=0.3, poll=0.05)
    assert outcome["timed_out"] is True


def test_cancel_stops_the_wait_immediately(job_root):
    job = _job(job_root, lines=[])
    state = {"flag": False}

    def on_event(_ev):
        state["flag"] = True
        return False

    def flip():
        time.sleep(0.1)
        state["flag"] = True

    import threading
    threading.Thread(target=flip, daemon=True).start()
    with patch.object(jobs, "cancel") as cancel, patch.object(jobs, "_session_alive", return_value=True):
        outcome = jobs.run(job, on_event=on_event, idle_timeout=30, wall_timeout=30, poll=0.05,
                           is_cancelled=lambda: state["flag"])
    assert outcome["cancelled"] is True
    assert cancel.called


def test_reaper_kills_old_sessions_and_removes_old_job_dirs(job_root):
    stale = _job(job_root, name="stale0000001")
    fresh = _job(job_root, name="fresh0000001")
    old = time.time() - 7200
    os.utime(stale["path"], (old, old))

    listing = "evonic-cc-stale0000001\nevonic-cc-fresh0000001\nunrelated-session\n"
    calls = []

    class _Proc:
        def __init__(self, out=""):
            self.stdout = out
            self.returncode = 0

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Proc(listing if "list-sessions" in cmd else "")

    with patch.object(jobs, "tmux_available", return_value=True), patch.object(jobs, "_run", side_effect=fake_run):
        result = jobs.reap(wall_timeout=1800, keep_seconds=3600)

    assert ["tmux", "kill-session", "-t", "evonic-cc-stale0000001"] in calls
    assert ["tmux", "kill-session", "-t", "evonic-cc-fresh0000001"] not in calls
    assert not os.path.isdir(stale["path"])
    assert os.path.isdir(fresh["path"])
    assert result["sessions_killed"] == 1
    assert result["jobs_removed"] == 1
