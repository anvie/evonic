"""Per-target polling budget for the bash polling guard.

The per-script guard in ``polling_guard.py`` is stateless: it rejects any
single script whose worst-case inline wait exceeds 10 seconds, but it cannot
see that a session has already polled the same thing three times. An agent can
therefore loop ``sleep 9; cat marker.log`` forever while every individual call
is legal.

These tests pin the target-keyed budget that closes that hole, using an
injected clock so nothing depends on wall time. The key property is that the
counter follows the *watched target*, not the session: interleaving real work
(a commit, a grep of the sources, a file edit) must not reset it, because that
is exactly the shape the incident session used to poll 28 times without a
single nudge (see unit_tests/test_polling_guard_corpus.py for the corpus).
"""

import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from backend.tools.lib import polling_guard as pg  # noqa: E402

# A legal single call, and the shape the incident agent looped.
POLL_SCRIPT = 'sleep 9; cat /tmp/evonic-xyz-scratchpad/b987.log'
BARE_POLL_SCRIPT = 'cat /tmp/evonic-xyz-scratchpad/b987.log'
REAL_WORK_SCRIPT = 'git status --short'


@pytest.fixture(autouse=True)
def _clean_budget():
    """Never leak budget state between tests."""
    pg.reset_poll_budget()
    yield
    pg.reset_poll_budget()


class _Clock:
    """Deterministic clock injected into the module."""

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(pg, '_clock', fake)
    return fake


# --------------------------------------------------------------------------
# Classification: what counts as polling, and what must never count
# --------------------------------------------------------------------------

POLL_SCRIPTS = [
    POLL_SCRIPT,
    BARE_POLL_SCRIPT,
    'cat b987.log',
    'tmux capture-pane -p -t build -S -30',
    'tmux capture-pane -p -t build | tail -20',
    'sleep 9; tmux capture-pane -p -t build',
    'grep -q DONE f.log 2>/dev/null && echo DONE',
    'sleep 9',
    'tail -5 build.log 2>/dev/null',
    'cat /tmp/x/b987.log 2>&1',
    'tmux capture-pane -p -t build 2>/dev/null',
    'ls /tmp/out.log',
]

REAL_WORK_SCRIPTS = [
    # Build / test / package-manager invocations, with and without a sleep.
    'sleep 2 && cargo test --release',
    'sleep 1; python -m pytest -q unit_tests/',
    'sleep 5; make -j4',
    'sleep 2 && cd /workspace && cargo build',
    'sleep 1; npm test',
    'ninja -C build',
    'go test ./...',
    "python -c 'import time; time.sleep(9)'",
    # VCS and file edits.
    'git status && sleep 1',
    "sed -i 's/a/b/' f.log",
    'cat f.log > out.log',
    'cat f.log > out.log 2>&1',
    'tmux new-session -d -s build make',
    # Reading project sources is not polling.
    'cat backend/tools/bash.py',
    'cat README.md',
    'grep -rn TODO backend/tools/lib',
    'cd /workspace && cat f.log',
    # Not a read and not a wait at all.
    'echo hi',
    'pytest unit_tests/test_polling_guard.py -q',
]


@pytest.mark.parametrize('script', POLL_SCRIPTS)
def test_poll_scripts_are_poll_mode(script):
    assert pg.is_poll_mode(script) is True, script


@pytest.mark.parametrize('script', REAL_WORK_SCRIPTS)
def test_real_work_is_never_poll_mode(script):
    """A false positive here would block a build or a test run."""
    assert pg.is_poll_mode(script) is False, script


# --------------------------------------------------------------------------
# Budget behaviour
# --------------------------------------------------------------------------

def test_third_poll_of_the_same_target_is_rejected(clock):
    """Two peeks are free; the third consecutive poll of a target is not."""
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
    clock.advance(10)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None

    clock.advance(10)
    hit = pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1')
    assert hit is not None
    assert hit['kind'] == 'poll_budget'
    assert hit['poll_calls'] == pg.POLL_TARGET_MAX_PEEKS + 1
    assert hit['target'] == pg.poll_target(POLL_SCRIPT)
    # The message must name the target and tell the session what to use instead.
    assert 'monitor' in hit['reason']
    assert hit['target'] in hit['reason']
    assert hit['score'] > 0


def test_bare_marker_reads_count_against_the_same_budget(clock):
    """The incident's second phase was plain `cat marker` loops."""
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(BARE_POLL_SCRIPT, 'agent-a', 'sess-1') is None
        clock.advance(1)
    assert pg.check_poll_budget(BARE_POLL_SCRIPT, 'agent-a', 'sess-1') is not None


def test_an_idle_target_expires_after_the_burst_gap(clock):
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
        clock.advance(1)

    # Still in the same burst: refused.
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is not None

    # The burst is over (the agent went away and came back); fresh count.
    clock.advance(pg.POLL_TARGET_BURST_GAP_SECONDS + 1)
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
        clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is not None


def test_non_poll_call_does_not_reset_the_budget(clock):
    """The incident's loophole: real work between polls used to clear it."""
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
    clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None

    # Real work from the same session neither counts nor clears the counter.
    clock.advance(1)
    assert pg.check_poll_budget(REAL_WORK_SCRIPT, 'agent-a', 'sess-1') is None
    clock.advance(1)
    assert pg.check_poll_budget('grep -rn TODO backend/tools/lib', 'agent-a',
                                'sess-1') is None

    clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is not None


def test_real_work_call_never_trips_the_budget(clock):
    """Real work is neither counted nor rejected, no matter how often it runs."""
    for _ in range(20):
        clock.advance(1)
        assert pg.check_poll_budget(REAL_WORK_SCRIPT, 'agent-a', 'sess-1') is None
        assert pg.check_poll_budget('sleep 2 && cargo test', 'agent-a', 'sess-1') is None


def test_sessions_do_not_share_a_budget(clock):
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
        clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is not None

    # A different session starts from zero.
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-2') is None
        clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-2') is not None


def test_agents_do_not_share_a_budget(clock):
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
        clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is not None

    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-b', 'sess-1') is None
        clock.advance(1)
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-b', 'sess-1') is not None


def test_reset_poll_budget_is_scoped(clock):
    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
        assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-2') is None
        clock.advance(1)

    pg.reset_poll_budget('agent-a', 'sess-1')
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-1') is None
    # The other session keeps its history.
    assert pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-2') is not None


def test_tracked_sessions_are_capped(clock):
    """A long-lived process must not accumulate sessions without bound."""
    for i in range(pg.POLL_BUDGET_MAX_SESSIONS + 40):
        pg.check_poll_budget(POLL_SCRIPT, 'agent-a', f'sess-{i}')
        clock.advance(1)
    assert len(pg._POLL_TARGETS) <= pg.POLL_BUDGET_MAX_SESSIONS
    assert len(pg._POLL_CALLS) <= pg.POLL_BUDGET_MAX_SESSIONS


def test_budget_is_thread_safe(clock):
    """The bash tool runs from worker threads; only the free peeks may pass."""
    allowed = []
    rejected = []
    lock = threading.Lock()

    def worker():
        for _ in range(5):
            hit = pg.check_poll_budget(POLL_SCRIPT, 'agent-a', 'sess-t')
            with lock:
                (rejected if hit else allowed).append(hit)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(allowed) == pg.POLL_TARGET_MAX_PEEKS
    assert len(rejected) == 40 - pg.POLL_TARGET_MAX_PEEKS


# --------------------------------------------------------------------------
# bash.execute() integration
# --------------------------------------------------------------------------

class _FakeBackend:
    def __init__(self):
        self.calls = []

    def run_bash(self, script, timeout, env):
        self.calls.append(script)
        return {'exit_code': 0, 'stdout': 'FAKE-RAN', 'stderr': ''}


class _FakeRegistry:
    def __init__(self, backend):
        self._backend = backend

    def get_backend(self, session_id, agent_context):
        return self._backend


@pytest.fixture
def fake_backend(monkeypatch):
    from backend.tools import bash
    backend = _FakeBackend()
    monkeypatch.setattr(bash, 'registry', _FakeRegistry(backend))
    return backend


@pytest.fixture
def guard_on(monkeypatch):
    import config
    from models.db import db

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    db.invalidate_settings_cache()
    db.set_setting('polling_guard_enabled', '1')
    yield
    db.invalidate_settings_cache()


def _agent(**extra):
    agent = {
        'agent_id': 'test-agent',
        'session_id': 'test-poll-budget',
        'is_super': True,
        'safety_checker_enabled': 0,
        'assigned_tool_ids': ['bash', 'monitor'],
    }
    agent.update(extra)
    return agent


def test_bash_execute_rejects_third_poll_of_the_same_target(fake_backend, guard_on,
                                                           clock):
    from backend.tools import bash

    for _ in range(pg.POLL_TARGET_MAX_PEEKS):
        result = bash.execute(_agent(), {'script': POLL_SCRIPT})
        assert result.get('stdout') == 'FAKE-RAN', result
        clock.advance(5)

    result = bash.execute(_agent(), {'script': POLL_SCRIPT})
    error = result.get('error', '')
    assert error.startswith('REJECTED'), result
    assert 'Polling loop detected' in error
    assert 'monitor' in error
    assert 'log_match' in error and 'job_id' in error
    assert result.get('blocked_patterns') == ['polling_wait']
    assert len(fake_backend.calls) == pg.POLL_TARGET_MAX_PEEKS, (
        'the rejected poll must not execute')


def test_bash_execute_ignores_real_work_between_polls(fake_backend, guard_on, clock):
    """Real work must not reset the target counter (the incident's shape)."""
    from backend.tools import bash

    assert bash.execute(_agent(), {'script': POLL_SCRIPT}).get('stdout') == 'FAKE-RAN'
    clock.advance(5)
    assert bash.execute(_agent(), {'script': REAL_WORK_SCRIPT}).get('stdout') == 'FAKE-RAN'
    clock.advance(5)
    assert bash.execute(_agent(), {'script': POLL_SCRIPT}).get('stdout') == 'FAKE-RAN'
    clock.advance(5)
    assert bash.execute(_agent(), {'script': REAL_WORK_SCRIPT}).get('stdout') == 'FAKE-RAN'
    clock.advance(5)

    result = bash.execute(_agent(), {'script': POLL_SCRIPT})
    assert result.get('error', '').startswith('REJECTED'), result
    assert len(fake_backend.calls) == 4


def test_bash_execute_real_work_stays_unaffected(fake_backend, guard_on, clock):
    from backend.tools import bash

    for _ in range(10):
        result = bash.execute(_agent(), {'script': REAL_WORK_SCRIPT})
        assert result.get('stdout') == 'FAKE-RAN', result
        clock.advance(1)
    assert len(fake_backend.calls) == 10


def test_bash_execute_real_work_with_sleep_stays_unaffected(fake_backend, guard_on, clock):
    from backend.tools import bash

    for _ in range(5):
        result = bash.execute(_agent(), {'script': 'sleep 2; git status --short'})
        assert result.get('stdout') == 'FAKE-RAN', result
        clock.advance(1)
    assert len(fake_backend.calls) == 5
