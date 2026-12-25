"""Tests for the opt-in monitor subsystem (backend/agent_runtime/monitors.py)."""
import time

import pytest

from backend.agent_runtime import monitors
from backend.agent_runtime.background_jobs import background_jobs


AGENT = {'agent_id': 'mon_test_agent', 'session_id': 'sess-mon', 'user_id': 'u1'}


@pytest.fixture(autouse=True)
def clean_registry():
    background_jobs._jobs.clear()
    yield
    background_jobs._jobs.clear()


def _wrapper_job(session_id='sess-mon'):
    return background_jobs.register(
        session_id=session_id, session_name='evonic_build_1',
        log_file='/tmp/evonic_build_1.log', pid_file='/tmp/evonic_build_1.pid',
        command='make -j4', kind='wrapper')


def _tmux_job(session_id='sess-mon'):
    return background_jobs.register(
        session_id=session_id, session_name='mybuild', log_file='',
        pid_file='', command='tmux new-session -d -s mybuild', kind='tmux')


# ---------------------------------------------------------------------------
# Stubs shared by the attach() tests — attach() now runs one probe at attach
# time, so tests that only care about the scheduler side must keep the probe
# deterministic (or unavailable, which falls through to the normal path).
# ---------------------------------------------------------------------------

def _stub_scheduler(monkeypatch):
    from backend.scheduler import scheduler
    monkeypatch.setattr(scheduler, '_register_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_remove_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_update_next_run', lambda *a, **k: None)


def _stub_backend(monkeypatch, stdout):
    """Make every probe return ``stdout``; returns the fake backend."""
    backend = _FakeBackend(stdout)
    monkeypatch.setattr(
        'backend.tools.lib.exec_backend.registry.get_backend',
        lambda *a, **k: backend)
    return backend


def _stub_backend_unavailable(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError('no backend in unit tests')
    monkeypatch.setattr(
        'backend.tools.lib.exec_backend.registry.get_backend', _boom)


def _stub_notify(monkeypatch):
    sent = []

    def _notify(agent_id, tag, message, **kw):
        sent.append({'agent_id': agent_id, 'tag': tag, 'message': message, **kw})
        return {'success': True}

    monkeypatch.setattr('backend.agent_runtime.notifier.notify_agent', _notify)
    return sent


# ---------------------------------------------------------------------------
# attach() validation — all of these must fail before touching the scheduler
# ---------------------------------------------------------------------------

def test_attach_requires_a_condition():
    assert 'error' in monitors.attach(AGENT, {'job_id': 'job1'}, {})


def test_attach_rejects_unknown_condition():
    r = monitors.attach(AGENT, {'job_id': 'job1'}, {'when_done': True})
    assert 'Unknown condition' in r['error']


def test_attach_rejects_bad_regex():
    r = monitors.attach(AGENT, {'log_file': '/tmp/x.log'}, {'log_match': '(['})
    assert 'Invalid log_match regex' in r['error']


def test_attach_rejects_unknown_job_id():
    r = monitors.attach(AGENT, {'job_id': 'nope'}, {'on_exit': True})
    assert 'Unknown job_id' in r['error']


def test_attach_rejects_job_from_another_session():
    job = _wrapper_job(session_id='other-session')
    r = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True})
    assert 'another session' in r['error']


def test_attach_rejects_on_exit_without_job():
    r = monitors.attach(AGENT, {'log_file': '/tmp/x.log'}, {'on_exit': True})
    assert 'on_exit/on_failure need' in r['error']


def test_attach_rejects_on_failure_for_tmux_job():
    job = _tmux_job()
    r = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_failure': True})
    assert 'not observable for tmux' in r['error']


def test_attach_rejects_log_match_without_log():
    job = _tmux_job()  # tmux spawns have no log file
    r = monitors.attach(AGENT, {'job_id': job.job_id}, {'log_match': 'ERROR'})
    assert 'log_match needs a log file' in r['error']


def test_attach_requires_agent_context():
    assert 'error' in monitors.attach({}, {}, {'shell': 'true'})


# ---------------------------------------------------------------------------
# build_probe_script — only emit what the conditions need
# ---------------------------------------------------------------------------

def test_probe_emits_only_needed_lines():
    only_shell = monitors.build_probe_script('', '', False, '', 'test -f /tmp/x')
    assert 'H:1' in only_shell
    assert 'S:' not in only_shell and 'M:1' not in only_shell
    assert 'tail -n' not in only_shell          # no log → no tail

    full = monitors.build_probe_script(
        'echo RUNNING', '/tmp/a.log', True, 'ERR', '')
    assert "sed 's/^/S:/'" in full
    assert 'EXIT_CODE' in full
    assert 'grep -Eq' in full
    assert 'echo T:' in full
    assert 'H:1' not in full


def test_probe_quotes_paths_and_patterns():
    script = monitors.build_probe_script(
        '', "/tmp/we ird.log", False, "a|b'c", '')
    assert "'/tmp/we ird.log'" in script
    assert "; rm -rf /" not in script


# ---------------------------------------------------------------------------
# parse_probe_output
# ---------------------------------------------------------------------------

def test_parse_full_block():
    out = monitors.parse_probe_output(
        "__EVMON__\nS:DONE\nX:3\nM:0\nH:1\nT:\nline one\nline two\n")
    assert out['status'] == 'DONE'
    assert out['exit_code'] == 3
    assert out['matched'] is False
    assert out['shell_ok'] is True
    assert out['tail'] == 'line one\nline two'


def test_parse_ignores_preamble_before_marker():
    out = monitors.parse_probe_output("shell noise\n__EVMON__\nS:RUNNING\n")
    assert out['status'] == 'RUNNING'
    assert out['exit_code'] is None


def test_parse_returns_none_without_marker():
    assert monitors.parse_probe_output('bash: command not found') is None
    assert monitors.parse_probe_output('') is None


def test_parse_does_not_read_markers_inside_the_tail():
    out = monitors.parse_probe_output("__EVMON__\nS:RUNNING\nT:\nM:1\nS:DONE\n")
    assert out['status'] == 'RUNNING'
    assert out['matched'] is None
    assert out['tail'] == 'M:1\nS:DONE'


# ---------------------------------------------------------------------------
# run_monitor_poll — decision table
# ---------------------------------------------------------------------------

class _FakeBackend:
    def __init__(self, stdout):
        self.stdout = stdout
        self.calls = 0
        self.envs = []

    def run_bash(self, script, timeout, env):
        self.calls += 1
        self.envs.append(env)
        return {'stdout': self.stdout, 'exit_code': 0}


@pytest.fixture
def poll(monkeypatch):
    """Run a poll against canned probe output; capture the notification."""
    sent = []

    def _notify(agent_id, tag, message, **kw):
        sent.append({'agent_id': agent_id, 'tag': tag, 'message': message, **kw})
        return {'success': True}

    monkeypatch.setattr('backend.agent_runtime.notifier.notify_agent', _notify)
    monkeypatch.setattr('models.db.db.get_agent', lambda *a, **k: {})

    def _run(stdout, when, **cfg):
        backend = _FakeBackend(stdout)
        monkeypatch.setattr(
            'backend.tools.lib.exec_backend.registry.get_backend',
            lambda *a, **k: backend)
        config = {
            'session_id': 'sess-mon', 'agent_id': 'mon_test_agent',
            'command': 'make -j4', 'log_file': '/tmp/a.log', 'when': when,
            'probe_script': 'echo', 'deadline_ts': time.time() + 3600,
        }
        config.update(cfg)
        result = monitors.run_monitor_poll(config)
        result['backend_calls'] = backend.calls
        result['probe_env'] = backend.envs[-1] if backend.envs else None
        return result, sent

    return _run


def test_poll_waits_while_running(poll):
    result, sent = poll("__EVMON__\nS:RUNNING\nT:\nbuilding\n", {'on_exit': True})
    assert result == {'done': False, 'state': 'waiting', 'backend_calls': 1,
                      'probe_env': {}}
    assert sent == []


def test_poll_fires_on_exit(poll):
    result, sent = poll("__EVMON__\nS:DONE\nX:0\nT:\nall good\n", {'on_exit': True})
    assert result['done'] and result['state'] == 'matched'
    assert result['backend_calls'] == 1          # one round-trip, even when firing
    assert 'exit code 0' in sent[0]['message']
    assert 'all good' in sent[0]['message']
    assert sent[0]['tag'] == 'SYSTEM/MONITOR'


def test_poll_notification_targets_originating_session(poll):
    # Regression: the fired notification must carry the originating
    # session_id so notify_agent() delivers to the session that attached
    # the monitor. Without it, routing is re-resolved from channel/user and
    # agents on shared channels get misrouted to the web fallback session.
    result, sent = poll("__EVMON__\nS:DONE\nX:0\nT:\nall good\n", {'on_exit': True})
    assert result['done']
    assert sent[0]['session_id'] == 'sess-mon'


def test_poll_on_failure_ignores_success(poll):
    result, sent = poll("__EVMON__\nS:DONE\nX:0\n", {'on_failure': True})
    # Process is gone and can never fail now — stop watching, but say so.
    assert result['done'] and result['state'] == 'ended'
    assert 'without meeting the condition' in sent[0]['message']


def test_poll_on_failure_fires_on_nonzero(poll):
    result, sent = poll("__EVMON__\nS:DONE\nX:2\n", {'on_failure': True})
    assert result['state'] == 'matched'
    assert 'exit code 2' in sent[0]['message']


def test_poll_fires_on_log_match(poll):
    result, sent = poll("__EVMON__\nS:RUNNING\nM:1\nT:\nERROR: boom\n",
                        {'log_match': 'ERROR'})
    assert result['state'] == 'matched'
    assert 'log matched /ERROR/' in sent[0]['message']


def test_poll_fires_on_shell_predicate(poll):
    result, sent = poll("__EVMON__\nH:1\n", {'shell': 'curl -sf localhost'})
    assert result['state'] == 'matched'
    assert 'shell predicate succeeded' in sent[0]['message']


def _stub_agent_variables(monkeypatch):
    monkeypatch.setattr('models.db.db.get_agent_variables', lambda aid: [
        {'key': 'GITLAB_PAT', 'value': 'tok-123', 'is_secret': 0},
    ])


def test_poll_shell_predicate_gets_agent_variables(poll, monkeypatch):
    # Regression: the probe used to run with an empty env, so an agent-authored
    # predicate referencing $GITLAB_PAT silently evaluated to no token.
    _stub_agent_variables(monkeypatch)
    result, _ = poll("__EVMON__\nH:1\n",
                     {'shell': 'curl -sf -H "PRIVATE-TOKEN: $GITLAB_PAT" localhost'})
    assert result['state'] == 'matched'
    assert result['probe_env'] == {'GITLAB_PAT': 'tok-123'}


def test_poll_log_probe_stays_env_free(poll, monkeypatch):
    _stub_agent_variables(monkeypatch)
    result, _ = poll("__EVMON__\nS:RUNNING\nM:0\n", {'log_match': 'ERROR'})
    assert result['probe_env'] == {}


def test_poll_exit_probe_stays_env_free(poll, monkeypatch):
    _stub_agent_variables(monkeypatch)
    result, _ = poll("__EVMON__\nS:RUNNING\n", {'on_exit': True})
    assert result['probe_env'] == {}


def test_poll_shell_predicate_survives_variable_lookup_failure(poll, monkeypatch):
    def _boom(aid):
        raise RuntimeError('db down')
    monkeypatch.setattr('models.db.db.get_agent_variables', _boom)
    result, _ = poll("__EVMON__\nH:0\n", {'shell': 'true'})
    assert result == {'done': False, 'state': 'waiting', 'backend_calls': 1,
                      'probe_env': {}}


def test_poll_expires(poll):
    result, sent = poll("__EVMON__\nS:RUNNING\n", {'on_exit': True},
                        deadline_ts=time.time() - 1)
    assert result['done'] and result['state'] == 'expired'
    assert 'expired without firing' in sent[0]['message']
    # Expiry short-circuits before any sandbox round-trip.
    assert result['backend_calls'] == 0


def test_poll_retries_on_garbled_probe(poll):
    result, sent = poll('bash: tmux: not found', {'on_exit': True})
    assert result['done'] is False and result['state'] == 'probe_unparsed'
    assert sent == []


def test_poll_echoes_the_note(poll):
    _, sent = poll("__EVMON__\nS:DONE\nX:1\n", {'on_failure': True},
                   note='tell me if the build breaks')
    assert 'tell me if the build breaks' in sent[0]['message']


def test_poll_marks_the_job_finished(poll):
    job = _wrapper_job()
    poll("__EVMON__\nS:DONE\nX:1\n", {'on_exit': True}, job_id=job.job_id)
    assert background_jobs.get(job.job_id).status == 'done'
    assert background_jobs.get(job.job_id).exit_code == 1


# ---------------------------------------------------------------------------
# attach → list → detach round-trip against the real scheduler
# ---------------------------------------------------------------------------

def test_monitor_lifecycle(monkeypatch):
    _stub_scheduler(monkeypatch)
    # The attach-time probe has no backend here — inconclusive, so attach()
    # falls through to the normal scheduled monitor (the path under test).
    _stub_backend_unavailable(monkeypatch)

    job = _wrapper_job()
    res = monitors.attach(AGENT, {'job_id': job.job_id},
                          {'on_failure': True, 'log_match': 'FAILED'},
                          note='watch the build', interval=5, expires_in=99999)
    assert res['monitor_id'].startswith('mon-')
    assert res['condition'] == 'process exits non-zero OR log matches /FAILED/'
    assert res['interval_seconds'] == 10          # clamped up from 5

    listed = monitors.list_for_session('mon_test_agent', 'sess-mon')
    assert [m['monitor_id'] for m in listed] == [res['monitor_id']]
    assert listed[0]['job_id'] == job.job_id
    assert listed[0]['note'] == 'watch the build'
    assert monitors.monitored_job_ids('mon_test_agent', 'sess-mon') == {job.job_id}

    # Another session's listing must not see it.
    assert monitors.list_for_session('mon_test_agent', 'other') == []

    assert monitors.detach('mon_test_agent', res['monitor_id'])['status'] == 'detached'
    assert monitors.list_for_session('mon_test_agent', 'sess-mon') == []
    assert 'error' in monitors.detach('mon_test_agent', res['monitor_id'])


def test_attach_caps_monitors_per_session(monkeypatch):
    _stub_scheduler(monkeypatch)
    _stub_backend_unavailable(monkeypatch)

    for _ in range(monitors._MAX_PER_SESSION):
        assert 'error' not in monitors.attach(AGENT, {}, {'shell': 'true'})
    assert 'the limit' in monitors.attach(AGENT, {}, {'shell': 'true'})['error']

    # ...and the cap is per session, not per agent.
    other = {**AGENT, 'session_id': 'sess-other'}
    assert 'error' not in monitors.attach(other, {}, {'shell': 'true'})


def test_detach_enforces_ownership(monkeypatch):
    _stub_scheduler(monkeypatch)
    _stub_backend_unavailable(monkeypatch)

    res = monitors.attach(AGENT, {}, {'shell': 'true'})
    assert 'error' not in res
    assert 'error' in monitors.detach('someone_else', res['monitor_id'])
    assert monitors.detach('mon_test_agent', res['monitor_id'])['status'] == 'detached'


# ---------------------------------------------------------------------------
# decide-at-attach — trivial/already-finished cases resolve without a schedule
# ---------------------------------------------------------------------------

def test_attach_resolves_ended_when_target_already_finished(monkeypatch):
    _stub_scheduler(monkeypatch)
    sent = _stub_notify(monkeypatch)
    # Wrapper job whose process is already gone: probe reports DONE/exit 0.
    # on_failure can no longer be met, so the condition resolves to "ended".
    _stub_backend(monkeypatch, "__EVMON__\nS:DONE\nX:0\nT:\nall good\n")
    job = _wrapper_job()

    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_failure': True})

    assert res.get('resolved') is True
    assert res['status'] == 'ended'
    assert 'monitor_id' not in res
    assert 'already finished' in res['note']
    # No scheduler row was persisted — nothing to clean up, nothing dangling.
    assert monitors.list_for_session('mon_test_agent', 'sess-mon') == []
    # The agent is told about the outcome exactly once, through the normal
    # monitor notification path, with the standard "ended" wording.
    assert len(sent) == 1
    assert sent[0]['tag'] == 'SYSTEM/MONITOR'
    assert 'stopped: process ended without meeting the condition' in sent[0]['message']
    assert 'all good' in sent[0]['message']
    # The finished job is marked done, same as a scheduled tick would.
    assert background_jobs.get(job.job_id).status == 'done'


def test_attach_resolves_matched_on_log_match(monkeypatch):
    _stub_scheduler(monkeypatch)
    sent = _stub_notify(monkeypatch)
    _stub_backend(monkeypatch, "__EVMON__\nS:RUNNING\nM:1\nT:\nERROR: boom\n")

    res = monitors.attach(AGENT, {'log_file': '/tmp/a.log'},
                          {'log_match': 'ERROR'})

    assert res.get('resolved') is True
    assert res['status'] == 'matched'
    assert 'monitor_id' not in res
    assert monitors.list_for_session('mon_test_agent', 'sess-mon') == []
    assert len(sent) == 1
    assert 'log matched /ERROR/' in sent[0]['message']


def test_attach_resolves_matched_on_shell_predicate(monkeypatch):
    _stub_scheduler(monkeypatch)
    sent = _stub_notify(monkeypatch)
    _stub_backend(monkeypatch, "__EVMON__\nH:1\n")

    res = monitors.attach(AGENT, {}, {'shell': 'true'})

    assert res.get('resolved') is True
    assert res['status'] == 'matched'
    assert 'monitor_id' not in res
    assert monitors.list_for_session('mon_test_agent', 'sess-mon') == []
    assert len(sent) == 1
    assert 'shell predicate succeeded' in sent[0]['message']


def test_attach_resolves_matched_on_exit_at_attach_time(monkeypatch):
    _stub_scheduler(monkeypatch)
    _stub_notify(monkeypatch)
    _stub_backend(monkeypatch, "__EVMON__\nS:DONE\nX:0\nT:\n")
    job = _wrapper_job()

    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True})

    assert res.get('resolved') is True
    assert res['status'] == 'matched'
    assert 'process finished (exit code 0)' in res['note']
    assert monitors.list_for_session('mon_test_agent', 'sess-mon') == []


def test_attach_falls_back_when_probe_unparseable(monkeypatch):
    _stub_scheduler(monkeypatch)
    sent = _stub_notify(monkeypatch)
    # Garbled probe output (marker absent) → inconclusive → the normal
    # scheduled monitor is created so the first tick can retry.
    _stub_backend(monkeypatch, "bash: tmux: not found")
    job = _wrapper_job()

    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True})

    assert 'error' not in res
    assert 'resolved' not in res
    assert res['monitor_id'].startswith('mon-')
    assert sent == []
    assert [m['monitor_id'] for m in
            monitors.list_for_session('mon_test_agent', 'sess-mon')] == [res['monitor_id']]


def test_attach_falls_back_when_backend_unavailable(monkeypatch):
    _stub_scheduler(monkeypatch)
    _stub_backend_unavailable(monkeypatch)
    job = _wrapper_job()

    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True})

    assert 'error' not in res
    assert res['monitor_id'].startswith('mon-')


def test_attach_creates_monitor_for_running_target(monkeypatch):
    # Regression: a healthy running target must still get a scheduled monitor,
    # exactly as before decide-at-attach existed.
    _stub_scheduler(monkeypatch)
    sent = _stub_notify(monkeypatch)
    _stub_backend(monkeypatch, "__EVMON__\nS:RUNNING\nT:\nbuilding\n")
    job = _wrapper_job()

    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True},
                          note='watch the build', interval=5, expires_in=99999)

    assert 'error' not in res
    assert 'resolved' not in res
    assert res['monitor_id'].startswith('mon-')
    assert res['interval_seconds'] == 10          # clamped up from 5
    assert sent == []
    listed = monitors.list_for_session('mon_test_agent', 'sess-mon')
    assert [m['monitor_id'] for m in listed] == [res['monitor_id']]
# monitored_targets — the enforcement view the bash read guard consults
# ---------------------------------------------------------------------------

@pytest.fixture
def scheduler_off(monkeypatch):
    """Keep APScheduler out of the DB-only paths."""
    from backend.scheduler import scheduler

    # These tests exercise active monitors. A live Docker probe would
    # immediately finish the synthetic job before we can inspect it.
    monkeypatch.setattr(monitors, 'run_probe_once', lambda *a: (None, 'test backend'))
    monkeypatch.setattr(scheduler, '_register_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_remove_job', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_update_next_run', lambda *a, **k: None)


def _set_deadline(monitor_id, seconds_from_now):
    from models.db import db

    schedule_id = monitor_id[4:] if monitor_id.startswith('mon-') else monitor_id
    cfg = db.get_schedule(schedule_id)['action_config']
    cfg['deadline_ts'] = time.time() + seconds_from_now
    db.update_schedule(schedule_id, action_config=cfg)


def test_monitored_targets_reports_a_log_monitor(scheduler_off):
    res = monitors.attach(AGENT, {'log_file': '/tmp/targets.log'},
                          {'log_match': 'DONE'}, interval=60, expires_in=600)

    targets = monitors.monitored_targets('mon_test_agent', 'sess-mon')

    assert [t['monitor_id'] for t in targets] == [res['monitor_id']]
    target = targets[0]
    assert target['log_file'] == '/tmp/targets.log'
    assert target['target'] == {'log_file': '/tmp/targets.log', 'job_id': ''}
    assert target['interval_seconds'] == 60          # from trigger_config
    assert target['created_at'] <= time.time()
    assert 500 < target['remaining_seconds'] <= 600
    assert target['condition'] == 'log matches /DONE/'
    assert target['job'] is None


def test_monitored_targets_includes_job_details(scheduler_off):
    job = _wrapper_job()
    res = monitors.attach(AGENT, {'job_id': job.job_id}, {'on_exit': True})

    target = monitors.monitored_targets('mon_test_agent', 'sess-mon')[0]

    assert target['job_id'] == job.job_id
    assert target['log_file'] == job.log_file
    assert target['job'] == {'session_name': job.session_name,
                             'pid_file': job.pid_file,
                             'pgrep_pattern': ''}
    assert target['monitor_id'] == res['monitor_id']


def test_monitored_targets_hides_other_sessions_and_agents(scheduler_off):
    monitors.attach(AGENT, {'log_file': '/tmp/targets.log'}, {'log_match': 'DONE'})

    assert monitors.monitored_targets('mon_test_agent', 'other') == []
    assert monitors.monitored_targets('someone_else', 'sess-mon') == []
    assert len(monitors.monitored_targets('mon_test_agent', 'sess-mon')) == 1


def test_monitored_targets_drops_expired_monitors(scheduler_off):
    res = monitors.attach(AGENT, {'log_file': '/tmp/targets.log'},
                          {'log_match': 'DONE'})
    _set_deadline(res['monitor_id'], -1)

    assert monitors.monitored_targets('mon_test_agent', 'sess-mon') == []
    # ...but the UI listing still shows it until the reaping tick runs.
    assert [m['monitor_id'] for m in monitors.list_for_session(
        'mon_test_agent', 'sess-mon')] == [res['monitor_id']]


def test_monitored_targets_drops_disabled_monitors(scheduler_off):
    from models.db import db

    res = monitors.attach(AGENT, {'log_file': '/tmp/targets.log'},
                          {'log_match': 'DONE'})
    db.update_schedule(res['monitor_id'][4:], enabled=0)

    assert monitors.monitored_targets('mon_test_agent', 'sess-mon') == []


def test_monitored_targets_drops_detached_monitors(scheduler_off):
    res = monitors.attach(AGENT, {'log_file': '/tmp/targets.log'},
                          {'log_match': 'DONE'})
    assert monitors.detach('mon_test_agent', res['monitor_id'])['status'] == 'detached'

    assert monitors.monitored_targets('mon_test_agent', 'sess-mon') == []


def test_monitored_targets_skips_shell_only_monitors(scheduler_off):
    monitors.attach(AGENT, {}, {'shell': 'test -f /tmp/ready'})
    assert monitors.monitored_targets('mon_test_agent', 'sess-mon') == []


def test_list_for_session_reports_the_real_interval(scheduler_off):
    """It used to report the 30 s default for every monitor."""
    monitors.attach(AGENT, {'log_file': '/tmp/targets.log'}, {'log_match': 'DONE'},
                    interval=120, expires_in=600)

    assert monitors.list_for_session('mon_test_agent', 'sess-mon')[0][
        'interval_seconds'] == 120


# ---------------------------------------------------------------------------
# A resolved / detached monitor is the "wait is over" signal for the
# target-keyed polling budget in polling_guard.
# ---------------------------------------------------------------------------

POLL_SCRIPT = 'tail -3 /tmp/evonic-monitor-budget.log'


def _exhaust_poll_budget():
    """Poll one target until the guard refuses (two free peeks)."""
    from backend.tools.lib import polling_guard as pg

    pg.reset_poll_budget()
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'mon_test_agent', 'sess-mon') is None
    assert pg.check_poll_budget(POLL_SCRIPT, 'mon_test_agent', 'sess-mon') is not None


def test_detach_resets_the_poll_budget(scheduler_off):
    from backend.tools.lib import polling_guard as pg

    _exhaust_poll_budget()
    res = monitors.attach(AGENT, {}, {'shell': 'true'})
    assert monitors.detach('mon_test_agent', res['monitor_id'])['status'] == 'detached'

    # Detaching is the agent saying "I am done waiting": a fresh count starts.
    assert pg.check_poll_budget(POLL_SCRIPT, 'mon_test_agent', 'sess-mon') is None
    pg.reset_poll_budget()


def test_monitor_notification_resets_the_poll_budget(monkeypatch):
    from backend.tools.lib import polling_guard as pg

    sent = []
    monkeypatch.setattr('backend.agent_runtime.notifier.notify_agent',
                        lambda **kwargs: sent.append(kwargs))
    _exhaust_poll_budget()

    monitors._notify({'agent_id': 'mon_test_agent', 'session_id': 'sess-mon',
                      'monitor_id': 'mon-x', 'command': 'make -j4'},
                     'matched', 'log matched /DONE/')

    assert sent, 'the monitor result must still be delivered'
    assert pg.check_poll_budget(POLL_SCRIPT, 'mon_test_agent', 'sess-mon') is None
    pg.reset_poll_budget()
