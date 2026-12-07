"""
polling_guard — detect bash scripts that block the turn to wait/poll.

Inline waiting stalls the whole agent turn: a long `sleep`, a `sleep`
inside a `for`/`while`/`until` loop, or a run of short sleeps that add up
to more than 10 seconds. The `monitor` tool exists precisely for this: it
checks in the background and notifies exactly once when the condition is
met.

Like the root filesystem scan guard, this is a performance/UX control that
is deliberately independent of the trust pipeline: it fires for ALL agents
— including super agents and agents with safety_checker_enabled=0 —
because a stalled turn is a hazard regardless of trust. Opt-out is via the
POLL_GUARD_DISABLED=1 env var (config.POLLING_GUARD_ENABLED) or the
polling_guard_enabled DB setting (System > Settings UI). bash.py also gates
on `_skip_safety`, so a script a human already approved runs as approved.

Rejections (worst-case semantics — an early `break` does not lower the
estimate):

1. A single `sleep` longer than 10 seconds (GNU suffixes s/m/h/d, decimals,
   `infinity`)                        -> kind "long_sleep"
2. A `for`/`while`/`until`/`select` loop containing `sleep`:
   - iteration count unknown/unbounded (while/until, `for i in $(cmd)`,
     globs, C-style with non-numeric bounds)
                                      -> kind "polling_loop_unbounded"
   - bounded: iterations x sleep > 10s (nested loops multiply)
                                      -> kind "polling_loop"
3. Unevaluable `sleep` duration (variable/expression — anti-bypass so
   `sleep $X` with X=300 cannot slip through)
                                      -> kind "unevaluable_sleep"
4. Cumulative: the script's total worst-case inline wait (top-level loop
   totals + sleeps outside loops) > 10s
                                      -> kind "cumulative_sleep"

Still allowed: a single short wait (`sleep 9`, `sleep 10`) followed by one
capture call — the official fallback when `monitor` is not assigned to the
agent. `usleep` and `tail -f` are not matched (the system's own monitor
script uses `tail -f`).

Per-session budget (the check above is per script and stateless, which an
agent can loop around with `sleep 9; cat marker.log` forever): a session may
make at most POLL_BUDGET_MAX_CALLS poll-mode calls within
POLL_BUDGET_WINDOW_SECONDS. A call is poll-mode only when the whole script
merely waits and reads state — `sleep` plus `tmux capture-pane`, or
`cat`/`tail`/`head`/`grep` of a marker/log file, a bare `capture-pane`, or a
bare read of a marker/log file. Every command in the script must be on a
small read-only allowlist, and shell writes, command substitution and
backticks disqualify it outright, so real work (build, test, git, package
manager, file edits) is never classified as polling, even with a `sleep`.
Any non-poll bash call from the same session clears its history (this module
has no turn-end hook; a turn that never runs another bash call keeps its
history only until the window expires). State is in-process, keyed by
`(agent_id, session_id)`, guarded by a lock, and bounded by the window plus
POLL_BUDGET_MAX_SESSIONS.

Known limitation, consistent with the other guards: comments and quoted
strings are not stripped, so `# sleep 90` or `echo "sleep 90"` are false
positives. The guard has its own toggle for that.

Usage:
    from backend.tools.lib.polling_guard import check_polling_wait

    hit = check_polling_wait("for i in $(seq 1 25); do check; sleep 9; done")
    if hit:
        # hit: {"kind", "reason", "score", "total_seconds", "iterations",
        #       "sleep_seconds"}
        ...
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, deque

# Total inline wait budget per script, in seconds. `sleep 10` exactly is
# allowed; anything whose worst-case blocking wait exceeds this is rejected.
WAIT_LIMIT_SECONDS = 10.0

# Session budget: at most this many poll-mode calls in this sliding window.
# A single short peek stays possible; the fourth poll in two minutes is not.
POLL_BUDGET_MAX_CALLS = 3
POLL_BUDGET_WINDOW_SECONDS = 120.0
# Hard cap on tracked sessions so a long-lived process cannot leak memory.
POLL_BUDGET_MAX_SESSIONS = 256
# Upper bound on remembered timestamps per session (a hammering agent would
# otherwise append one float per rejected call until the window slides).
_POLL_HISTORY_MAXLEN = 64

_INF = float("inf")

# --- sleep parsing ----------------------------------------------------------

# `sleep <duration>` with a parseable duration (GNU suffixes s/m/h/d,
# decimals, `infinity`). `usleep` does not match: there is no word boundary
# between the 'u' and 'sleep' inside it. Case-sensitive on purpose: bash
# commands are case-sensitive, so `SLEEP 90` is not a wait.
_SLEEP_DUR_RE = re.compile(
    r"\bsleep\s+(infinity|(\d+(?:\.\d+)?)([smhd]?)\b)",
)
_SLEEP_ANY_RE = re.compile(r"\bsleep\b")

_UNIT_SECONDS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

# A `sleep` followed by one of these (or nothing on its line) got no
# argument: usage error, exits immediately — not a wait.
_NO_ARG_STARTS = ";|&)}"

# A command-position `sleep` starts a line or follows a shell separator /
# loop keyword. Used to tell `sleep $X` (a wait) from `grep sleep file`
# (sleep as data), so the unevaluable-duration rule only fires on real
# waits.
_CMD_POS_END_RE = re.compile(r"(?:[;|&({!`]|\b(?:do|then|else|elif))\s*$")


def _command_position(script: str, pos: int) -> bool:
    """True when the token at `pos` starts a command rather than being an
    argument of one (look at the text before it on the same line)."""
    line_start = script.rfind("\n", 0, pos) + 1
    prefix = script[line_start:pos].rstrip()
    if not prefix:
        return True
    return bool(_CMD_POS_END_RE.search(prefix))


def _find_sleeps(script: str) -> list:
    """Return [(position, seconds_or_None)]; None = unevaluable duration.

    A command-position `sleep` whose argument is a variable/expression is
    reported with None so the caller can reject it instead of guessing
    (anti-bypass). `sleep` appearing as data (e.g. `grep sleep file`) is
    not a wait and is skipped.
    """
    durations = {}
    for m in _SLEEP_DUR_RE.finditer(script):
        if m.group(1).lower() == "infinity":
            durations[m.start()] = _INF
        else:
            durations[m.start()] = float(m.group(2)) * _UNIT_SECONDS[m.group(3).lower()]
    out = []
    for m in _SLEEP_ANY_RE.finditer(script):
        if m.start() in durations:
            out.append((m.start(), durations[m.start()]))
            continue
        # Not a parseable duration. Only a command-position `sleep` with a
        # non-separator argument counts as an unevaluable wait; a bare
        # `sleep` (usage error, exits immediately) is not a wait.
        if not _command_position(script, m.start()):
            continue
        line_rest = script[m.end():].split("\n", 1)[0].lstrip()
        if line_rest and line_rest[0] not in _NO_ARG_STARTS:
            out.append((m.start(), None))
    return out


# --- loop detection ---------------------------------------------------------

# Header: keyword plus everything up to the first `do`. Non-greedy, so a
# nested loop's own header is found separately by finditer. Case-sensitive
# on purpose: bash keywords are lowercase, and an uppercase `DONE` marker
# string (e.g. `grep -q DONE`) must not be mistaken for the `done` keyword.
_LOOP_HEADER_RE = re.compile(
    r"\b(for|while|until|select)\b(.*?)\bdo\b",
    re.DOTALL,
)
# `do`/`done` tokens for depth-matching the loop body (nesting-safe). The
# alternation is boundary-safe: in "done" the `do` branch fails the trailing
# \b (o->n are both word chars) and `done` matches instead.
_DO_DONE_RE = re.compile(r"\b(do|done)\b")

_SEQ_RE = re.compile(r"\bseq\s+(-?\d+(?:\s+-?\d+)?(?:\s+-?\d+)?)")
_BRACE_RANGE_RE = re.compile(r"\{(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?\}")
_C_FOR_RE = re.compile(r"\(\s*\w+\s*=\s*(-?\d+)\s*;\s*\w+\s*(<=?)\s*(-?\d+)")
_IN_CLAUSE_RE = re.compile(r"\bin\b(.*)$", re.IGNORECASE | re.DOTALL)

# Loop kinds whose iteration count is never bounded by the clause.
_UNBOUNDED_KINDS = {"while", "until", "select"}


def _iter_count(clause: str):
    """Worst-case iteration count for a `for` loop's clause; None = unknown.

    Understands C-style `for ((i=0;i<N;i++))`, `seq`, brace ranges
    `{A..B..S}` and literal word lists. Command substitutions, globs and
    anything else evaluate to None (unknown -> treated as unbounded).
    """
    m = _C_FOR_RE.search(clause)
    if m:
        a, op, b = int(m.group(1)), m.group(2), int(m.group(3))
        return (b - a) if op == "<" else (b - a + 1)
    m = _SEQ_RE.search(clause)
    if m:
        nums = [int(x) for x in m.group(1).split()]
        if len(nums) == 1:
            return nums[0] if nums[0] > 0 else 0
        if len(nums) == 2:
            return abs(nums[1] - nums[0]) + 1
        step = nums[2]
        if step == 0:
            return None
        span = nums[1] - nums[0]
        if (step > 0) != (span >= 0):
            return 0  # inconsistent step: seq emits nothing
        return abs(span) // abs(step) + 1
    m = _BRACE_RANGE_RE.search(clause)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if m.group(3):
            step = int(m.group(3))
            if step == 0:
                return None
        else:
            step = 1 if b >= a else -1
        span = b - a
        if (step > 0) != (span >= 0):
            return 0
        return abs(span) // abs(step) + 1
    m = _IN_CLAUSE_RE.search(clause)
    if m:
        items = m.group(1).strip().rstrip(";").strip()
        if not items:
            return None
        if any(ch in items for ch in "$`*?"):
            return None  # command substitution / glob -> unknown count
        return len(items.split())
    return None


def _match_done(script: str, pos: int) -> int:
    """Index just past the `done` closing the loop whose `do` ends at pos."""
    depth = 1
    for m in _DO_DONE_RE.finditer(script, pos):
        if m.group(1).lower() == "do":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                return m.end()
    return len(script)  # unbalanced script: treat the rest as the body


def _find_loops(script: str) -> list:
    """Return [(start, end, kind, iters)] for every loop header found."""
    loops = []
    for m in _LOOP_HEADER_RE.finditer(script):
        kind = m.group(1).lower()
        iters = None if kind in _UNBOUNDED_KINDS else _iter_count(m.group(2))
        loops.append((m.start(), _match_done(script, m.end()), kind, iters))
    return loops


# --- verdict ----------------------------------------------------------------

_SCORES = {
    "polling_loop_unbounded": 85,
    "poll_budget": 80,
    "polling_loop": 75,
    "long_sleep": 70,
    "unevaluable_sleep": 65,
    "cumulative_sleep": 60,
}


def _fmt(num) -> str:
    """Compact number formatting for human-readable reasons."""
    if num is None:
        return "?"
    if num == _INF:
        return "inf"
    if float(num).is_integer():
        return str(int(num))
    return f"{num:g}"


def _verdict(kind: str, reason: str, total_seconds=None, iterations=None,
             sleep_seconds=None) -> dict:
    return {
        "kind": kind,
        "reason": reason,
        "score": _SCORES[kind],
        "total_seconds": total_seconds,
        "iterations": iterations,
        "sleep_seconds": sleep_seconds,
    }


def check_polling_wait(script: str):
    """Return a rejection dict when `script` blocks the turn for > 10s.

    Returns None when the script is fine (no waits, or all waits within the
    budget). Worst-case semantics: iteration counts and sleep durations are
    taken at face value; an early `break` does not lower the estimate.
    """
    if not script or not script.strip():
        return None

    loops = _find_loops(script)
    sleeps = _find_sleeps(script)
    if not sleeps:
        return None

    n = len(loops)

    # Attribute every sleep to the innermost loop region containing it.
    direct = [[] for _ in range(n)]
    outside = []
    for pos, secs in sleeps:
        best, best_size = -1, None
        for i, (start, end, _kind, _iters) in enumerate(loops):
            if start < pos < end:
                size = end - start
                if best_size is None or size < best_size:
                    best, best_size = i, size
        if best == -1:
            outside.append(secs)
        else:
            direct[best].append(secs)

    # Parent map: the smallest loop region containing each loop.
    parent = [-1] * n
    for j in range(n):
        sj, ej = loops[j][0], loops[j][1]
        best, best_size = -1, None
        for i in range(n):
            if i == j:
                continue
            si, ei = loops[i][0], loops[i][1]
            if si < sj and ej < ei:
                size = ei - si
                if best_size is None or size < best_size:
                    best, best_size = i, size
        parent[j] = best
    children = [[] for _ in range(n)]
    for j in range(n):
        if parent[j] >= 0:
            children[parent[j]].append(j)

    # Worst-case wait per loop, computed inside-out so nested loops multiply
    # correctly (outer iterations x inner total).
    dmax = [0.0] * n          # longest directly-attributed sleep
    per_iter = [0.0] * n      # direct sleeps + nested-loop cost
    child_cost = [0.0] * n    # accumulated nested-loop totals
    contains = [False] * n    # any sleep directly or in a nested loop
    uneval = [False] * n      # any unevaluable sleep inside
    unb_kind = [None] * n     # kind of the unbounded loop inside (propagated)
    total = [0.0] * n

    for i in sorted(range(n), key=lambda i: loops[i][1] - loops[i][0]):
        _start, _end, kind, iters = loops[i]
        direct_secs = [s for s in direct[i] if s is not None]
        dmax[i] = max(direct_secs, default=0.0)
        per_iter[i] = dmax[i] + child_cost[i]
        contains[i] = bool(direct[i]) or any(contains[c] for c in children[i])
        uneval[i] = any(s is None for s in direct[i]) or \
            any(uneval[c] for c in children[i])
        if iters is None and contains[i]:
            unb_kind[i] = kind
        else:
            unb_kind[i] = next((unb_kind[c] for c in children[i]
                                if unb_kind[c]), None)
        if unb_kind[i]:
            total[i] = _INF
        elif iters is not None:
            total[i] = iters * per_iter[i]
        else:
            total[i] = 0.0  # unbounded loop that never waits
        if parent[i] >= 0:
            child_cost[parent[i]] += total[i]

    # Judge loops outermost-first so the dominant construct names the reason.
    for i in sorted(range(n), key=lambda i: loops[i][1] - loops[i][0],
                    reverse=True):
        _start, _end, _kind, iters = loops[i]
        if unb_kind[i]:
            return _verdict(
                "polling_loop_unbounded",
                f"`{unb_kind[i]}` loop containing `sleep` — the iteration "
                f"count is unbounded, so the worst-case wait is unknown "
                f"(forever)",
            )
        if uneval[i]:
            return _verdict(
                "unevaluable_sleep",
                "`sleep` duration inside the loop could not be evaluated "
                "(variable or expression) — use a literal number of 10 "
                "seconds or less, or wait with the `monitor` tool",
            )
        if total[i] > WAIT_LIMIT_SECONDS:
            return _verdict(
                "polling_loop",
                f"polling loop: {_fmt(total[i])}s worst-case wait over "
                f"{iters} iterations, exceeding the "
                f"{_fmt(WAIT_LIMIT_SECONDS)}s budget",
                total_seconds=total[i], iterations=iters,
                sleep_seconds=dmax[i] or None,
            )

    # Sleeps outside every loop.
    known_outside = [s for s in outside if s is not None]
    if any(s is None for s in outside):
        return _verdict(
            "unevaluable_sleep",
            "`sleep` duration could not be evaluated (variable or "
            "expression) — use a literal number of 10 seconds or less, or "
            "wait with the `monitor` tool",
        )
    if known_outside and max(known_outside) > WAIT_LIMIT_SECONDS:
        mx = max(known_outside)
        dur = "infinity" if mx == _INF else f"{_fmt(mx)}s"
        return _verdict(
            "long_sleep",
            f"blocking `sleep {dur}` exceeds the "
            f"{_fmt(WAIT_LIMIT_SECONDS)}s wait budget",
            total_seconds=mx, sleep_seconds=mx,
        )

    # Cumulative: the script's total worst-case inline wait is the sum of
    # top-level loop totals plus the sleeps outside loops.
    script_total = sum(total[i] for i in range(n) if parent[i] == -1) \
        + sum(known_outside)
    if script_total > WAIT_LIMIT_SECONDS:
        return _verdict(
            "cumulative_sleep",
            f"inline waits add up to {_fmt(script_total)}s (sleeps and/or "
            f"loops), exceeding the {_fmt(WAIT_LIMIT_SECONDS)}s budget",
            total_seconds=script_total,
        )

    return None


# --- session budget ----------------------------------------------------------
#
# The per-script check above is stateless, so a session can chain legal
# single calls (`sleep 9; cat marker.log`, then `cat marker.log`, ...) into a
# polling loop without ever exceeding the 10 s budget. The state below
# remembers poll-mode calls per (agent_id, session_id) and rejects the ones
# that come too fast. A poll-mode call is defined narrowly — the whole script
# only waits and reads — so real work can never be counted against it.

# Commands a poll may consist of. Anything else (git, make, cargo, pytest,
# python, npm, docker, sed -i, ...) makes the script real work, which is never
# classified as polling: a false positive there would block a build.
_POLL_COMMANDS = frozenset({
    "sleep", "cat", "tail", "head", "grep", "egrep", "fgrep", "ls", "wc",
    "stat", "test", "[", "echo", "printf", "true", ":", "date", "pgrep",
    "tmux",
})
_READ_COMMANDS = frozenset({
    "cat", "tail", "head", "grep", "egrep", "fgrep", "ls", "wc", "stat",
})

# Segment separators: what is executed does not change across them.
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||;|\n|\|")
_FIRST_WORD_RE = re.compile(r"^([A-Za-z_\[\]:][\w\[\]-]*)")
# `tmux` is only a read when it inspects the pane/session state; spawning a
# session (`tmux new-session ... make`) is real work.
_TMUX_READ_RE = re.compile(r"\b(?:capture-pane|has-session)\b")
# `2>/dev/null`, `2>&1` and `>&-` are not writes to a file; strip them before
# looking for redirections.
_BENIGN_REDIRECT_RE = re.compile(r"\d?>>?\s*/dev/null|\d?>&\d+|>&-")
# A path that looks like a marker/log/pid file rather than source code.
_MARKER_TARGET_RE = re.compile(
    r"(?:/tmp/|/var/log/|scratchpad)"
    r"|[\w./-]+\.(?:log|out|err|pid|done|marker|status|exit_code)\b"
    r"|[\w./-]*(?:marker|progress)\b",
    re.IGNORECASE,
)


def is_poll_mode(script: str) -> bool:
    """True when `script` only waits for and inspects existing state.

    Conservative by construction: the script must consist solely of an
    allowlisted read/wait vocabulary, with no shell write and no command
    substitution. A bare read counts only for `tmux capture-pane` or a
    marker/log target, so reading source files is not mistaken for polling.
    """
    if not script or not script.strip():
        return False
    text = _BENIGN_REDIRECT_RE.sub(" ", script)
    # Redirections, command substitution and backticks could do anything.
    # Fail open (treat as real work) rather than risk a false positive.
    if ">" in text or "$(" in text or "`" in text:
        return False

    has_sleep = False
    has_read = False
    has_capture = False
    has_marker = False
    for raw in _SEGMENT_SPLIT_RE.split(text):
        segment = raw.strip()
        if not segment:
            continue
        match = _FIRST_WORD_RE.match(segment)
        if not match:
            return False
        command = match.group(1)
        if command not in _POLL_COMMANDS:
            return False
        if command == "tmux":
            if not _TMUX_READ_RE.search(segment):
                return False
            has_read = True
            has_capture = True
            continue
        if command == "sleep":
            has_sleep = True
        elif command in _READ_COMMANDS:
            has_read = True
        if _MARKER_TARGET_RE.search(segment):
            has_marker = True

    if has_sleep:
        # A wait surrounded by nothing but read-only inspection is a poll,
        # even if the read target is not a marker: no work can happen during
        # it, and the per-script guard already allows one such call.
        return True
    return has_read and (has_capture or has_marker)


# In-process budget state. The bash tool runs from worker threads, so every
# access goes through this lock.
_BUDGET_LOCK = threading.RLock()
# (agent_id, session_id) -> deque of poll timestamps, oldest first. Ordered so
# the least recently touched session can be evicted first.
_POLL_HISTORY: "OrderedDict[tuple, deque]" = OrderedDict()


def _default_clock() -> float:
    return time.time()


# Indirection point for tests: monkeypatch to drive the window deterministically
# instead of relying on real time.time().
_clock = _default_clock


def _budget_key(agent_id, session_id) -> tuple:
    return (str(agent_id or ""), str(session_id or "default"))


def _prune_history(history, now: float) -> None:
    """Drop timestamps that fell out of the sliding window."""
    cutoff = now - POLL_BUDGET_WINDOW_SECONDS
    while history and history[0] <= cutoff:
        history.popleft()


def _evict_idle_sessions() -> None:
    """Keep the number of tracked sessions bounded (caller holds the lock)."""
    for key in [k for k, v in _POLL_HISTORY.items() if not v]:
        del _POLL_HISTORY[key]
    while len(_POLL_HISTORY) > POLL_BUDGET_MAX_SESSIONS:
        _POLL_HISTORY.popitem(last=False)


def _budget_verdict(count: int) -> dict:
    return {
        "kind": "poll_budget",
        "reason": (
            f"session polling budget exceeded: {count} poll-type bash calls "
            f"in the last {_fmt(POLL_BUDGET_WINDOW_SECONDS)}s. Repeated "
            f"polling cannot advance the work — the `monitor` tool already "
            f"covers this wait"
        ),
        "score": _SCORES["poll_budget"],
        "total_seconds": None,
        "iterations": None,
        "sleep_seconds": None,
        "poll_calls": count,
        "window_seconds": POLL_BUDGET_WINDOW_SECONDS,
    }


def reset_poll_budget(agent_id=None, session_id=None) -> None:
    """Forget the budget for one session, or for every session when called
    with no arguments (tests, session teardown)."""
    with _BUDGET_LOCK:
        if agent_id is None and session_id is None:
            _POLL_HISTORY.clear()
            return
        _POLL_HISTORY.pop(_budget_key(agent_id, session_id), None)


def check_poll_budget(script: str, agent_id, session_id, now=None):
    """Record a poll-mode call and reject it once the session is over budget.

    Returns a rejection dict (kind "poll_budget") when this call is the
    (POLL_BUDGET_MAX_CALLS + 1)-th poll inside POLL_BUDGET_WINDOW_SECONDS,
    else None. A non-poll script clears the session's history: this module has
    no turn-end hook, so any real bash call is the reset signal (a turn that
    runs no further bash call keeps its history only until the window slides).
    """
    timestamp = _clock() if now is None else float(now)

    if not is_poll_mode(script):
        reset_poll_budget(agent_id, session_id)
        return None

    key = _budget_key(agent_id, session_id)
    with _BUDGET_LOCK:
        history = _POLL_HISTORY.get(key)
        if history is None:
            history = deque(maxlen=_POLL_HISTORY_MAXLEN)
            _POLL_HISTORY[key] = history
        else:
            _POLL_HISTORY.move_to_end(key)
        _prune_history(history, timestamp)
        # Rejected calls are recorded too, so a session that keeps hammering
        # stays blocked (and the count keeps climbing) while it does.
        history.append(timestamp)
        over_budget = len(history) > POLL_BUDGET_MAX_CALLS
        _evict_idle_sessions()
        return _budget_verdict(len(history)) if over_budget else None
