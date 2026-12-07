"""Tests for the polling/wait guard (config flag + bash gate).

The guard rejects bash scripts whose worst-case inline wait exceeds 10
seconds: a long `sleep`, a `sleep` inside a for/while/until loop, cumulative
sleeps, and unevaluable `sleep $VAR` durations. It is a performance control
that lives OUTSIDE the safety pipeline, so the per-agent
`safety_checker_enabled` toggle does not govern it. Its own switch is the
`polling_guard_enabled` DB setting (System -> Settings UI), defaulting to
`config.POLLING_GUARD_ENABLED` and force-disabled by the POLL_GUARD_DISABLED=1
env var.
"""

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    """get_setting() caches in-process; the test DB is per-test, so clear it."""
    from models.db import db
    db.invalidate_settings_cache()
    yield
    db.invalidate_settings_cache()


def _flag_from_subprocess(env_extra=None):
    """Read config.POLLING_GUARD_ENABLED in a clean interpreter."""
    env = {k: v for k, v in os.environ.items() if k != 'POLL_GUARD_DISABLED'}
    env.update(env_extra or {})
    out = subprocess.run(
        [sys.executable, '-c', 'import config; print(config.POLLING_GUARD_ENABLED)'],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip() == 'True'


# --------------------------------------------------------------------------
# Detector: check_polling_wait()
# --------------------------------------------------------------------------

BLOCKED_SCRIPTS = [
    # The two motivating examples: a bounded polling loop and cumulative sleeps.
    "for i in $(seq 1 25); do grep -q DONE /tmp/evonic-xyz-scratchpad/b987.log 2>/dev/null && break; sleep 9; done;",
    "sleep 9; sleep 9; sleep 9",
    # Unbounded loops containing sleep.
    "while true; do grep -q DONE f.log && break; sleep 5; done",
    "until grep -q DONE f.log; do sleep 8; done",
    # Bounded loops over the budget.
    "for i in {1..20}; do check; sleep 1; done",
    "for i in $(seq 1 12); do sleep 1; done",
    # Globs / command substitution -> unknown count.
    "for f in *.log; do tail -1 $f; sleep 2; done",
    # Single long sleeps (suffixes, decimals, infinity).
    "sleep 90", "sleep 2m", "sleep 1h", "sleep 1d", "sleep infinity", "sleep 10.5",
    # Chained sleeps over the budget.
    "sleep 9 && sleep 9",
    # Unevaluable durations (anti-bypass).
    "sleep $INTERVAL",
    "for i in 1 2; do sleep $X; done",
    # Nested loops multiply.
    "for i in $(seq 1 3); do for j in $(seq 1 4); do sleep 2; done; done",
    "for i in $(seq 1 100); do for j in 1 2; do sleep 2; done; done",
    # Sibling loops aggregate past the budget.
    "for i in 1 2; do sleep 3; done; for j in 1 2; do sleep 3; done",
    # C-style for loop.
    "for ((i=0; i<30; i++)); do sleep 1; done",
    # Command-position unevaluable sleeps in other command positions.
    "foo && sleep $X",
    "x=$(sleep $Y)",
]

ALLOWED_SCRIPTS = [
    # A single short wait plus one capture call: the official fallback.
    "sleep 9; cat /tmp/evonic-xyz-scratchpad/b987.log",
    "sleep 10", "sleep 10s", "sleep 0.5", "sleep 0",
    # Exactly at the budget.
    "sleep 9; sleep 1",
    "for i in $(seq 1 2); do sleep 5; done",
    # Small bounded loop.
    "for i in 1 2; do sleep 3; done",
    # Loops without sleep.
    "for f in *.txt; do cat $f; done",
    "while read line; do echo $line; done < file",
    # Not sleeps at all.
    "usleep 99", "echo hi && ls", "tail -f /tmp/x.log",
    # Bare sleep (usage error, exits immediately).
    "sleep", "sleep ; cat f",
    # `sleep` as data (not command position) must not be flagged.
    "grep -rln \"sleep\" unit_tests/",
    "ps aux | grep sleep",
    "sed -i 's/sleep/wait/g' script.sh",
    # Uppercase DONE marker must not be mistaken for the `done` keyword.
    "grep -q DONE f && echo ok",
    "tmux has-session -t x 2>/dev/null && echo RUNNING || echo DONE",
]


@pytest.mark.parametrize('script', BLOCKED_SCRIPTS)
def test_detector_blocks(script):
    from backend.tools.lib.polling_guard import check_polling_wait
    hit = check_polling_wait(script)
    assert hit is not None, f"expected rejection for: {script}"
    assert hit['kind'] in {'polling_loop', 'polling_loop_unbounded', 'long_sleep',
                           'cumulative_sleep', 'unevaluable_sleep'}
    assert hit['reason'] and hit['score'] > 0


@pytest.mark.parametrize('script', ALLOWED_SCRIPTS)
def test_detector_allows(script):
    from backend.tools.lib.polling_guard import check_polling_wait
    assert check_polling_wait(script) is None, f"unexpected rejection for: {script}"


def test_detector_kinds():
    from backend.tools.lib.polling_guard import check_polling_wait
    assert check_polling_wait("sleep 90")['kind'] == 'long_sleep'
    assert check_polling_wait("sleep 9; sleep 9; sleep 9")['kind'] == 'cumulative_sleep'
    assert check_polling_wait("while true; do sleep 5; done")['kind'] == 'polling_loop_unbounded'
    assert check_polling_wait("for i in $(seq 1 25); do sleep 9; done")['kind'] == 'polling_loop'
    assert check_polling_wait("sleep $X")['kind'] == 'unevaluable_sleep'
    # The bounded-loop verdict carries the arithmetic for the message.
    hit = check_polling_wait("for i in $(seq 1 25); do sleep 9; done")
    assert hit['iterations'] == 25 and hit['total_seconds'] == 225


# --------------------------------------------------------------------------
# Config flag
# --------------------------------------------------------------------------

def test_flag_defaults_on():
    """Without the env var the guard is enabled (fail-safe default)."""
    assert _flag_from_subprocess() is True


def test_env_var_disables_flag():
    """POLL_GUARD_DISABLED=1 force-disables the guard."""
    assert _flag_from_subprocess({'POLL_GUARD_DISABLED': '1'}) is False


def test_flag_truthy_values():
    """Only 1/true/yes/on are treated as truthy (via _get_env_bool)."""
    assert _flag_from_subprocess({'POLL_GUARD_DISABLED': 'true'}) is False
    assert _flag_from_subprocess({'POLL_GUARD_DISABLED': 'yes'}) is False


def test_flag_garbage_value_keeps_guard_on():
    """Unrecognised values are falsy -> guard stays enabled."""
    assert _flag_from_subprocess({'POLL_GUARD_DISABLED': 'maybe'}) is True


# --------------------------------------------------------------------------
# bash.py helper
# --------------------------------------------------------------------------

def test_helper_honours_config(monkeypatch):
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', False, raising=False)
    assert bash._polling_guard_enabled() is False

    # Config on -> falls through to the DB setting, which defaults to '1'.
    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    assert bash._polling_guard_enabled() is True


def test_helper_follows_db_setting(monkeypatch):
    """With the env var unset, System > Settings (the DB setting) decides."""
    import config
    from backend.tools import bash
    from models.db import db

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    db.set_setting('polling_guard_enabled', '0')
    assert bash._polling_guard_enabled() is False

    db.set_setting('polling_guard_enabled', '1')
    assert bash._polling_guard_enabled() is True


def test_env_force_disable_beats_db_setting(monkeypatch):
    """POLL_GUARD_DISABLED=1 wins even when the DB setting says enabled."""
    import config
    from backend.tools import bash
    from models.db import db

    db.set_setting('polling_guard_enabled', '1')
    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', False, raising=False)
    assert bash._polling_guard_enabled() is False


def test_helper_fails_safe_when_db_unavailable(monkeypatch):
    """A DB error must leave the guard enabled (fail safe)."""
    import config
    from backend.tools import bash
    from models.db import db

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)

    def _boom(*args, **kwargs):
        raise RuntimeError('simulated db failure')

    monkeypatch.setattr(db, 'get_setting', _boom)
    assert bash._polling_guard_enabled() is True


def test_helper_fails_safe_when_config_unimportable(monkeypatch):
    """Any error while reading config must leave the guard enabled."""
    import builtins
    from backend.tools import bash

    real_import = builtins.__import__

    def _boom(name, *args, **kwargs):
        if name == 'config':
            raise ImportError('simulated config failure')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', _boom)
    assert bash._polling_guard_enabled() is True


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


def _trusted_agent(**extra):
    # is_super + safety_checker_enabled=0 keeps the HMADS pipeline out of the
    # way so the assertion is about the polling guard alone.
    agent = {'session_id': 'test-polling-guard', 'is_super': True,
             'safety_checker_enabled': 0}
    agent.update(extra)
    return agent


POLLING_SCRIPTS = [
    "for i in $(seq 1 25); do grep -q DONE f.log 2>/dev/null && break; sleep 9; done;",
    "sleep 9; sleep 9; sleep 9",
    "while true; do sleep 5; done",
    "sleep 90",
]


@pytest.mark.parametrize('script', POLLING_SCRIPTS)
def test_guard_blocks_polling_when_enabled(script, fake_backend, monkeypatch):
    import config
    from backend.tools import bash
    from models.db import db

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    db.set_setting('polling_guard_enabled', '1')
    result = bash.execute(_trusted_agent(), {'script': script})

    assert result.get('level') == 'dangerous', result
    assert 'approval_info' not in result, \
        'polling must be auto-rejected, not sent for approval'
    assert result.get('error', '').startswith('REJECTED'), result
    assert result.get('blocked_patterns') == ['polling_wait'], result
    assert fake_backend.calls == [], 'polling script must not reach the backend'


def test_guard_error_recommends_monitor_when_assigned(fake_backend, monkeypatch):
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    agent = _trusted_agent(assigned_tool_ids=['bash', 'monitor'])
    result = bash.execute(agent, {'script': 'sleep 90'})

    error = result.get('error', '')
    assert 'monitor' in error
    assert 'job_id' in error and 'log_match' in error
    assert 'sleep 9 or less' in error


def test_guard_error_falls_back_without_monitor(fake_backend, monkeypatch):
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    agent = _trusted_agent(assigned_tool_ids=['bash'])
    result = bash.execute(agent, {'script': 'sleep 90'})

    error = result.get('error', '')
    assert 'not available to you' in error
    assert 'sleep 9 or less' in error


def test_guard_allows_short_wait_when_enabled(fake_backend, monkeypatch):
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    result = bash.execute(_trusted_agent(), {'script': 'sleep 9; cat f.log'})

    assert result.get('stdout') == 'FAKE-RAN', result
    assert fake_backend.calls == ['sleep 9; cat f.log']


def test_guard_allows_polling_when_disabled(fake_backend, monkeypatch):
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', False, raising=False)
    result = bash.execute(_trusted_agent(), {'script': 'sleep 90'})

    assert result.get('stdout') == 'FAKE-RAN', result
    assert fake_backend.calls == ['sleep 90']


def test_guard_disabled_via_db_setting(fake_backend, monkeypatch):
    """Toggling the System > Settings switch off lets polling scripts run."""
    import config
    from backend.tools import bash
    from models.db import db

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    db.set_setting('polling_guard_enabled', '0')
    result = bash.execute(_trusted_agent(), {'script': 'sleep 90'})

    assert result.get('stdout') == 'FAKE-RAN', result
    assert fake_backend.calls == ['sleep 90']


def test_skip_safety_bypasses_guard(fake_backend, monkeypatch):
    """Post-approval re-execution sets _skip_safety and must not re-prompt."""
    import config
    from backend.tools import bash

    monkeypatch.setattr(config, 'POLLING_GUARD_ENABLED', True, raising=False)
    agent = _trusted_agent()
    agent['_skip_safety'] = True
    result = bash.execute(agent, {'script': 'sleep 90'})

    assert result.get('stdout') == 'FAKE-RAN', result
    assert fake_backend.calls == ['sleep 90']