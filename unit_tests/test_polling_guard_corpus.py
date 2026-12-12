"""Regression corpus for the poll classifier, built from a real incident.

The investigation of session ``pbnu_sen-c572451f``
(artifact ``investigation-polling-nudge-pbnu_sen.md``) found that
``polling_guard.is_poll_mode()`` classified **0 of 28** real build-status polls
as poll-mode, so the per-session budget nudge never fired once while the agent
re-read a build log every ~15 s for 7½ minutes.

This file pins the fixes with the exact scripts from that session:

* quoted ``\\|`` inside a grep alternation must not split the command;
* ``$( ... )`` must be classified recursively instead of disqualifying the
  script (``tail -2 dir/$(ls -t dir | head -1)`` is a read of two files);
* the read vocabulary must cover the probes agents actually use on a running
  process (``cut``, ``ps``, ``pgrep``, ``pstree``, ``du``, ``wc``, ``jq``, ...);
* the budget must be keyed by the watched target, not reset by unrelated work.

The corpus holds every build-status probe from the incident window (28 counted
in the investigation plus one more probe at 11:20:28), so a future change
cannot silently regress any of them.
"""

import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from backend.tools.lib import polling_guard as pg  # noqa: E402

BUILD_LOG = '/tmp/evonic-pbnu_sen-scratchpad/fe-build.log'

# (time WIB, script) straight from agents/pbnu_sen/sessions/c572451f.jsonl.
INCIDENT_POLLS = [
    ('11:13:31', 'grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; tail -4 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:13:44', 'grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; tail -3 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; ps aux | grep -c "[n]ext build\\|[n]pm install"'),
    ('11:14:04', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Failed to compile\\|Compiled successfully" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -10; tail -5 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:14:33', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Failed to compile\\|Compiled successfully" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; ls -la /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules 2>/dev/null | head -2'),
    ('11:14:41', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -4 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:14:44', 'ps -o pid,etime,cmd -C node 2>/dev/null | head -5; ps aux | grep "[n]pm" | head -3; du -sh /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules'),
    ('11:15:12', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:15:15', 'ps -o pid,etime,pcpu,cmd -p 874395 --ppid 874395 2>/dev/null | head; pgrep -fa "npm install" | head -3; du -sh /home/pbnu/.npm/_cacache 2>/dev/null'),
    ('11:15:45', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:15:49', 'ps -o pid,etime,pcpu,stat,wchan -p 874397; ls -t /home/pbnu/.npm/_logs | head -1; tail -5 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) 2>/dev/null | cut -c1-200'),
    ('11:16:38', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile\\|Error:" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -3 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:17:27', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:17:41', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log; ps -o etime,pcpu -p 874397 2>/dev/null'),
    ('11:17:45', 'date "+%H:%M:%S"; tail -1 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | cut -c1-120'),
    ('11:17:48', 'tail -3 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-160'),
    ('11:17:58', 'grep -n "NPM_EXIT\\|BUILD_EXIT\\|Compiled successfully\\|Failed to compile" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -5; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:18:01', 'tail -2 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-140; ps -o etime,pcpu -p 874397 2>/dev/null'),
    ('11:18:05', 'sleep 8; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-110'),
    ('11:18:28', 'grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-110'),
    ('11:18:37', 'sleep 8; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100'),
    ('11:18:52', 'sleep 8; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100'),
    ('11:19:35', 'grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-100; ps -o etime,pcpu -p 874397 2>/dev/null'),
    ('11:19:39', 'sleep 9; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-90'),
    ('11:19:51', 'ps -o etime,pcpu,stat -p 874397; ls -t /home/pbnu/.npm/_logs | head -1; du -sh /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules'),
    ('11:19:54', 'sleep 9; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; tail -2 /tmp/evonic-pbnu_sen-scratchpad/fe-build.log'),
    ('11:20:08', 'pstree -p 874397 2>/dev/null | head -5; ps --ppid 874397 -o pid,etime,pcpu,cmd | head -5; tail -1 /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1) | cut -c1-90'),
    ('11:20:11', 'sleep 9; grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -3; ps -o etime,pcpu -p 874397 2>/dev/null'),
    ('11:20:28', 'sleep 9; grep -c "http fetch" /home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1); grep -n "NPM_EXIT\\|BUILD_EXIT" /tmp/evonic-pbnu_sen-scratchpad/fe-build.log | tail -2; du -sh /home/pbnu/code-repo/pbnu-digital/digital-correspondence/digital-correspondence-frontend/node_modules'),
    ('11:20:41', 'L=/home/pbnu/.npm/_logs/$(ls -t /home/pbnu/.npm/_logs | head -1); wc -l $L; tail -2 $L | cut -c1-120; ps -o etime,pcpu,stat -p 874397'),
]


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


# ---------------------------------------------------------------------------
# The 28+1 real polls of the incident
# ---------------------------------------------------------------------------

def test_corpus_matches_the_investigation():
    """At least the 28 polls the investigation counted are in the corpus."""
    assert len(INCIDENT_POLLS) >= 28


@pytest.mark.parametrize('when, script', INCIDENT_POLLS,
                         ids=[when for when, _ in INCIDENT_POLLS])
def test_incident_poll_is_poll_mode(when, script):
    assert pg.is_poll_mode(script) is True, f'{when}: {script}'


def test_incident_polls_collapse_onto_the_build_log_target():
    """Near-identical polls of one log must share one budget key."""
    targets = [pg.poll_target(script) for _, script in INCIDENT_POLLS]
    build_log_polls = targets.count('file:' + BUILD_LOG)
    assert build_log_polls >= 20, targets
    # The rest inspect the process or the npm log directory: a handful of
    # coarse buckets, never one key per call.
    assert len(set(targets)) <= 8, sorted(set(targets))


# ---------------------------------------------------------------------------
# Segment splitting: quotes and escapes are data, not separators
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('script', [
    'grep -n "NPM_EXIT\\\\|BUILD_EXIT" /tmp/x.log',
    'grep -n "A|B" /tmp/x.log',
    "grep -n 'A|B' /tmp/x.log",
    'grep -n "A;B" /tmp/x.log',
    'grep -n "A&&B" /tmp/x.log',
])
def test_quoted_separators_do_not_split_the_command(script):
    assert pg.is_poll_mode(script) is True, script


def test_segment_splitter_keeps_quoted_pipes_inside_one_segment():
    segments = pg._split_segments('grep -n "A|B" /tmp/x.log; tail -2 /tmp/x.log')
    assert segments == ['grep -n "A|B" /tmp/x.log', 'tail -2 /tmp/x.log']


def test_unquoted_separators_still_split():
    assert pg._split_segments('a && b || c; d | e') == ['a', 'b', 'c', 'd', 'e']


# ---------------------------------------------------------------------------
# Command substitution is classified recursively
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('script', [
    'tail -2 /home/u/.npm/_logs/$(ls -t /home/u/.npm/_logs | head -1)',
    'tail -3 /home/u/.npm/_logs/$(ls -t /home/u/.npm/_logs | head -1) | cut -c1-160',
    'L=/home/u/.npm/_logs/$(ls -t /home/u/.npm/_logs | head -1); wc -l $L',
    'L=/x/$(ls -t /x | head -1); tail -2 $L | cut -c1-120; ps -o etime -p 4242',
])
def test_command_substitution_of_a_read_is_a_poll(script):
    assert pg.is_poll_mode(script) is True, script


@pytest.mark.parametrize('script', [
    'tail -2 /tmp/x/$(rm -rf /tmp/x)',
    'tail -2 /tmp/x/$(curl -sSf http://example.com/build)',
    'tail -2 /tmp/x/$(git rev-parse HEAD)',
    'L=$(touch /tmp/x/marker); wc -l $L',
])
def test_command_substitution_of_a_write_is_real_work(script):
    assert pg.is_poll_mode(script) is False, script


# ---------------------------------------------------------------------------
# Read vocabulary: the process/log probes agents really write
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('script', [
    'cut -c1-100 /tmp/build.log',
    'ps -o etime,pcpu -p 4242',
    'ps aux | grep -c "[n]ext build\\\\|[n]pm install"',
    'pgrep -fa "npm install"',
    'pstree -p 4242',
    'jobs',
    'du -sh /tmp/job/node_modules',
    'df -h /tmp',
    'wc -l /tmp/build.log',
    'jq -r .status /tmp/state.json',
    'stat -c %s /tmp/build.log',
    'sed -n 1,40p /tmp/build.log',
    'sort -u /tmp/build.log',
    'tail -f /tmp/build.log',
])
def test_read_vocabulary_counts_as_polling(script):
    assert pg.is_poll_mode(script) is True, script


@pytest.mark.parametrize('script', [
    "sed -i 's/a/b/' /tmp/build.log",
    'sort -o /tmp/out.txt /tmp/build.log',
    'find /tmp -name "*.log" -delete',
    'find /tmp -name "*.log" -exec rm {} \\;',
    'tee /tmp/build.log',
    'cat /tmp/build.log | xargs rm',
    'echo done > /tmp/build.log',
    'ps aux | grep next >> /tmp/ps.txt',
])
def test_writing_forms_are_never_polls(script):
    assert pg.is_poll_mode(script) is False, script


# ---------------------------------------------------------------------------
# Target extraction
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('script, target', [
    ('tail -3 /tmp/build.log', 'file:/tmp/build.log'),
    ('grep -n "A|B" /tmp/x/out.err', 'file:/tmp/x/out.err'),
    ('ps -o etime -p 4242', 'pid:4242'),
    ('tmux capture-pane -p -t build', 'tmux:build'),
    ('du -sh /tmp/x/node_modules', 'dir:/tmp/x/node_modules'),
    ('tail -2 $(ls -t /tmp/logs | head -1)', 'dir:/tmp/logs'),
    ('sleep 9', 'session'),
    ('', 'session'),
])
def test_poll_target(script, target):
    assert pg.poll_target(script) == target


def test_poll_target_prefers_the_log_over_the_pid():
    """A script that tails the log *and* checks the pid is still one target."""
    script = ('grep -n "NPM_EXIT" /tmp/build.log | tail -2; '
              'ps -o etime,pcpu -p 4242')
    assert pg.poll_target(script) == 'file:/tmp/build.log'


# ---------------------------------------------------------------------------
# Target-keyed budget
# ---------------------------------------------------------------------------

POLL_A = 'tail -3 /tmp/build-a.log'
POLL_A_VARIANT = 'grep -n "BUILD_EXIT" /tmp/build-a.log | tail -2'
POLL_B = 'tail -3 /tmp/build-b.log'
REAL_WORK = 'git commit -q -m "wip"'
REAL_WORK_READ = 'grep -rn "NPM_EXIT" backend/tools'


def _poll(clock, script, session='sess-1', agent='agent-a', advance=5.0):
    hit = pg.check_poll_budget(script, agent, session)
    clock.advance(advance)
    return hit


def test_two_peeks_are_free_and_the_third_is_refused(clock):
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A) is None
    hit = _poll(clock, POLL_A)
    assert hit is not None
    assert hit['kind'] == 'poll_budget'
    assert hit['poll_calls'] == 3
    assert hit['target'] == 'file:/tmp/build-a.log'
    assert 'monitor' in hit['reason']
    assert 'build-a.log' in hit['reason']
    assert hit['score'] > 0


def test_interleaved_real_work_does_not_reset_the_counter(clock):
    """The incident's shape: commit / grep / python between polls."""
    assert _poll(clock, POLL_A) is None
    assert pg.check_poll_budget(REAL_WORK, 'agent-a', 'sess-1') is None
    clock.advance(5)
    assert _poll(clock, POLL_A_VARIANT) is None
    assert pg.check_poll_budget(REAL_WORK_READ, 'agent-a', 'sess-1') is None
    clock.advance(5)
    assert pg.check_poll_budget("sed -i 's/a/b/' app.py", 'agent-a', 'sess-1') is None
    clock.advance(5)
    hit = _poll(clock, POLL_A)
    assert hit is not None
    assert hit['poll_calls'] == 3


def test_near_identical_polls_of_the_same_log_share_one_counter(clock):
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A_VARIANT) is None
    assert _poll(clock, 'tail -1 /tmp/build-a.log | cut -c1-80') is not None


def test_polling_a_second_target_is_not_penalised(clock):
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_B) is None
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_B) is None
    # Both targets are now at two peeks; each is refused on its own third.
    assert _poll(clock, POLL_A) is not None
    assert _poll(clock, POLL_B) is not None


def test_switching_to_new_work_is_not_penalised(clock):
    for _ in range(20):
        assert pg.check_poll_budget(REAL_WORK, 'agent-a', 'sess-1') is None
        clock.advance(1)
    assert _poll(clock, POLL_A) is None


def test_polls_of_another_session_or_agent_are_separate(clock):
    for _ in range(2):
        assert _poll(clock, POLL_A) is None
        assert _poll(clock, POLL_A, session='sess-2') is None
    assert _poll(clock, POLL_A) is not None
    # A different agent on the same session id keeps its own counter.
    assert _poll(clock, POLL_A, agent='agent-b') is None


def test_an_idle_target_expires_after_the_burst_gap(clock):
    for _ in range(2):
        assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A) is not None

    clock.advance(pg.POLL_TARGET_BURST_GAP_SECONDS + 1)
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A) is not None


def test_a_dead_process_resolves_the_target(clock, monkeypatch):
    alive = {'value': True}
    monkeypatch.setattr(pg, '_pid_alive', lambda pid: alive['value'])
    poll_pid = 'ps -o etime,pcpu -p 4242'
    assert _poll(clock, poll_pid) is None
    assert _poll(clock, poll_pid) is None
    assert _poll(clock, poll_pid) is not None

    # The build finished: the wait this counter belonged to is over.
    alive['value'] = False
    assert _poll(clock, poll_pid) is None


def test_mark_wait_resolved_clears_one_session(clock):
    for _ in range(2):
        assert _poll(clock, POLL_A) is None
        assert _poll(clock, POLL_A, session='sess-2') is None
    pg.mark_wait_resolved('agent-a', 'sess-1')
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_A, session='sess-2') is not None


def test_mark_wait_resolved_clears_one_target(clock):
    for _ in range(2):
        assert _poll(clock, POLL_A) is None
        assert _poll(clock, POLL_B) is None
    pg.mark_wait_resolved('agent-a', 'sess-1', target='file:/tmp/build-a.log')
    assert _poll(clock, POLL_A) is None
    assert _poll(clock, POLL_B) is not None


def test_session_ceiling_stops_target_rotation(clock):
    """Rotating targets must not make the per-target cap toothless."""
    hit = None
    for index in range(pg.POLL_BUDGET_MAX_CALLS + 2):
        hit = _poll(clock, f'tail -2 /tmp/rotating-{index}.log', advance=1.0)
    assert hit is not None
    assert 'ceiling' in hit['reason']


def test_tracked_sessions_are_capped(clock):
    """A long-lived process must not accumulate sessions without bound."""
    for index in range(pg.POLL_BUDGET_MAX_SESSIONS + 40):
        pg.check_poll_budget(POLL_A, 'agent-a', f'sess-{index}')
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
            hit = pg.check_poll_budget(POLL_A, 'agent-a', 'sess-t')
            with lock:
                (rejected if hit else allowed).append(hit)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(allowed) == pg.POLL_TARGET_MAX_PEEKS
    assert len(rejected) == 40 - pg.POLL_TARGET_MAX_PEEKS
