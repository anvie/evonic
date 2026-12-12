"""
monitor_read_guard — refuse bash reads of a target an active monitor covers.

Every other polling guard has to *infer* "is this a poll?" from the script text,
and every inference is escapable: ``grep -n "A\\|B" log`` split on a quoted pipe,
``tail -1 dir/$(ls -t dir | head -1)`` was disqualified by its command
substitution, and ``ps -o etime -p <pid>`` was outside the read vocabulary. In
the incident that motivated this module (session ``pbnu_sen-c572451f``) 0 of 28
build-status reads were classified as polls while a monitor was already watching
the build log.

A monitor does not have to infer anything: it already knows its target (a log
file or a background job) and its deadline. So this guard is deterministic —
parse the script, keep it only when it does nothing but inspect state, then ask
the monitor registry (:func:`backend.agent_runtime.monitors.monitored_targets`)
whether a target the script reads is already watched. When it is, the call is
refused with a nudge that says so: the monitor resumes the session exactly once
with the result, so ending the turn is the correct next step.

Conservative by construction — anything this module does not understand makes the
script "real work" and it is allowed through:

* an unknown command, a sub-shell/grouping, a here-document, a background ``&``,
  or a redirection that is not ``>/dev/null`` / ``2>&1``;
* a command substitution whose inner script is not itself a pure read;
* a write-ish flag (``sed -i``, ``find -delete``/``-exec``, ``awk system(``).

Only a script whose entire content is read-only inspection is ever matched, and
only against monitors of the calling agent + session. Real work is never
blocked; an unrelated read is never reported.

Usage:
    from backend.tools.lib.monitor_read_guard import check_monitored_read

    rejection = check_monitored_read(script, agent, session_id)
    if rejection:
        return rejection          # already shaped like the other guard results
"""

from __future__ import annotations

import os
import re
import shlex
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Commands that only inspect existing state. Anything not listed here makes the
# script real work (fail open).
_FILE_READ_COMMANDS = frozenset({
    "cat", "tac", "head", "tail", "grep", "egrep", "fgrep", "rg",
    "less", "more", "nl", "sed", "awk", "wc", "cut", "sort", "uniq", "tr",
    "column", "jq", "ls", "stat", "du", "df", "find", "file", "xxd", "od",
    "md5sum", "sha1sum", "sha256sum", "basename", "dirname", "realpath",
    "readlink", "test", "[", "strings", "diff", "comm", "uniq", "rev",
})
# Process-liveness probes: "is it still running / how long has it run".
_LIVENESS_COMMANDS = frozenset({"ps", "pgrep", "pstree", "jobs", "wait"})
# Harmless plumbing: neither reads a target nor changes state.
_NEUTRAL_COMMANDS = frozenset({
    "echo", "printf", "true", "false", ":", "date", "sleep", "cd", "pwd",
    "export", "unset", "set", "shift", "return", "break", "continue", "which",
    "command", "type",
})
_POLL_COMMANDS = (_FILE_READ_COMMANDS | _LIVENESS_COMMANDS
                  | _NEUTRAL_COMMANDS | {"tmux", "screen"})

# `tmux` / `screen` are only reads when they inspect a pane or a session list.
_TMUX_READ_SUBCOMMANDS = frozenset({
    "capture-pane", "has-session", "list-sessions", "list-panes", "display-message",
})
_SCREEN_READ_FLAGS = frozenset({"-ls", "--list", "-list"})

# Flags that turn a read command into a writer.
_FIND_WRITE_FLAGS = frozenset({
    "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0",
    "-fprintf", "-fls",
})
# `sed -i`, `-ni`, `-Ei`, ... but not `-n`.
_SED_INPLACE_RE = re.compile(r"^-[A-Za-z]*i")
# `2>/dev/null`, `2>&1`, `>&-` are not writes; strip them before the `>` check.
_BENIGN_REDIRECT_RE = re.compile(r"\d?>>?\s*/dev/null|\d?>&\d+|>&-")

# A command substitution after masking: replaced by a tag the parser resolves.
_SUBST_TAG = "__EVSUBST_{}__"
_SUBST_TAG_RE = re.compile(r"__EVSUBST_(\d+)__")
# Virtual path for `$(ls -t DIR | head -1)`: the newest entry of DIR.
_NEWEST = "<newest>"

# Tokens that cannot be a file path we could match: regex metacharacters, shell
# expansion left unexpanded, or quoted phrases with whitespace.
_NOT_A_PATH_CHARS = set("*?[](){}^$!\\<>\"'`|&;")

_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
_LS_LONG_FLAG_RE = re.compile(r"^-[A-Za-z]*t[A-Za-z]*$")


# ---------------------------------------------------------------------------
# Script analysis
# ---------------------------------------------------------------------------

@dataclass
class ReadProbe:
    """What a script reads, when it does nothing but read."""

    pure_read: bool = False
    paths: list = field(default_factory=list)          # file paths read
    newest_dirs: list = field(default_factory=list)    # `ls -t DIR | head -1`
    liveness_words: set = field(default_factory=set)   # ps/pgrep/tmux arguments
    pids: set = field(default_factory=set)             # `ps -p <pid>` targets
    cwd_dirs: set = field(default_factory=set)         # directories `cd`-ed into
    reason: str = ""                                   # why it is not a read


def _grab_substitution(script: str, start: int):
    """Return (inner, next_index) for a ``$( … )`` or backtick at ``start``.

    Handles nesting and skips quoted regions so ``"$( … )"`` is still seen as a
    substitution (bash runs it) while ``'$( … )'`` is literal and is left alone.
    """
    n = len(script)
    if script.startswith("$(", start):
        i = start + 2
        depth = 1
        quote = ""
        while i < n:
            ch = script[i]
            if quote:
                if ch == "\\" and quote == '"':
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                i += 1
                continue
            if ch == "\\":
                i += 2
                continue
            if ch in ("'", '"'):
                quote = ch
                i += 1
                continue
            if script.startswith("$(", i):
                depth += 1
                i += 2
                continue
            if ch == ")":
                depth -= 1
                if depth == 0:
                    return script[start + 2:i], i + 1
            i += 1
        return script[start + 2:], n

    # backtick
    i = start + 1
    while i < n:
        if script[i] == "\\":
            i += 2
            continue
        if script[i] == "`":
            return script[start + 1:i], i + 1
        i += 1
    return script[start + 1:], n


def _mask_substitutions(script: str):
    """Replace command substitutions with tags; return (masked, inner scripts)."""
    out = []
    inners = []
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if ch == "\\":
            out.append(script[i:i + 2])
            i += 2
            continue
        if ch == "'":
            j = script.find("'", i + 1)
            j = n - 1 if j < 0 else j
            out.append(script[i:j + 1])
            i = j + 1
            continue
        if ch == '"':
            j = i + 1
            buf = ['"']
            while j < n and script[j] != '"':
                if script[j] == "\\":
                    buf.append(script[j:j + 2])
                    j += 2
                    continue
                if script.startswith("$(", j) or script[j] == "`":
                    inner, j = _grab_substitution(script, j)
                    buf.append(_SUBST_TAG.format(len(inners)))
                    inners.append(inner)
                    continue
                buf.append(script[j])
                j += 1
            buf.append('"')
            out.append("".join(buf))
            i = j + 1
            continue
        if script.startswith("$(", i) or ch == "`":
            inner, i = _grab_substitution(script, i)
            out.append(_SUBST_TAG.format(len(inners)))
            inners.append(inner)
            continue
        out.append(ch)
        i += 1
    return "".join(out), inners


def _split_segments(text: str):
    """Split on unquoted ``;`` ``|`` ``&&`` ``||`` newlines.

    Returns ``(segments, ok)``; ``ok`` is False for constructs that hide
    arbitrary code (background ``&``, sub-shells, grouping), which the caller
    treats as real work.
    """
    segments = []
    buf = []
    ok = True
    i = 0
    n = len(text)
    quote = ""
    while i < n:
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\":
            buf.append(ch)
            if i + 1 < n:
                buf.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if ch in ";\n":
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        if ch == "|":
            i += 2 if text.startswith("||", i) else 1
            segments.append("".join(buf))
            buf = []
            continue
        if ch == "&":
            if text.startswith("&&", i):
                i += 2                         # `&&` is just another separator
            else:
                i += 1
                ok = False                     # bare `&` backgrounds a job
            segments.append("".join(buf))
            buf = []
            continue
        if ch in "()":
            ok = False                         # sub-shell / grouping
            buf.append(ch)
            i += 1
            continue
        if ch in "{}":
            ok = False                         # brace grouping / expansion
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [seg.strip() for seg in segments if seg.strip()], ok


def _split_words(segment: str) -> Optional[list]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return None


def _looks_like_path(token: str) -> bool:
    """True when ``token`` can plausibly be a file path we could match."""
    if not token or token.startswith("-"):
        return False
    if any(ch in _NOT_A_PATH_CHARS for ch in token):
        return False
    return "/" in token or "." in token


def _newest_dir_of(inner: ReadProbe) -> Optional[str]:
    """Directory for an ``ls -t DIR | head -1`` style substitution.

    Only an unambiguous single-directory listing qualifies: with two candidate
    directories the newest file could be in either one, so the tag stays
    unresolved and nothing is matched (fail open).
    """
    if len(inner.newest_dirs) == 1:
        return _norm(inner.newest_dirs[0])
    return None


def _resolve_tags(token: str, inners: list) -> str:
    """Replace substitution tags in ``token`` with what they resolve to.

    A ``$(ls -t DIR | head -1)`` tag becomes the basename marker ``<newest>``
    so a surrounding ``DIR/`` prefix is kept intact; when the tag is the whole
    token (``tail -1 $(ls -t DIR | head -1)``, ``L=$(ls -t DIR | head -1)``)
    it becomes the full ``DIR/<newest>`` path instead.
    """
    def _sub(match):
        index = int(match.group(1))
        if index >= len(inners):
            return match.group(0)
        newest_dir = _newest_dir_of(inners[index])
        if newest_dir:
            if match.group(0) == token.strip():
                return f"{newest_dir.rstrip('/')}/{_NEWEST}"
            return _NEWEST
        if len(inners[index].paths) == 1:
            return inners[index].paths[0]
        return match.group(0)

    return _SUBST_TAG_RE.sub(_sub, token)


def _expand_vars(token: str, variables: dict) -> str:
    def _sub(match):
        return variables.get(match.group(1), match.group(0))
    return _VAR_RE.sub(_sub, token)


def _option_values(args: list, flag: str) -> list:
    """Values given to ``flag`` either as ``-p 123`` or ``-p123``."""
    values = []
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            values.append(args[index + 1])
        elif arg.startswith(flag) and len(arg) > len(flag):
            values.append(arg[len(flag):])
    return values


def analyze(script: str, _depth: int = 0) -> ReadProbe:
    """Describe what ``script`` reads, or why it is not a pure read."""
    probe = ReadProbe()
    if not script or not script.strip():
        return probe
    if _depth > 3:
        probe.reason = "command substitutions nest too deeply to trust"
        return probe

    masked, inners = _mask_substitutions(script)

    # Every substitution must itself be a pure read. Its output is an unknown
    # path, so it can only contribute a "newest entry of DIR" target.
    resolved = []
    for inner in inners:
        sub = analyze(inner, _depth + 1)
        if not sub.pure_read:
            probe.reason = (f"command substitution is not a read: "
                            f"{inner.strip()[:60]!r}")
            return probe
        resolved.append(sub)

    masked = _BENIGN_REDIRECT_RE.sub(" ", masked)
    if ">" in masked or "<" in masked:
        probe.reason = "script writes to a file or redirects input"
        return probe

    segments, ok = _split_segments(masked)
    if not ok:
        probe.reason = "script uses backgrounding, grouping or a sub-shell"
        return probe

    variables = {}
    for segment in segments:
        words = _split_words(segment)
        if words is None:
            probe.reason = "script does not parse as simple shell words"
            return probe
        if not words:
            continue

        words = [_expand_vars(word, variables) for word in words]

        # Leading `VAR=value` assignments are pure plumbing; remember them so a
        # later `tail -1 $L` resolves to the same path.
        while words and _ASSIGNMENT_RE.match(words[0]) and not words[0].startswith("-"):
            name, _, value = words[0].partition("=")
            variables[name] = _resolve_tags(value, resolved) if value else ""
            words = words[1:]
        if not words:
            continue

        words = [_resolve_tags(word, resolved) for word in words]
        command = words[0]
        args = words[1:]

        if command not in _POLL_COMMANDS:
            probe.reason = f"`{command}` is not a read-only command"
            return probe

        if command == "sed" and any(_SED_INPLACE_RE.match(a) for a in args):
            probe.reason = "`sed -i` writes to the file"
            return probe
        if command == "find" and any(a in _FIND_WRITE_FLAGS for a in args):
            probe.reason = "`find` with a write/exec flag"
            return probe
        if command == "awk" and any("system(" in a or "|" in a for a in args):
            probe.reason = "`awk` can run commands"
            return probe
        if command == "tmux":
            if not any(a in _TMUX_READ_SUBCOMMANDS for a in args):
                probe.reason = "`tmux` is spawning or changing something"
                return probe
        if command == "screen":
            if not any(a in _SCREEN_READ_FLAGS for a in args):
                probe.reason = "`screen` is spawning or changing something"
                return probe

        if command == "cd":
            for arg in args:
                if not arg.startswith("-"):
                    probe.cwd_dirs.add(_norm(arg))
                    break

        if command in _LIVENESS_COMMANDS or command in ("tmux", "screen"):
            for arg in args:
                if not arg.startswith("-") and arg:
                    probe.liveness_words.add(arg)
            if command == "ps":
                for value in _option_values(args, "-p"):
                    if value.isdigit():
                        probe.pids.add(value)

        # `ls -t DIR` + `head -1` is the "newest file in DIR" idiom: the path is
        # unknown at parse time, so record the directory instead. The directory
        # is a container, not a file read, so it is not added to `paths`.
        newest_args = set()
        if command == "ls" and any(_LS_LONG_FLAG_RE.match(a) for a in args):
            for arg in args:
                if arg.startswith("-"):
                    continue
                newest_args.add(arg)
                directory = _norm(arg.rstrip("/") or "/")
                if directory not in probe.newest_dirs:
                    probe.newest_dirs.append(directory)

        for arg in args:
            if arg.startswith("-") or not arg or arg in newest_args:
                continue
            if arg.endswith("/" + _NEWEST) or arg == _NEWEST:
                directory = arg[:-len(_NEWEST)].rstrip("/") or "/"
                directory = _norm(directory)
                if directory not in probe.newest_dirs:
                    probe.newest_dirs.append(directory)
                continue
            if _looks_like_path(arg):
                probe.paths.append(arg)

    probe.pure_read = True
    return probe


def _norm(path: str) -> str:
    """Normalise a path for comparison (no quoting, no duplicate separators)."""
    cleaned = (path or "").strip().strip("'\"")
    if not cleaned:
        return ""
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    if cleaned.startswith("/"):
        cleaned = os.path.normpath(cleaned)
    elif cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _same_path(read_path: str, monitored_path: str, cwd_dirs=()) -> bool:
    """True when a read path can only be the monitored file.

    An absolute path must match the monitored path exactly. A relative path with
    a directory part (``./logs/x.log``, ``../out/x.log``) matches a monitored
    path that ends with it. A bare filename (``fe-build.log``) is ambiguous —
    the same name can exist anywhere — so it only matches when the script
    ``cd``-ed into the monitored file's directory first. Anything else is left
    alone: a false refusal here would block an unrelated read.
    """
    read = _norm(read_path)
    monitored = _norm(monitored_path)
    if not read or not monitored:
        return False
    if read == monitored:
        return True
    if read.startswith("/"):
        return False                    # two different absolute paths
    if "/" in read:
        return monitored.endswith("/" + read)     # relative path with dirs
    if read != os.path.basename(monitored):
        return False
    # Bare filename: only trusted from inside the monitored directory.
    return any(_norm(d) == os.path.dirname(monitored) for d in cwd_dirs if d)


# ---------------------------------------------------------------------------
# Read-attempt counter
# ---------------------------------------------------------------------------
#
# The nudge tells the agent how many times it has already tried to read the same
# target since the monitor was attached. Only refused attempts are counted: a
# refusal never executes, so this is exactly "reads of that target that the
# platform had to stop". State is per-process, keyed by
# (agent, session, monitor, target) and resets when the monitor goes away.

_ATTEMPT_LOCK = threading.RLock()
_ATTEMPTS: "OrderedDict[tuple, list]" = OrderedDict()
_ATTEMPTS_MAX_KEYS = 512


def reset_read_counts() -> None:
    """Forget every read counter (tests, session teardown)."""
    with _ATTEMPT_LOCK:
        _ATTEMPTS.clear()


def _note_attempt(key: tuple) -> int:
    with _ATTEMPT_LOCK:
        seen = _ATTEMPTS.get(key)
        if seen is None:
            seen = []
            _ATTEMPTS[key] = seen
            while len(_ATTEMPTS) > _ATTEMPTS_MAX_KEYS:
                _ATTEMPTS.popitem(last=False)
        else:
            _ATTEMPTS.move_to_end(key)
        seen.append(time.time())
        return len(seen)


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------

def _match_target(target: dict, probe: ReadProbe, sole_job_monitor: bool) -> Optional[str]:
    """Return the target label this probe reads, or None.

    ``sole_job_monitor`` is True when this is the only job monitor of the
    session, which lets a bare ``ps -p <pid>`` liveness probe be attributed to
    it — there is no other job it could be about.
    """
    log_file = target.get("log_file") or ""
    if log_file:
        for path in probe.paths:
            if _same_path(path, log_file, probe.cwd_dirs):
                return log_file
        log_dir = os.path.dirname(_norm(log_file))
        for directory in probe.newest_dirs:
            if log_dir and _norm(directory) == log_dir:
                return f"the newest file in {directory} (where {log_file} lives)"

    job = target.get("job") or {}
    pid_file = job.get("pid_file") or ""
    if pid_file:
        for path in probe.paths:
            if _same_path(path, pid_file, probe.cwd_dirs):
                return pid_file

    job_id = target.get("job_id") or ""
    if job_id:
        names = {name for name in (job.get("session_name"),
                                   job.get("pgrep_pattern")) if name}
        mentioned = names & probe.liveness_words
        if mentioned:
            return f"job {job_id} ({sorted(mentioned)[0]})"
        if sole_job_monitor and probe.pids and log_file:
            # `ps -o etime,pcpu -p <pid>` with nothing else to look at: the only
            # job this session monitors is the plausible subject.
            return f"job {job_id} (pid {sorted(probe.pids)[0]})"
    return None


def _rejection(target: dict, matched: str, agent_id: str, session_id: str) -> dict:
    monitor_id = target.get("monitor_id") or "?"
    interval = int(target.get("interval_seconds") or 30)
    remaining = target.get("remaining_seconds")
    attached = target.get("created_at") or time.time()
    attached_txt = time.strftime("%H:%M:%S", time.localtime(attached))
    condition = target.get("condition") or "the watched condition"
    note = (target.get("note") or "").strip()

    attempts = _note_attempt((agent_id, session_id, monitor_id, matched))

    if remaining is None:
        remaining_txt = "no deadline (runs until it fires)"
    else:
        minutes = int(remaining) // 60
        remaining_txt = f"~{minutes} min left" if minutes else "<1 min left"

    lines = [
        "REJECTED: that target is already watched by an active monitor.",
        f"`{matched}` is covered by monitor `{monitor_id}` (attached "
        f"{attached_txt}, interval {interval}s, {remaining_txt}, condition: "
        f"{condition}).",
        f"This is read attempt #{attempts} of that target since the monitor was "
        f"attached. Polling cannot make the watched process finish sooner, and "
        f"the result will arrive on its own.",
        "",
        "End your turn now. That is the correct next step, not abandonment: the "
        "monitor resumes this session exactly once when the condition fires (or "
        "when the process ends / the monitor expires), with the log tail attached.",
        f"If the wait no longer matters, call monitor(action=\"detach\", "
        f"monitor_id=\"{monitor_id}\") and get on with other work — that removes "
        f"this refusal.",
    ]
    if note:
        lines.insert(3, f"You attached it with the note: {note}")

    return {
        "error": "\n".join(lines),
        "level": "dangerous",
        "score": 6,
        "reasons": [f"read of a target already covered by monitor {monitor_id}"],
        "blocked_patterns": ["monitored_target"],
        "_safety": {
            "source": "guard", "mode": "monitored_target", "level": "dangerous",
            "decision": "block", "model_decision": None, "confidence": None,
            "event_id": None,
            "blocked_patterns": ["monitored_target"],
            "reasons": [f"read of a target already covered by monitor {monitor_id}"][:4],
        },
    }


def check_monitored_read(script: str, agent: dict, session_id: str) -> Optional[dict]:
    """Refuse a pure-read poll of a target an active monitor already watches.

    Returns the nudge rejection dict (same shape as the other bash guards) when
    the script's only substantive action is reading a monitored target, else
    None. Fails open on every error path: a registry that cannot be read must
    never block a legitimate call.
    """
    probe = analyze(script)
    if not probe.pure_read:
        return None
    if not (probe.paths or probe.newest_dirs or probe.pids
            or probe.liveness_words):
        return None                     # nothing identifiable to be watching

    agent = agent or {}
    agent_id = agent.get("agent_id") or agent.get("id") or ""
    if not agent_id:
        return None

    try:
        from backend.agent_runtime import monitors
        targets = monitors.monitored_targets(agent_id, session_id or "default")
    except Exception:
        return None
    if not targets:
        return None

    job_monitors = [t for t in targets if t.get("job_id")]
    sole_job_monitor = len(job_monitors) == 1

    for target in targets:
        matched = _match_target(target, probe, sole_job_monitor)
        if matched:
            return _rejection(target, matched, agent_id, session_id or "default")
    return None
