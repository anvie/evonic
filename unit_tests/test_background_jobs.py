"""Tests for background job parsing and the per-turn context block."""
import threading
import time

import pytest

from backend.agent_runtime import background_jobs as bgmod
from backend.agent_runtime.background_jobs import (
    background_jobs, build_context_block, parse_manual_spawn)


@pytest.fixture(autouse=True)
def clean_registry():
    _reset_registry()
    yield
    _reset_registry()


def _reset_registry():
    background_jobs._jobs.clear()
    background_jobs._counter = 0
    background_jobs._loaded = False


@pytest.fixture(autouse=True)
def no_monitors(monkeypatch):
    """Keep the scheduler out of these tests — monitors are covered elsewhere."""
    from backend.agent_runtime import monitors
    monkeypatch.setattr(monitors, 'monitored_job_ids', lambda a, s: set())


_counter = iter(range(1000))


def _job(command='sleep 100', session_id='sess-bg'):
    # Distinct session_name per job — register() dedups on it (same tmux
    # session name means the same spawn re-run).
    return background_jobs.register(
        session_id=session_id, session_name=f'tmux-{next(_counter)}',
        log_file='', pid_file='', command=command, kind='tmux')


# ---------------------------------------------------------------------------
# parse_manual_spawn — shell metacharacters inside quotes are part of the command
# ---------------------------------------------------------------------------

def test_tmux_command_keeps_quoted_metacharacters():
    script = ('tmux new-session -d -s entry "export PATH=/opt/bin:$PATH; '
              'cd /srv/app && npm start 2>&1 | tee /tmp/app.log"')
    spawn = parse_manual_spawn(script)
    assert spawn['session_name'] == 'entry'
    assert spawn['command'] == script  # nothing lost


def test_tmux_command_still_stops_at_unquoted_separator():
    spawn = parse_manual_spawn('tmux new-session -d -s foo "echo hi"; echo after')
    assert spawn['command'] == 'tmux new-session -d -s foo "echo hi"'


def test_tmux_command_stops_at_newline_and_ampersand():
    assert parse_manual_spawn(
        'tmux new-session -d -s foo "a"\necho after')['command'].endswith('"a"')
    assert parse_manual_spawn(
        'tmux new-session -d -s foo "a" && echo x')['command'].endswith('"a"')


def test_screen_command_keeps_quoted_semicolon():
    spawn = parse_manual_spawn("screen -dmS job bash -c 'x; y'")
    assert spawn['command'] == "screen -dmS job bash -c 'x; y'"


def test_non_detached_tmux_is_not_a_background_spawn():
    assert parse_manual_spawn('tmux new-session -s foo "echo hi"') is None


# ---------------------------------------------------------------------------
# build_context_block
# ---------------------------------------------------------------------------

def test_no_running_jobs_costs_nothing():
    assert build_context_block('sess-bg', 'agent-1') == ''


def test_finished_jobs_are_not_listed():
    j = _job()
    background_jobs.mark_finished(j.job_id, 'done', 0)
    assert build_context_block('sess-bg', 'agent-1') == ''


def test_block_lists_running_jobs_with_id_and_flag():
    j = _job(command='tmux new-session -d -s build "npm run build"')
    block = build_context_block('sess-bg', 'agent-1')
    assert '## Background Processes' in block
    assert '1 process you started is still running' in block
    assert f'`{j.job_id}`' in block
    assert 'unmonitored' in block
    assert 'npm run build' in block


def test_other_sessions_are_excluded():
    _job(session_id='other')
    assert build_context_block('sess-bg', 'agent-1') == ''


def test_stop_for_session_uses_only_owned_jobs():
    owned = _job(command='sleep 100')
    other = _job(session_id='other', command='sleep 200')
    calls = []

    def runner(script):
        calls.append(script)
        return {'exit_code': 0}

    stopped = background_jobs.stop_for_session('sess-bg', runner)
    assert stopped == [owned.job_id]
    assert owned.status == 'stopped'
    assert other.status == 'running'
    assert 'sleep 100' not in calls[0]


def test_stop_for_session_kills_tmux_session_by_name():
    job = _job(command='sleep 100')
    calls = []

    def runner(script):
        calls.append(script)
        return {'exit_code': 0}

    stopped = background_jobs.stop_for_session('sess-bg', runner)
    assert stopped == [job.job_id]
    assert f'tmux kill-session -t {job.session_name}' in calls[0]


def test_stop_job_stops_only_the_requested_job():
    first = _job(command='sleep 100')
    second = _job(command='sleep 200')
    calls = []

    def runner(script):
        calls.append(script)
        return {'exit_code': 0}

    assert background_jobs.stop_job(first.job_id, runner) is True
    assert first.status == 'stopped'
    assert second.status == 'running'
    assert len(calls) == 1
    assert f'tmux kill-session -t {first.session_name}' in calls[0]
    assert second.session_name not in calls[0]


def test_stop_job_unknown_or_finished_returns_false():
    calls = []

    def runner(script):
        calls.append(script)
        return {'exit_code': 0}

    assert background_jobs.stop_job('job9999', runner) is False
    job = _job()
    background_jobs.mark_finished(job.job_id, 'done', 0)
    assert background_jobs.stop_job(job.job_id, runner) is False
    assert calls == []


def test_stop_job_runner_error_keeps_job_running():
    job = _job()

    def runner(script):
        return {'error': 'backend down'}

    assert background_jobs.stop_job(job.job_id, runner) is False
    assert job.status == 'running'


def test_stop_job_without_kill_target_still_marks_stopped():
    # A job with no tmux/screen name, pid file, or pgrep pattern has nothing
    # to kill — the registry entry is still closed out.
    job = background_jobs.register(
        session_id='sess-bg', session_name='', log_file='', pid_file='',
        command='ghost', kind='tmux')
    calls = []

    def runner(script):
        calls.append(script)
        return {'exit_code': 0}

    assert background_jobs.stop_job(job.job_id, runner) is True
    assert job.status == 'stopped'
    assert calls == []


def test_monitored_jobs_are_flagged(monkeypatch):
    from backend.agent_runtime import monitors
    j = _job()
    monkeypatch.setattr(monitors, 'monitored_job_ids', lambda a, s: {j.job_id})
    block = build_context_block('sess-bg', 'agent-1')
    assert 'monitored' in block
    assert 'unmonitored' not in block


def test_long_commands_are_truncated_to_one_line():
    _job(command='tmux new-session -d -s x "' + 'y' * 300 + '"')
    block = build_context_block('sess-bg', 'agent-1')
    line = next(ln for ln in block.splitlines() if ln.startswith('- `'))
    assert len(line) < 120
    assert line.endswith('…')


def test_job_list_is_capped():
    for i in range(12):
        _job(command=f'cmd-{i}')
    block = build_context_block('sess-bg', 'agent-1')
    assert block.count('\n- `') == bgmod._MAX_IN_CONTEXT
    assert '…and 4 more' in block
    assert '12 processes you started are still running' in block


def test_stale_running_job_is_still_reported_until_refreshed():
    """The block reflects recorded status, not live truth — documented tradeoff."""
    _job()
    assert 'still running' in build_context_block('sess-bg', 'agent-1')


# ---------------------------------------------------------------------------
# refresh_statuses_async — the throttle that keeps the polled panel honest
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_refresh_state():
    bgmod._last_refresh.clear()
    bgmod._refresh_inflight.clear()
    bgmod._probe_failures.clear()
    yield
    bgmod._last_refresh.clear()
    bgmod._refresh_inflight.clear()
    bgmod._probe_failures.clear()


def _count_refreshes(monkeypatch):
    calls = []
    done = threading.Event()

    def fake(session_id, agent):
        calls.append(session_id)
        done.set()

    monkeypatch.setattr(bgmod, 'refresh_statuses', fake)
    return calls, done


def test_async_refresh_noop_without_running_jobs(monkeypatch):
    calls, _ = _count_refreshes(monkeypatch)
    bgmod.refresh_statuses_async('sess-bg', {})
    assert calls == []


def test_async_refresh_runs_in_background(monkeypatch):
    _job()
    calls, done = _count_refreshes(monkeypatch)
    bgmod.refresh_statuses_async('sess-bg', {})
    assert done.wait(2), 'refresh thread did not run'
    assert calls == ['sess-bg']


def test_async_refresh_is_throttled(monkeypatch):
    _job()
    calls, done = _count_refreshes(monkeypatch)
    bgmod.refresh_statuses_async('sess-bg', {}, max_age=60)
    assert done.wait(2)
    for _ in range(5):  # a browser polling every second
        bgmod.refresh_statuses_async('sess-bg', {}, max_age=60)
    assert calls == ['sess-bg'], 'throttle let extra probes through'


def test_async_refresh_clears_inflight_on_failure(monkeypatch):
    _job()
    started = threading.Event()

    def boom(session_id, agent):
        started.set()
        raise RuntimeError('backend down')

    monkeypatch.setattr(bgmod, 'refresh_statuses', boom)
    bgmod.refresh_statuses_async('sess-bg', {})
    assert started.wait(2)
    for _ in range(20):
        if 'sess-bg' not in bgmod._refresh_inflight:
            break
        time.sleep(0.05)
    assert 'sess-bg' not in bgmod._refresh_inflight


def test_exited_job_drops_off_after_refresh(monkeypatch):
    """End to end: a probe reporting DONE clears the job from list and block."""
    alive = _job(command='tmux new-session -d -s alive "sleep 999"')
    dead = _job(command='tmux new-session -d -s dead "make"')

    class _Backend:
        def run_bash(self, script, timeout, ctx):
            return {'stdout': f'{alive.job_id}:RUNNING\n{dead.job_id}:DONE\n'}

    from backend.tools.lib import exec_backend
    monkeypatch.setattr(exec_backend.registry, 'get_backend',
                        lambda s, a: _Backend())

    bgmod.refresh_statuses('sess-bg', {})

    running = {j.job_id for j in background_jobs.running_for_session('sess-bg')}
    assert running == {alive.job_id}
    assert background_jobs.get(dead.job_id).status == 'done'

    block = build_context_block('sess-bg', 'agent-1')
    assert 'sleep 999' in block
    assert 'make' not in block


def test_monitor_lookup_failure_does_not_break_the_block(monkeypatch):
    from backend.agent_runtime import monitors
    _job()

    def boom(a, s):
        raise RuntimeError('scheduler down')

    monkeypatch.setattr(monitors, 'monitored_job_ids', boom)
    assert '## Background Processes' in build_context_block('sess-bg', 'agent-1')


# ---------------------------------------------------------------------------
# Persistence — jobs survive a restart (registry rebuilt from the DB)
# ---------------------------------------------------------------------------

def _restart():
    """Simulate a process restart: drop in-memory state, keep the DB."""
    _reset_registry()


def test_registered_job_is_reloaded_after_restart():
    j = background_jobs.register(
        session_id='sess-bg', session_name='tmux-keep', log_file='/tmp/k.log',
        pid_file='/tmp/k.pid', command='sleep 300', kind='tmux',
        backend_ctx={'workspace': '/w'})
    _restart()
    got = background_jobs.get(j.job_id)
    assert got is not None
    assert (got.session_id, got.session_name, got.log_file, got.command, got.kind) == \
        ('sess-bg', 'tmux-keep', '/tmp/k.log', 'sleep 300', 'tmux')
    assert got.backend_ctx == {'workspace': '/w'}
    assert got.status == 'running'
    assert [x.job_id for x in background_jobs.running_for_session('sess-bg')] == [j.job_id]


def test_finished_status_is_persisted():
    j = _job()
    background_jobs.mark_finished(j.job_id, 'done', 0)
    _restart()
    got = background_jobs.get(j.job_id)
    assert (got.status, got.exit_code) == ('done', 0)
    assert got.finished_at is not None
    assert background_jobs.running_for_session('sess-bg') == []


def test_pruned_jobs_are_deleted_from_db():
    from models.db import db
    first = _job()
    background_jobs.mark_finished(first.job_id, 'done', 0)
    for _ in range(bgmod._MAX_FINISHED_PER_SESSION):
        j = _job()
        background_jobs.mark_finished(j.job_id, 'done', 0)
    assert background_jobs.get(first.job_id) is None
    assert first.job_id not in {r['job_id'] for r in db.list_background_jobs()}


def test_job_ids_do_not_restart_from_one_after_restart():
    ids = [_job().job_id for _ in range(3)]
    _restart()
    new = _job()
    assert new.job_id not in ids
    assert bgmod._job_number(new.job_id) == 4


def test_counter_skips_ids_referenced_by_monitors(monkeypatch):
    from models.db import db
    monkeypatch.setattr(db, 'get_schedules', lambda **kw: [{'action_config': {'job_id': 'job9'}}])
    assert _job().job_id == 'job10'


def test_db_failure_does_not_break_registration(monkeypatch):
    from models.db import db

    def boom(*a, **kw):
        raise RuntimeError('db down')
    monkeypatch.setattr(db, 'upsert_background_job', boom)
    j = _job()
    assert background_jobs.get(j.job_id) is j


# ---------------------------------------------------------------------------
# Stale "running" jobs (task #977) - probe identity, exactness and failure accounting
# ---------------------------------------------------------------------------

def _patch_backend(monkeypatch, run_bash, seen=None):
    class _Backend:
        def run_bash(self, script, timeout, ctx):
            return run_bash(script)

    def get_backend(session_id, agent):
        if seen is not None:
            seen.append(agent)
        return _Backend()

    from backend.tools.lib import exec_backend
    monkeypatch.setattr(exec_backend.registry, 'get_backend', get_backend)


def _tmux_job(name='tj', ctx=None):
    return background_jobs.register(
        session_id='sess-bg', session_name=name, log_file='', pid_file='',
        command=f'tmux new-session -d -s {name} "sleep 1"', kind='tmux',
        backend_ctx=ctx)


def test_tmux_probe_matches_session_name_exactly():
    script = bgmod.build_manual_status_script('tmux', 'build', '', '')
    assert 'has-session -t =build' in script


def test_screen_probe_is_anchored_and_escaped():
    script = bgmod.build_manual_status_script('screen', 'my.job', '', '')
    assert 'grep -qE' in script
    assert r'my\.job[[:space:]]' in script


def test_nohup_pgrep_probe_quotes_single_quotes():
    script = bgmod.build_manual_status_script('nohup', '', '', "it's a cmd")
    assert "'it'\\''s a cmd'" in script


def test_real_tmux_prefix_does_not_keep_dead_job_running(tmp_path):
    """A live 'build2' session must not make a dead 'build' job read RUNNING."""
    import os
    import shutil
    import subprocess
    binary = shutil.which('tmux')
    if not binary:
        pytest.skip('tmux not installed')
    # Keep the Unix socket name within the platform limit, even under a long TMPDIR.
    sock = './tmux.sock'
    env = {'PATH': os.path.dirname(binary) + os.pathsep + os.defpath, 'HOME': str(tmp_path)}

    def tmux(*args):
        return subprocess.run(['tmux', '-S', sock, *args], env=env, cwd=tmp_path,
                              capture_output=True, text=True)

    def probe(name):
        script = bgmod.build_manual_status_script('tmux', name, '', '')
        script = script.replace('tmux ', f'tmux -S {sock} ', 1)
        return subprocess.run(['bash', '-c', script], env=env, cwd=tmp_path,
                              capture_output=True, text=True).stdout.strip()

    try:
        assert tmux('new-session', '-d', '-s', 'build2', 'sleep 30').returncode == 0
        assert probe('build2') == 'RUNNING'
        assert probe('build') == 'DONE'
        tmux('kill-session', '-t', '=build2')
        assert probe('build2') == 'DONE'
    finally:
        tmux('kill-server')


def test_refresh_probes_in_the_spawn_time_sandbox(monkeypatch):
    ctx = {'sandbox_enabled': 1, 'workplace_id': None, 'workspace': '/ws/spawn',
           'is_subagent': False, 'is_explorer': False, 'run_as_user': None,
           'agent_name': 'x'}
    job = _tmux_job('ctxjob', ctx=ctx)
    seen = []
    _patch_backend(monkeypatch, lambda s: {'stdout': f'{job.job_id}:RUNNING\n'}, seen)
    bgmod.refresh_statuses('sess-bg', {'agent_id': 'a1', 'workspace': '/ws/raw'})
    assert seen and seen[0]['workspace'] == '/ws/spawn'
    assert seen[0]['agent_id'] == 'a1'


def test_jobs_with_different_sandboxes_are_probed_separately(monkeypatch):
    a = _tmux_job('ja', ctx={'workspace': '/ws/a'})
    b = _tmux_job('jb', ctx={'workspace': '/ws/b'})
    seen = []
    _patch_backend(monkeypatch, lambda s: {'stdout': ''}, seen)
    bgmod.refresh_statuses('sess-bg', {})
    assert sorted(x['workspace'] for x in seen) == ['/ws/a', '/ws/b']
    assert a.status == b.status == 'running'  # one blip does not end a job


def _fail_probes(monkeypatch, n, min_span=0.0, result=None, raises=False):
    monkeypatch.setattr(bgmod, '_PROBE_FAIL_MIN_SPAN', min_span)
    if raises:
        from backend.tools.lib import exec_backend

        def boom(s, a):
            raise RuntimeError('sandbox stopped')
        monkeypatch.setattr(exec_backend.registry, 'get_backend', boom)
    else:
        _patch_backend(monkeypatch, lambda s: result or {'error': 'container gone'})
    for _ in range(n):
        bgmod.refresh_statuses('sess-bg', {})


def test_single_probe_failure_keeps_job_running(monkeypatch):
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT - 1)
    assert background_jobs.get(job.job_id).status == 'running'


def test_repeated_backend_errors_mark_job_unknown(monkeypatch):
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT, raises=True)
    j = background_jobs.get(job.job_id)
    assert j.status == 'unknown'
    assert j.finished_at is not None
    assert background_jobs.running_for_session('sess-bg') == []


def test_repeated_error_dicts_mark_job_unknown(monkeypatch):
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT)
    assert background_jobs.get(job.job_id).status == 'unknown'


def test_failures_must_span_the_minimum_window(monkeypatch):
    """A burst of fast failures (e.g. rapid polling) must not condemn a job."""
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT + 2, min_span=3600.0)
    assert background_jobs.get(job.job_id).status == 'running'


def test_successful_probe_resets_failure_count(monkeypatch):
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT - 1)
    _patch_backend(monkeypatch, lambda s: {'stdout': f'{job.job_id}:RUNNING\n'})
    bgmod.refresh_statuses('sess-bg', {})
    assert job.job_id not in bgmod._probe_failures
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT - 1)
    assert background_jobs.get(job.job_id).status == 'running'


def test_missing_probe_line_counts_as_failure(monkeypatch):
    job = _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT, result={'stdout': ''})
    assert background_jobs.get(job.job_id).status == 'unknown'


def test_unknown_job_is_not_listed_as_running_in_context(monkeypatch):
    _tmux_job()
    _fail_probes(monkeypatch, bgmod._PROBE_FAIL_LIMIT)
    assert build_context_block('sess-bg', 'agent-1') == ''
