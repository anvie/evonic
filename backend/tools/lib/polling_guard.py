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

Per-target budget (the per-script check above is per script and stateless, which
an agent can loop around with `sleep 9; cat marker.log` forever): a poll-mode
call is counted *per watched target* — the log file, pid, tmux pane or directory
the script inspects. The first POLL_TARGET_MAX_PEEKS (2) polls of a target are
free; the next one in a row is refused, because polling cannot make the work
finish sooner. The count is cleared only when the wait it belonged to resolves:
the watched process is gone, the target changes, a monitor fires or is detached,
or the target has not been polled for POLL_TARGET_BURST_GAP_SECONDS (the agent
went away and came back). Unrelated work — a
`git commit`, a `grep` of the sources, a `python3` edit — neither counts nor
clears it: interleaving real work with polling is the normal shape of agent
behaviour, not a reset. A session-wide ceiling (POLL_BUDGET_MAX_CALLS inside
POLL_BUDGET_WINDOW_SECONDS) stops target rotation from making the per-target cap
toothless. State is in-process, keyed by `(agent_id, session_id)`, guarded by a
lock, and bounded by the burst gap plus POLL_BUDGET_MAX_SESSIONS.

A call is poll-mode only when the whole script merely waits and reads state —
`sleep` plus `tmux capture-pane`, `cat`/`tail`/`head`/`grep`/`cut`/`wc` of a
marker/log file, a bare `capture-pane`, a process probe (`ps`/`pgrep`/`pstree`/
`du`), or a read of a marker/log file. Every command in the script must be on a
small read-only allowlist, and shell writes plus backticks disqualify it
outright, so real work (build, test, git, package manager, file edits) is never
classified as polling, even with a `sleep`. Quoted separators do not split a
command (`grep -n "A|B" f.log` is one command) and `$( ... )` is classified
recursively, so `tail -2 dir/$(ls -t dir | head -1)` is a read of two files.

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

import os
import re
import threading
import time
from collections import OrderedDict, deque

# Total inline wait budget per script, in seconds. `sleep 10` exactly is
# allowed; anything whose worst-case blocking wait exceeds this is rejected.
WAIT_LIMIT_SECONDS = 10.0

# Per-target budget: how many consecutive polls of the *same* watched target
# are free before the next one is refused. Two peeks are legitimate (did it
# start? is it still going?); the third is a loop.
POLL_TARGET_MAX_PEEKS = 2
# A target that has not been polled for this long is treated as a new wait:
# the burst is over, so a fresh count starts. 120 s comfortably covers the
# incident's 28 polls (largest gap between two of them: 49 s) while a poll
# that comes back after a few minutes of other work is not penalised for it.
# This is the only time-based reset; unrelated work never resets the counter.
POLL_TARGET_BURST_GAP_SECONDS = 120.0
# Session-wide ceiling inside the sliding window. It exists only so that
# rotating between targets cannot make the per-target cap toothless; polling
# two or three different things stays comfortably below it.
POLL_BUDGET_MAX_CALLS = 10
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

# --- poll-mode classification ------------------------------------------------
#
# `is_poll_mode()` answers one question: does this script only wait for, and
# inspect, state that already exists? The incident that motivated this rewrite
# (`pbnu_sen-c572451f`: 28 build-status reads, 0 detected) showed that a
# classifier can be conservative in the wrong dimension — it rejected the
# *shape* of the real polls (a quoted `\|` inside a grep pattern, a
# `$(ls -t ...)` inside a path, `cut`/`ps` in the pipeline) while accepting
# anything that looked tidy.
#
# The rules are therefore:
#
#   * splitting is quote- and escape-aware: a `|` inside '...' / "..." or
#     behind a backslash is data, not a pipe;
#   * `$( ... )` is classified recursively — the inner command must itself be a
#     read, and the outer script keeps its own verdict;
#   * the vocabulary covers the verbs agents really use on a running process
#     (`ps`, `pgrep`, `pstree`, `jobs`, `du`, `df`) and on its output
#     (`tail`, `head`, `grep`, `cut`, `wc`, `jq`, `sed -n`, ...);
#   * anything that can change state (redirection, `sed -i`, `sort -o`,
#     `find -delete`, git/build/test/package managers, python) is real work.

# Verbs that make a segment *wait*.
_WAIT_COMMANDS = frozenset({"sleep"})
# Verbs that only touch shell state or produce a string.
_NOOP_COMMANDS = frozenset({
    "true", "false", ":", "echo", "printf", "date", "test", "[",
    "basename", "dirname",
})
# Verbs that read existing state. None of them can start a build, edit a file
# on its own, or reach the network; the few that *can* write (`sed -i`,
# `sort -o`, `find -delete`) are filtered per command below.
_READ_COMMANDS = frozenset({
    "cat", "tac", "tail", "head", "grep", "egrep", "fgrep", "ls", "wc",
    "stat", "cut", "sort", "uniq", "tr", "jq", "nl", "sed", "find",
    "readlink", "realpath",
})
# Verbs that inspect a process / filesystem instead of a file. Asking "is this
# pid still alive / how big has the tree grown" is a poll even when no log path
# is named.
_PROBE_COMMANDS = frozenset({"ps", "pgrep", "pstree", "jobs", "pidof", "du", "df"})

# Write flags hidden inside otherwise read-only verbs.
_SED_INPLACE_RE = re.compile(r"(?:^|\s)(?:-i\b|-i\S+|--in-place\b)")
_SED_READ_RE = re.compile(r"(?:^|\s)(?:-[A-Za-z]*n[A-Za-z]*\b|--quiet\b|--silent\b)")
_SORT_WRITE_RE = re.compile(r"(?:^|\s)(?:-o\b|-o\S+|--output\b)")
_FIND_WRITE_RE = re.compile(
    r"(?:^|\s)(?:-exec\b|-execdir\b|-ok\b|-okdir\b|-delete\b"
    r"|-fprint0?\b|-fprintf\b|-fls\b)"
)

# `tmux` is only a read when it inspects the pane/session state; spawning a
# session (`tmux new-session ... make`) is real work.
_TMUX_READ_RE = re.compile(r"\b(?:capture-pane|has-session)\b")
# `2>/dev/null`, `2>&1` and `>&-` are not writes to a file; strip them before
# looking for redirections.
_BENIGN_REDIRECT_RE = re.compile(r"\d?>>?\s*/dev/null|\d?>&\d+|>&-")
# A path that looks like a marker/log/pid file rather than source code. The
# last alternative covers the "newest file in a log directory" idiom
# (`$(ls -t dir | head -1)`), which is a read of a changing output stream.
_MARKER_TARGET_RE = re.compile(
    r"(?:/tmp/|/var/log/|scratchpad)"
    r"|[\w./-]+\.(?:log|out|err|pid|done|marker|status|exit_code)\b"
    r"|[\w./-]*(?:marker|progress)\b"
    r"|\$\(\s*(?:ls|find)\b",
    re.IGNORECASE,
)

_FIRST_WORD_RE = re.compile(r"^([A-Za-z_\[\]:][\w\[\]-]*)")
_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.+)$", re.DOTALL)
_SEPARATORS = ";\n|&"


def _split_segments(text: str) -> list:
    """Split a shell one-liner on unquoted, unescaped `;` `|` `||` `&&` `&`/NL.

    Quote- and escape-aware: `grep -n "A|B" x.log` stays one segment, and so
    does `grep -n A\\|B x.log`. A `$( ... )` block is kept intact as well, so
    the pipes of a command substitution can never masquerade as top-level
    separators (the inner script is classified on its own later).
    """
    segments = []
    buf = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            buf.append(text[i:i + 2])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\" and quote == '"' and j + 1 < n:
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            depth = 0
            j = i + 1
            while j < n:
                c = text[j]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            buf.append(text[i:j])
            i = j
            continue
        if ch in _SEPARATORS:
            if ch == "|" and i + 1 < n and text[i + 1] == "|":
                i += 1
            elif ch == "&" and i + 1 < n and text[i + 1] == "&":
                i += 1
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s for s in (seg.strip() for seg in segments) if s]


def _mask_quotes(text: str) -> str:
    """Blank out quoted content, keeping offsets and length unchanged.

    Used for verb detection and redirection detection: a `>` or a `$` inside
    quotes is data, and a quoted word must not be mistaken for a command.
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            out.append("  ")
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\" and quote == '"' and j + 1 < n:
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                j += 1
            out.append(" " * (j - i))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _iter_inner(text: str):
    """Yield the text inside each outermost `$( ... )` of `text`."""
    i, n = 0, len(text)
    while i < n:
        if text.startswith("$(", i):
            depth = 0
            j = i + 1
            end = -1
            while j < n:
                ch = text[j]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = j
                        break
                j += 1
            if end < 0:
                return  # unbalanced substitution: nothing more to inspect
            yield text[i + 2:end]
            i = end + 1
            continue
        i += 1


def _strip_substitutions(text: str) -> str:
    """Blank out every `$( ... )` span, keeping the text around it intact."""
    out = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("$(", i):
            depth = 0
            j = i + 1
            end = -1
            while j < n:
                ch = text[j]
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = j
                        break
                j += 1
            if end < 0:
                break
            out.append(" " * (end + 1 - i))
            i = end + 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _read_verb_allowed(command: str, masked: str) -> bool:
    """False when an otherwise read-only verb is used in its writing form."""
    if command == "sed":
        return bool(_SED_READ_RE.search(masked)) and not _SED_INPLACE_RE.search(masked)
    if command == "sort":
        return not _SORT_WRITE_RE.search(masked)
    if command == "find":
        return not _FIND_WRITE_RE.search(masked)
    return True


def _empty_flags() -> dict:
    return {"sleep": False, "read": False, "probe": False,
            "capture": False, "marker": False}


def _scan_segment(segment: str, depth: int):
    """Flags for one command segment, or None when it is not read-only."""
    if depth > 8:
        return None
    masked = _mask_quotes(segment)
    if ">" in masked:
        return None

    flags = _empty_flags()
    # A path that looks like build output (or a `$(ls -t dir)` that picks the
    # newest file) is what separates "reading a log" from "reading a source
    # file". Computed once for the segment so the assignment and command paths
    # both see it.
    flags["marker"] = bool(_MARKER_TARGET_RE.search(segment))
    # A command substitution can hide anything; accept it only when the inner
    # script is itself read-only. Its reads count, its marker evidence does not
    # (the outer segment has to point at a watched target on its own).
    for inner in _iter_inner(segment):
        inner_flags = _scan(inner, depth + 1)
        if inner_flags is None:
            return None
        for key in ("sleep", "read", "probe", "capture"):
            flags[key] = flags[key] or inner_flags[key]

    # `L=/path/$(ls -t ...)` — a variable assignment is not a command. When the
    # assignment is the whole segment it is neutral; when a command follows it
    # (`X=1 git status`) that command decides.
    assign = _ASSIGNMENT_RE.match(masked)
    if assign:
        rest = segment[assign.end(1) + 1:].strip()
        bare = _strip_substitutions(_mask_quotes(rest)).strip()
        if not bare:
            return flags           # pure assignment, e.g. `L=/path/$(...)`
        if " " not in bare:
            return flags           # value is one word (possibly a substitution)
        # `X=1 git status`: the command after the assignment decides.
        value_len = len(bare.split(None, 1)[0])
        rest_flags = _scan_segment(rest[value_len:].lstrip(), depth + 1)
        if rest_flags is None:
            return None
        for key in flags:
            flags[key] = flags[key] or rest_flags[key]
        return flags

    match = _FIRST_WORD_RE.match(masked)
    if not match:
        return None
    command = match.group(1)

    if command in _WAIT_COMMANDS:
        flags["sleep"] = True
    elif command in _PROBE_COMMANDS:
        flags["probe"] = True
    elif command in _READ_COMMANDS:
        if not _read_verb_allowed(command, masked):
            return None
        flags["read"] = True
    elif command in _NOOP_COMMANDS:
        pass
    elif command == "tmux":
        if not _TMUX_READ_RE.search(masked):
            return None
        flags["read"] = True
        flags["capture"] = True
    else:
        return None

    return flags


def _scan(script: str, depth: int = 0):
    """Poll flags for a whole script, or None when any part is real work."""
    flags = _empty_flags()
    segments = _split_segments(script)
    if not segments:
        return None
    for segment in segments:
        segment_flags = _scan_segment(segment, depth)
        if segment_flags is None:
            return None
        for key in flags:
            flags[key] = flags[key] or segment_flags[key]
    return flags


def is_poll_mode(script: str) -> bool:
    """True when `script` only waits for and inspects existing state.

    A wait (`sleep`) or a process probe (`ps -p`, `pstree`, `du -sh`) is a poll
    on its own — no work can happen during the wait, and the per-script guard
    already allows one such call. A plain read counts only for a captured pane
    or a marker/log target, so reading source files is not mistaken for
    polling. Anything that can write, build, or execute arbitrary code makes
    the whole script real work.
    """
    if not script or not script.strip():
        return False
    if "`" in script:
        # Backticks are the same story as `$()` but rarer in real polls;
        # refusing them costs nothing and keeps the scanner simple.
        return False
    flags = _scan(_BENIGN_REDIRECT_RE.sub(" ", script))
    if flags is None:
        return False
    if flags["sleep"] or flags["probe"]:
        return True
    return flags["read"] and (flags["capture"] or flags["marker"])


# --- watched target ----------------------------------------------------------
#
# The budget is keyed by *what the poll watches*, not by the session: an agent
# that interleaves real work with polls keeps hammering the same log, and that
# must not look like a fresh start. The identity is deliberately coarse (one
# key per script) so near-identical polls of the same build collapse onto it.

_TARGET_TOKEN_RE = re.compile(r"[^\s'\"`;|&()<>]+")
_LOGISH_RE = re.compile(r"\.(?:log|out|err|pid|done|marker|status|exit_code)$")
_PATHISH_RE = re.compile(r"^(?:~|\.{0,2}/)")
_TMUX_TARGET_RE = re.compile(r"-t\s+([^\s;|&'\"]+)")
_PID_TARGET_RE = re.compile(r"(?:^|\s)(?:-p\s+|--pid[=\s])(\d+)\b")
_DIR_VERBS = frozenset({"ls", "du", "df", "find"})


def poll_target(script: str) -> str:
    """Best-effort identity of the thing a poll inspects.

    Returns `file:<path>` for a log/marker/pid file, `tmux:<name>` for a pane
    capture, `pid:<n>` for a process probe and `dir:<path>` for a directory
    listing/growth check. Falls back to `session` when nothing identifiable is
    in the script, so unknown polls still share one bucket.
    """
    if not script:
        return "session"
    tokens = _TARGET_TOKEN_RE.findall(script)

    # 1. The watched output file is the canonical poll target; prefer it even
    #    when the same script also inspects a pid, so a session that alternates
    #    between "tail the log" and "ps the pid" still counts as one target.
    for token in tokens:
        if _LOGISH_RE.search(token):
            return "file:" + token.rstrip("/.")

    # 2. A captured pane.
    pane = _TMUX_TARGET_RE.search(script)
    if pane and _TMUX_READ_RE.search(script):
        return "tmux:" + pane.group(1)

    # 3. A process.
    pid = _PID_TARGET_RE.search(script)
    if pid:
        return "pid:" + pid.group(1)

    # 4. A directory that is listed or measured ("is it still growing?").
    for index, token in enumerate(tokens):
        if token in _DIR_VERBS:
            for follower in tokens[index + 1:]:
                if _PATHISH_RE.match(follower):
                    return "dir:" + follower.rstrip("/$")
    return "session"


def _pid_alive(pid: int) -> bool:
    """True when the process exists (indirection point for tests)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _target_resolved(target: str) -> bool:
    """True when the wait this target belongs to is provably over."""
    if target.startswith("pid:"):
        try:
            return not _pid_alive(int(target[4:]))
        except ValueError:
            return False
    return False


# In-process budget state. The bash tool runs from worker threads, so every
# access goes through this lock.
_BUDGET_LOCK = threading.RLock()
# (agent_id, session_id) -> OrderedDict{target: {count, first_ts, last_ts}}.
# Ordered so the least recently polled target/session is evicted first.
_POLL_TARGETS: "OrderedDict[tuple, OrderedDict]" = OrderedDict()
# (agent_id, session_id) -> deque of poll timestamps, oldest first. Only used
# for the session-wide ceiling that stops target rotation from making the
# per-target cap toothless.
_POLL_CALLS: "OrderedDict[tuple, deque]" = OrderedDict()
_MAX_TARGETS_PER_SESSION = 32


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
    for mapping in (_POLL_TARGETS, _POLL_CALLS):
        for key in [k for k, v in mapping.items() if not v]:
            del mapping[key]
        while len(mapping) > POLL_BUDGET_MAX_SESSIONS:
            mapping.popitem(last=False)


def _budget_verdict(target: str, count: int, reason: str = None) -> dict:
    if reason is None:
        reason = (
            f"you have already polled `{target}` {count} times in a row "
            f"(every target gets {POLL_TARGET_MAX_PEEKS} free peeks). "
            f"Polling cannot make the work finish sooner — a `monitor` "
            f"attached to that target resumes this session exactly once "
            f"when it is done"
        )
    return {
        "kind": "poll_budget",
        "reason": reason,
        "score": _SCORES["poll_budget"],
        "total_seconds": None,
        "iterations": None,
        "sleep_seconds": None,
        "poll_calls": count,
        "target": target,
        "window_seconds": int(POLL_TARGET_BURST_GAP_SECONDS),
    }


def mark_wait_resolved(agent_id=None, session_id=None, target=None) -> None:
    """Forget poll counts because the wait they belonged to is over.

    Called when a monitor fires or is detached, and available to any caller
    that knows the watched process exited. With no arguments it clears every
    session (tests, shutdown); `target` clears a single target.
    """
    with _BUDGET_LOCK:
        if agent_id is None and session_id is None and target is None:
            _POLL_TARGETS.clear()
            _POLL_CALLS.clear()
            return
        key = _budget_key(agent_id, session_id)
        if target is None:
            _POLL_TARGETS.pop(key, None)
            _POLL_CALLS.pop(key, None)
        else:
            targets = _POLL_TARGETS.get(key)
            if targets is not None:
                targets.pop(target, None)


def reset_poll_budget(agent_id=None, session_id=None) -> None:
    """Backwards-compatible alias for :func:`mark_wait_resolved`."""
    mark_wait_resolved(agent_id, session_id)


def check_poll_budget(script: str, agent_id, session_id, now=None):
    """Record a poll-mode call against its watched target and refuse repeats.

    Returns a rejection dict (kind ``poll_budget``) when this call is the
    (``POLL_TARGET_MAX_PEEKS`` + 1)-th consecutive poll of the same target, or
    when the session-wide ceiling is exceeded. Returns None otherwise — and
    always None for a non-poll script: unrelated work (a `git commit`, a `grep`
    of the sources, a `python3` edit) is not evidence about the wait, so it
    neither counts nor clears the counter. That reset rule was the loophole in
    the incident: real work interleaved with polls made 24 of 28 polls look
    like a fresh start.
    """
    timestamp = _clock() if now is None else float(now)

    if not is_poll_mode(script):
        return None

    target = poll_target(script)
    key = _budget_key(agent_id, session_id)

    with _BUDGET_LOCK:
        targets = _POLL_TARGETS.get(key)
        if targets is None:
            targets = OrderedDict()
            _POLL_TARGETS[key] = targets
        else:
            _POLL_TARGETS.move_to_end(key)

        state = targets.get(target)
        if state is not None and (
            timestamp - state["last_ts"] > POLL_TARGET_BURST_GAP_SECONDS
            or _target_resolved(target)
        ):
            # Quiet for longer than the burst gap, or the watched process is
            # gone: this counter belonged to a wait that is over, so start a
            # fresh count.
            del targets[target]
            state = None

        count = (state["count"] + 1) if state else 1
        first_ts = state["first_ts"] if state else timestamp
        targets[target] = {
            "count": count, "first_ts": first_ts, "last_ts": timestamp,
        }
        targets.move_to_end(target)
        while len(targets) > _MAX_TARGETS_PER_SESSION:
            targets.popitem(last=False)

        calls = _POLL_CALLS.get(key)
        if calls is None:
            calls = deque(maxlen=_POLL_HISTORY_MAXLEN)
            _POLL_CALLS[key] = calls
        _prune_history(calls, timestamp)
        # Rejected calls are recorded too, so a session that keeps hammering
        # stays blocked (and the count keeps climbing) while it does.
        calls.append(timestamp)

        _evict_idle_sessions()

        if len(calls) > POLL_BUDGET_MAX_CALLS:
            return _budget_verdict(
                target, count,
                reason=(
                    f"session polling ceiling reached: {len(calls)} poll-type "
                    f"bash calls in the last "
                    f"{_fmt(POLL_BUDGET_WINDOW_SECONDS)}s, cycling through "
                    f"targets. Repeated polling cannot advance the work — "
                    f"attach a `monitor` and end the turn"
                ),
            )
        if count > POLL_TARGET_MAX_PEEKS:
            return _budget_verdict(target, count)
        return None
