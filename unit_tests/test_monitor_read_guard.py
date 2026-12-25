"""Tests for the monitor-aware bash read guard.

A monitor already knows its target and its deadline, so a read-only poll of a
covered target does not need any "does this look like a poll?" heuristic: the
registry answers the question. These tests pin that behaviour with the scripts
from the incident that motivated it (session ``pbnu_sen-c572451f``: 22 of the 28
build-status reads touched the monitored ``fe-build.log`` directly) plus the
boundaries that must stay open — real work, unrelated files, expired monitors,
detached monitors, and other sessions/agents.

The 21 corpus scripts that read ``fe-build.log`` are reproduced verbatim from
that session, including their quoted ``\\|`` grep alternations and their
``$(ls -t … | head -1)`` npm-log lookups. The 22nd (#18) only probes the build
PID and the npm log directory, so a log monitor cannot cover it — it is pinned
below as an explicit "must stay allowed" case.
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from backend.agent_runtime import monitors                    # noqa: E402
from backend.agent_runtime.background_jobs import background_jobs  # noqa: E402
from backend.tools.lib import monitor_read_guard as guard     # noqa: E402

AGENT = {'agent_id': 'mr_test_agent', 'session_id': 'sess-mr', 'user_id': 'u1'}
LOG = '/tmp/evonic-pbnu_sen-scratchpad/fe-build.log'
NPM = '/home/pbnu/.npm/_logs'

# ---------------------------------------------------------------------------
# Corpus: the real build-status reads from the incident session
# ---------------------------------------------------------------------------
# Every entry here reads `fe-build.log`, the file monitor `mon-5d13c1f5` was
# watching with `log_match="BUILD_EXIT="` while the agent polled it 21 times.
INCIDENT_POLLS = [
    r'''grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; tail -4 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; tail -3 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; ps aux | grep -c "[n]ext build\|[n]pm install"''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Failed to compile\|Compiled successfully" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -10; tail -5 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Failed to compile\|Compiled successfully" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; ls -la /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules 2>/dev/null | head -2''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -4 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile\|Error:" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -3 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; ps -o etime,pcpu -p 874397 2>/dev/null''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''sleep 8; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-110''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-110''',
    r'''sleep 8; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100''',
    r'''sleep 8; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100''',
    r'''grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100; ps -o etime,pcpu -p 874397 2>/dev/null''',
    r'''sleep 9; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-90''',
    r'''sleep 9; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log''',
    r'''sleep 9; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; ps -o etime,pcpu -p 874397 2>/dev/null''',
    r'''sleep 9; grep -c "http fetch" /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1); grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -2; du -sh /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules''',
    r'''sleep 9; L=/home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1); wc -l $L; grep -n "NPM_EXIT\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -2''',
]

# Read #18 of the same run: PID + npm-log-directory probing only. The monitor
# watched `fe-build.log`, so neither read is covered by it \u2014 refusing here would
# be a false positive.
INCIDENT_PID_ONLY_POLL = (
    'ps -o etime,pcpu,stat -p 874397; ls -t /home/pbnu/.npm/_logs | head -1; '
    'du -sh /home/pbnu/code-repo/pbnu-digital/digital-correspondence/'
    'digital-correspondence-frontend/node_modules'
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated_monitors(monkeypatch):
    """Keep APScheduler out of it and never leak counters between tests."""
    from backend.scheduler import scheduler

    # These tests exercise active monitors. A live Docker probe would
    # immediately finish the synthetic job before we can inspect it.
    monkeypatch.setattr(monitors, 'run_probe_once', lambda *a: (None, 'test backend'))
    monkeypatch.setattr(scheduler, '_register_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_remove_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_update_next_run', lambda *a, **k: None)

    background_jobs._jobs.clear()
    guard.reset_read_counts()
    yield
    background_jobs._jobs.clear()
    guard.reset_read_counts()


def _attach_log_monitor(path=LOG, agent=AGENT, **kwargs):
    res = monitors.attach(
        agent, {'log_file': path}, {'log_match': 'BUILD_EXIT='},
        note='frontend build finished', **kwargs)
    assert 'error' not in res, res
    return res


def _attach_job_monitor(job, agent=AGENT, **kwargs):
    res = monitors.attach(agent, {'job_id': job.job_id}, {'on_exit': True}, **kwargs)
    assert 'error' not in res, res
    return res


def _set_deadline(monitor_id, seconds_from_now):
    """Move a monitor's deadline without touching the lifecycle."""
    from models.db import db

    schedule_id = monitor_id[4:] if monitor_id.startswith('mon-') else monitor_id
    cfg = db.get_schedule(schedule_id)['action_config']
    cfg['deadline_ts'] = time.time() + seconds_from_now
    db.update_schedule(schedule_id, action_config=cfg)


def _wrapper_job(log_file='/tmp/mr_build.log', pid_file='/tmp/mr_build.pid',
                 session_name='evonic_build_1'):
    return background_jobs.register(
        session_id='sess-mr', session_name=session_name, log_file=log_file,
        pid_file=pid_file, command='make -j4', kind='wrapper')


def _check(script, agent=AGENT):
    return guard.check_monitored_read(script, agent, agent.get('session_id'))


# ---------------------------------------------------------------------------
# THE acceptance criterion: an attached monitor refuses the first read
# ---------------------------------------------------------------------------

def test_first_read_of_a_monitored_log_is_refused():
    res = _attach_log_monitor()

    rejection = _check(f'tail -5 {LOG}')

    assert rejection is not None
    message = rejection['error']
    assert res['monitor_id'] in message            # which monitor
    assert LOG in message                          # which target
    assert 'read attempt #1' in message            # how many reads so far
    assert 'interval 30s' in message
    assert 'End your turn now' in message          # ending the turn is correct
    assert 'not abandonment' in message
    assert f'monitor(action="detach", monitor_id="{res["monitor_id"]}")' in message
    assert rejection['blocked_patterns'] == ['monitored_target']
    assert rejection['_safety']['mode'] == 'monitored_target'
    assert rejection['level'] == 'dangerous'


def test_the_nudge_counts_repeated_reads():
    _attach_log_monitor()

    first = _check(f'cat {LOG}')['error']
    second = _check(f'tail -3 {LOG}')['error']
    third = _check(f'grep -c x {LOG}')['error']

    assert 'read attempt #1' in first
    assert 'read attempt #2' in second
    assert 'read attempt #3' in third


def test_nudge_carries_the_attach_note_and_deadline():
    _attach_log_monitor(interval=60, expires_in=7200)

    message = _check(f'head -4 {LOG}')['error']
    assert 'You attached it with the note: frontend build finished' in message
    assert 'interval 60s' in message
    assert 'min left' in message


@pytest.mark.parametrize('script', INCIDENT_POLLS)
def test_every_real_incident_poll_is_refused(script):
    """21 of the 28 build-status reads in `pbnu_sen-c572451f` read the log."""
    _attach_log_monitor()
    rejection = _check(script)
    assert rejection is not None, script
    assert 'already watched' in rejection['error']


@pytest.mark.parametrize('script', [
    r'''grep -n "NPM_EXIT\|BUILD_EXIT\|Compiled successfully" /tmp/mr/fe.log''',
    'tail -5 /tmp/mr/fe.log',
    'tail -n 20 /tmp/mr/fe.log',
    'cat /tmp/mr/fe.log',
    'head -20 /tmp/mr/fe.log',
    'sed -n "1,40p" /tmp/mr/fe.log',
    'wc -l /tmp/mr/fe.log',
    'stat /tmp/mr/fe.log',
    'grep -c BUILD_EXIT /tmp/mr/fe.log | tail -2',
    'sleep 9; tail -5 /tmp/mr/fe.log',
    'ls -l /tmp/mr/fe.log',
    # newest-file idioms: the path only exists at runtime
    'tail -1 /tmp/mr/$(ls -t /tmp/mr | head -1)',
    'tail -1 "$(ls -t /tmp/mr | head -1)"',
    'L=/tmp/mr/$(ls -t /tmp/mr | head -1); wc -l $L',
    'L=$(ls -t /tmp/mr | head -1); tail -2 $L',
    # the agent already cd-ed into the directory and used the bare name
    'cd /tmp/mr && tail -5 fe.log',
    'cd /tmp && tail -5 mr/fe.log',
])
def test_read_forms_are_caught(script):
    _attach_log_monitor(path='/tmp/mr/fe.log')
    assert _check(script) is not None, script


def test_a_short_wait_before_the_read_does_not_hide_the_poll():
    _attach_log_monitor()
    assert _check(f'sleep 9; tail -1 {LOG}') is not None


# ---------------------------------------------------------------------------
# Job monitors
# ---------------------------------------------------------------------------

def test_job_monitor_covers_its_log_pid_file_and_session():
    job = _wrapper_job()
    _attach_job_monitor(job)

    assert _check('tail -5 /tmp/mr_build.log') is not None      # its log
    assert _check('cat /tmp/mr_build.pid') is not None          # its pid file
    assert _check('tmux capture-pane -p -t evonic_build_1') is not None
    assert _check('pgrep -f evonic_build_1') is not None


def test_job_monitor_covers_a_targeted_pid_probe():
    job = _wrapper_job()
    _attach_job_monitor(job)

    # `ps -o etime -p <pid>` is the classic "is it hung?" poll. With exactly one
    # job monitor in the session there is no other job it could be about.
    assert _check('ps -o etime,pcpu -p 874397 2>/dev/null') is not None


def test_pid_probe_is_not_attributed_when_two_jobs_are_watched():
    first = _wrapper_job(log_file='/tmp/a.log', pid_file='/tmp/a.pid',
                         session_name='build_a')
    second = _wrapper_job(log_file='/tmp/b.log', pid_file='/tmp/b.pid',
                          session_name='build_b')
    _attach_job_monitor(first)
    _attach_job_monitor(second)

    # Ambiguous: two jobs could own that pid, so the guard stays quiet.
    assert _check('ps -o etime,pcpu -p 874397') is None


# ---------------------------------------------------------------------------
# Boundaries: real work and unrelated reads must never be refused
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('script', [
    'git status --short',
    'git add -A && git commit -m "wip"',
    'make -j4',
    'npm ci',
    'python3 - <<\'PY\'\nprint("hi")\nPY',
    'grep -rn "TODO" src/',
    'docker compose up -d',
    'for i in 1 2 3; do echo $i; done',
    'sed -i "s/a/b/" /tmp/mr/fe.log',
    f'echo done > {LOG}',
    f'tail -f {LOG} &',
    'ps aux',
    'ls -la /tmp/mr',
])
def test_real_work_and_unrelated_commands_are_allowed(script):
    _attach_log_monitor(path='/tmp/mr/fe.log')
    assert _check(script) is None, script


def test_reading_a_non_monitored_log_is_allowed():
    _attach_log_monitor()
    assert _check('tail -20 /tmp/unrelated.log') is None


def test_polling_and_doing_real_work_in_one_script_is_allowed():
    _attach_log_monitor()
    assert _check(f'tail -3 {LOG}; make -j4') is None


def test_pid_only_poll_of_the_incident_is_allowed_under_a_log_monitor():
    _attach_log_monitor()
    assert _check(INCIDENT_PID_ONLY_POLL) is None


def test_expired_monitor_does_not_block_anything():
    res = _attach_log_monitor()
    _set_deadline(res['monitor_id'], -5)

    assert _check(f'tail -3 {LOG}') is None


def test_detached_monitor_does_not_block_anything():
    res = _attach_log_monitor()
    assert monitors.detach(AGENT['agent_id'], res['monitor_id'])['status'] == 'detached'

    assert _check(f'tail -3 {LOG}') is None


def test_a_shell_only_monitor_has_no_target_to_protect():
    res = monitors.attach(AGENT, {}, {'shell': 'test -f /tmp/ready'})
    assert 'error' not in res

    assert _check(f'tail -3 {LOG}') is None


def test_another_session_never_sees_the_target():
    _attach_log_monitor()
    other = {**AGENT, 'session_id': 'sess-other'}

    assert _check(f'tail -3 {LOG}', agent=other) is None


def test_another_agent_never_sees_the_target():
    _attach_log_monitor()
    other = {**AGENT, 'agent_id': 'someone_else'}

    assert _check(f'tail -3 {LOG}', agent=other) is None


def test_skip_safety_still_allows_a_previously_approved_read():
    """A human already approved this exact script; the bash gate honours that."""
    from backend.tools import bash

    _attach_log_monitor()

    class _Backend:
        ran = []

        def run_bash(self, script, timeout, env):
            _Backend.ran.append(script)
            return {'exit_code': 0, 'stdout': 'ok', 'stderr': ''}

    bash.registry.get_backend = lambda session_id, agent: _Backend()
    try:
        result = bash.execute({**AGENT, '_skip_safety': True},
                              {'script': f'tail -5 {LOG}'})
    finally:
        del bash.registry.get_backend

    assert 'error' not in result
    assert _Backend.ran == [f'tail -5 {LOG}']


# ---------------------------------------------------------------------------
# The bash gate: refusal happens before the backend is touched
# ---------------------------------------------------------------------------

class _SpyBackend:
    def __init__(self):
        self.scripts = []

    def run_bash(self, script, timeout, env):
        self.scripts.append(script)
        return {'exit_code': 0, 'stdout': '', 'stderr': ''}


@pytest.fixture
def spy_backend(monkeypatch):
    from backend.tools import bash
    from backend.tools.lib.exec_backend import registry

    backend = _SpyBackend()
    monkeypatch.setattr(registry, 'get_backend', lambda session_id, agent: backend)
    monkeypatch.setattr(bash, 'check_long_running', lambda script: None, raising=False)
    return backend


def test_bash_gate_refuses_without_executing(spy_backend):
    from backend.tools import bash

    res = _attach_log_monitor()
    spy_backend.scripts.clear()  # attach-time probe, not the call under test

    result = bash.execute(AGENT, {'script': f'tail -5 {LOG}'})

    assert result['blocked_patterns'] == ['monitored_target']
    assert res['monitor_id'] in result['error']
    assert spy_backend.scripts == []          # nothing ran


def test_bash_gate_runs_unrelated_work(spy_backend):
    from backend.tools import bash

    _attach_log_monitor()
    spy_backend.scripts.clear()  # attach-time probe, not the call under test

    result = bash.execute(AGENT, {'script': 'echo still working'})

    assert 'error' not in result
    assert spy_backend.scripts == ['echo still working']


def test_bash_gate_honours_the_env_kill_switch(monkeypatch, spy_backend):
    from backend.tools import bash

    monkeypatch.setattr(bash, '_monitor_read_guard_enabled', lambda: False)
    _attach_log_monitor()
    spy_backend.scripts.clear()  # attach-time probe, not the call under test

    result = bash.execute(AGENT, {'script': f'tail -5 {LOG}'})

    assert 'error' not in result
    assert spy_backend.scripts == [f'tail -5 {LOG}']


def test_bash_gate_follows_the_polling_guard_setting(monkeypatch, spy_backend):
    import config
    from backend.tools import bash
    from models.db import db

    db.invalidate_settings_cache()
    db.set_setting('polling_guard_enabled', '0')
    try:
        assert bash._monitor_read_guard_enabled() is False
    finally:
        db.set_setting('polling_guard_enabled', '1')
        db.invalidate_settings_cache()

    # ...and the env flag is an independent kill switch.
    monkeypatch.setattr(config, 'MONITOR_READ_GUARD_ENABLED', False, raising=False)
    assert bash._monitor_read_guard_enabled() is False


# ---------------------------------------------------------------------------
# Analyzer unit cases (no registry involved)
# ---------------------------------------------------------------------------

def test_analyzer_keeps_quoted_pipes_inside_the_segment():
    probe = guard.analyze(f'grep -n "A\\|B" {LOG}')
    assert probe.pure_read
    assert probe.paths == [LOG]


def test_analyzer_fails_open_on_unknown_commands():
    probe = guard.analyze(f'tail -3 {LOG}; rm -rf /tmp/x')
    assert probe.pure_read is False


def test_analyzer_fails_open_on_a_write_inside_a_substitution():
    probe = guard.analyze(f'tail -1 {LOG} $(mktemp /tmp/x.XXXX)')
    assert probe.pure_read is False


def test_analyzer_resolves_the_newest_log_idiom():
    probe = guard.analyze('tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1)')
    assert probe.pure_read
    assert probe.newest_dirs == ['/home/pbnu/.npm/_logs']

    bare = guard.analyze('tail -1 $(ls -t /home/pbnu/.npm/_logs | head -1)')
    assert bare.newest_dirs == ['/home/pbnu/.npm/_logs']


def test_newest_in_a_monitored_directory_is_refused():
    _attach_log_monitor(path='/tmp/mr/fe.log')
    assert _check('tail -1 /tmp/mr/$(ls -t /tmp/mr | head -1)') is not None


def test_path_matching_requires_the_same_component():
    _attach_log_monitor(path='/tmp/mr/fe.log')
    # Same basename, different directory: not the monitored file.
    assert _check('tail -3 /tmp/other/fe.log') is None


def test_a_bare_filename_without_cd_is_ambiguous_and_allowed():
    """`fe.log` could be any fe.log; without a `cd` into the watched
    directory the guard stays quiet rather than risk a false refusal."""
    _attach_log_monitor(path='/tmp/mr/fe.log')
    assert _check('tail -5 fe.log') is None
    # A relative path that carries the directory is not ambiguous.
    assert _check('cat ./mr/fe.log') is not None


# ---------------------------------------------------------------------------
# Config flag (same shape as the other guards' switches)
# ---------------------------------------------------------------------------

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def _flag_from_subprocess(env_extra=None):
    """Read config.MONITOR_READ_GUARD_ENABLED in a clean interpreter."""
    import subprocess

    env = {k: v for k, v in os.environ.items()
           if k != 'MONITOR_READ_GUARD_DISABLED'}
    env.update(env_extra or {})
    out = subprocess.run(
        [sys.executable, '-c',
         'import config; print(config.MONITOR_READ_GUARD_ENABLED)'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip() == 'True'


def test_flag_defaults_on():
    assert _flag_from_subprocess() is True


@pytest.mark.parametrize('value', ['1', 'true', 'yes'])
def test_env_var_force_disables_the_guard(value):
    assert _flag_from_subprocess({'MONITOR_READ_GUARD_DISABLED': value}) is False


def test_env_var_only_accepts_truthy_values():
    assert _flag_from_subprocess({'MONITOR_READ_GUARD_DISABLED': 'maybe'}) is True
