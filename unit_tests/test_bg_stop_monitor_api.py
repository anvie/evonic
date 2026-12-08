"""Route tests for UI-initiated background-job stop and monitor detach."""

import pytest

from app import app
from backend.agent_runtime.background_jobs import background_jobs
from models.db import db


AGENT_ID = 'bg_stop_ui_agent'
SESSION_ID = 'bg-stop-ui-session'


def _create_agent():
    db.create_agent({
        'id': AGENT_ID,
        'name': 'BG Stop UI Agent',
        'system_prompt': '',
    })


def _client():
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated'] = True
    return client


@pytest.fixture(autouse=True)
def clean_background_jobs():
    background_jobs._jobs.clear()
    background_jobs._counter = 0
    # Stay "loaded" so the registry never reloads rows persisted by other tests.
    background_jobs._loaded = True
    yield
    background_jobs._jobs.clear()
    background_jobs._counter = 0
    background_jobs._loaded = True


def _register_job(session_id=SESSION_ID, name='ui-stop-test', command='sleep 60'):
    return background_jobs.register(
        session_id=session_id, session_name=name, log_file='', pid_file='',
        command=command, kind='tmux')


class FakeBackend:
    def __init__(self):
        self.calls = []

    def run_bash(self, command, timeout, env):
        self.calls.append(command)
        return {'exit_code': 0, 'stdout': ''}


def _patch_backend(monkeypatch, backend):
    monkeypatch.setattr(
        'backend.tools.lib.exec_backend.registry.get_backend',
        lambda session_id, context: backend,
    )


def _patch_notify(monkeypatch, sink):
    monkeypatch.setattr(
        'backend.agent_runtime.notifier.notify_agent',
        lambda **kw: sink.update(kw) or {'status': 'ok'},
    )


# ---------------------------------------------------------------------------
# POST /api/agents/<id>/bg-job/stop
# ---------------------------------------------------------------------------

def test_stop_job_success_with_notify(monkeypatch):
    _create_agent()
    job = _register_job()
    backend = FakeBackend()
    _patch_backend(monkeypatch, backend)

    notified = {}
    _patch_notify(monkeypatch, notified)
    detached = {}
    monkeypatch.setattr(
        'backend.agent_runtime.monitors.detach_for_jobs',
        lambda agent_id, session_id, job_ids:
            detached.update(job_ids=list(job_ids)) or ['mon-1'],
    )

    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': job.job_id,
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['status'] == 'stopped'
    assert data['notified'] is True
    assert data['detached_monitors'] == ['mon-1']
    assert job.status == 'stopped'
    assert len(backend.calls) == 1
    assert f'tmux kill-session -t {job.session_name}' in backend.calls[0]
    assert notified['tag'] == 'SYSTEM/BACKGROUND'
    assert job.job_id in notified['message']
    assert detached['job_ids'] == [job.job_id]


def test_stop_job_silent_detaches_monitors_without_notify(monkeypatch):
    _create_agent()
    job = _register_job()
    _patch_backend(monkeypatch, FakeBackend())

    notified = {}
    _patch_notify(monkeypatch, notified)
    detached = {}
    monkeypatch.setattr(
        'backend.agent_runtime.monitors.detach_for_jobs',
        lambda agent_id, session_id, job_ids:
            detached.update(job_ids=list(job_ids)) or [],
    )

    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': job.job_id,
                               'session_id': SESSION_ID, 'notify': False})
    assert res.status_code == 200
    data = res.get_json()
    assert data['notified'] is False
    assert notified == {}
    # Monitors are ALWAYS detached on a UI stop, even when silent.
    assert detached['job_ids'] == [job.job_id]
    assert job.status == 'stopped'


def test_stop_job_unknown_job_returns_404(monkeypatch):
    _create_agent()
    _patch_backend(monkeypatch, FakeBackend())
    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': 'job4242',
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 404


def test_stop_job_from_another_session_returns_404(monkeypatch):
    _create_agent()
    job = _register_job(session_id='other-session')
    _patch_backend(monkeypatch, FakeBackend())
    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': job.job_id,
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 404
    assert job.status == 'running'


def test_stop_job_not_running_returns_409(monkeypatch):
    _create_agent()
    job = _register_job()
    background_jobs.mark_finished(job.job_id, 'done', 0)
    _patch_backend(monkeypatch, FakeBackend())
    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': job.job_id,
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 409


def test_stop_job_missing_params_returns_400():
    _create_agent()
    res = _client().post(f'/api/agents/{AGENT_ID}/bg-job/stop',
                         json={'job_id': 'job1'})
    assert res.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/agents/<id>/monitor/detach
# ---------------------------------------------------------------------------

_MONITORS = [
    {'monitor_id': 'mon-7', 'job_id': 'job1', 'watching': 'sleep 60',
     'condition': 'process exits'},
]


def _patch_monitors(monkeypatch, detach_result=None):
    monkeypatch.setattr(
        'backend.agent_runtime.monitors.list_for_session',
        lambda agent_id, session_id: [dict(m) for m in _MONITORS],
    )
    calls = []

    def _detach(agent_id, monitor_id):
        calls.append(monitor_id)
        return detach_result or {'status': 'detached', 'monitor_id': monitor_id}

    monkeypatch.setattr('backend.agent_runtime.monitors.detach', _detach)
    return calls


def test_monitor_detach_success_with_notify(monkeypatch):
    _create_agent()
    calls = _patch_monitors(monkeypatch)
    notified = {}
    _patch_notify(monkeypatch, notified)

    res = _client().post(f'/api/agents/{AGENT_ID}/monitor/detach',
                         json={'monitor_id': 'mon-7',
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    assert data['notified'] is True
    assert calls == ['mon-7']
    assert notified['tag'] == 'SYSTEM/MONITOR'
    assert 'mon-7' in notified['message']


def test_monitor_detach_silent(monkeypatch):
    _create_agent()
    calls = _patch_monitors(monkeypatch)
    notified = {}
    _patch_notify(monkeypatch, notified)

    res = _client().post(f'/api/agents/{AGENT_ID}/monitor/detach',
                         json={'monitor_id': 'mon-7',
                               'session_id': SESSION_ID, 'notify': False})
    assert res.status_code == 200
    assert res.get_json()['notified'] is False
    assert calls == ['mon-7']
    assert notified == {}


def test_monitor_detach_unknown_returns_404(monkeypatch):
    _create_agent()
    calls = _patch_monitors(monkeypatch)
    res = _client().post(f'/api/agents/{AGENT_ID}/monitor/detach',
                         json={'monitor_id': 'mon-999',
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 404
    assert calls == []


def test_monitor_detach_backend_error_returns_400(monkeypatch):
    _create_agent()
    _patch_monitors(monkeypatch,
                    detach_result={'error': "No monitor 'mon-7' found for this agent."})
    res = _client().post(f'/api/agents/{AGENT_ID}/monitor/detach',
                         json={'monitor_id': 'mon-7',
                               'session_id': SESSION_ID, 'notify': True})
    assert res.status_code == 400