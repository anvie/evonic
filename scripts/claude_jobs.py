#!/usr/bin/env python3
"""Monitor detached ``claude -p`` jobs started by ``backend/provider/claude_cli_jobs.py``.

The tmux session that hosts a job is intentionally silent: the launcher redirects
the CLI's stdout/stderr into ``out.jsonl`` / ``err.log`` so nothing is scraped from
the pane.  This script is the human-readable window onto those files.

    ./scripts/claude_jobs.py                 # list every job dir
    ./scripts/claude_jobs.py list -a         # include finished jobs
    ./scripts/claude_jobs.py watch           # follow the newest running job
    ./scripts/claude_jobs.py watch 23727fe74c99
    ./scripts/claude_jobs.py watch --raw     # dump raw JSONL lines instead

``watch`` renders stream-json events: init banner, rolling thinking progress,
streamed text, tool calls, and the final result summary.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from typing import Any, Dict, List, Optional

JOB_ROOT = os.environ.get("EVONIC_CLAUDE_CLI_JOB_ROOT", "/tmp/evonic-claude")
SESSION_PREFIX = "evonic-cc-"
POLL = 0.15


# --------------------------------------------------------------------------- helpers

def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _exit_code(path: str) -> Optional[int]:
    try:
        with open(os.path.join(path, "exit"), encoding="utf-8") as fh:
            return int((fh.read() or "").strip())
    except (OSError, ValueError):
        return None


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _alive(meta: Dict[str, Any], path: str) -> bool:
    if _exit_code(path) is not None:
        return False
    pid = int(meta.get("pid") or 0)
    if pid > 0:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            pass
    session = meta.get("session") or ""
    if not session:
        return False
    try:
        proc = subprocess.run(["tmux", "has-session", "-t", session],
                              capture_output=True, text=True, timeout=10)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _last_event(path: str) -> str:
    """Cheap "what is it doing now" probe: classifies the last JSONL record."""
    try:
        with open(os.path.join(path, "out.jsonl"), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 8192))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return "-"
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        return _describe(event)
    return "-"


def _cli_session(path: str) -> str:
    """The CLI's own session id, taken from its ``system/init`` line (enables --resume)."""
    try:
        with open(os.path.join(path, "out.jsonl"), encoding="utf-8", errors="replace") as fh:
            for _ in range(5):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                event = json.loads(line)
                if event.get("type") == "system" and event.get("session_id"):
                    return str(event["session_id"])
    except (OSError, ValueError):
        pass
    return ""


def _describe(event: Dict[str, Any]) -> str:
    kind = event.get("type", "?")
    if kind == "system":
        return "init" if event.get("subtype") == "init" else str(event.get("subtype") or kind)
    if kind == "stream_event":
        inner = event.get("event") or {}
        if inner.get("type") == "content_block_delta":
            delta = (inner.get("delta") or {}).get("type", "")
            return {"thinking_delta": "thinking", "text_delta": "text",
                    "input_json_delta": "tool-input"}.get(delta, delta or "delta")
        return str(inner.get("type") or kind)
    if kind == "result":
        return "result"
    return kind


def _jobs(include_finished: bool) -> List[Dict[str, Any]]:
    try:
        names = sorted(os.listdir(JOB_ROOT))
    except OSError:
        return []
    rows: List[Dict[str, Any]] = []
    for name in names:
        path = os.path.join(JOB_ROOT, name)
        if not os.path.isdir(path):
            continue
        meta = _read_json(os.path.join(path, "meta.json")) or {}
        code = _exit_code(path)
        alive = _alive(meta, path)
        if not (alive or include_finished):
            continue
        rows.append({
            "id": meta.get("id") or name,
            "path": path,
            "meta": meta,
            "alive": alive,
            "code": code,
            "size": _size(os.path.join(path, "out.jsonl")),
            "err": _size(os.path.join(path, "err.log")),
            "started": float(meta.get("started_at") or 0),
            "last": _last_event(path) if alive else "-",
            "cli_session": _cli_session(path),
        })
    rows.sort(key=lambda r: r["started"], reverse=True)
    return rows


def _dur(seconds: float) -> str:
    seconds = int(max(0, seconds))
    return f"{seconds // 3600:d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _human(n: int) -> str:
    step = 1024.0
    for unit in ("B", "K", "M", "G"):
        if n < step:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= step
    return f"{n:.1f}T"


# --------------------------------------------------------------------------- list

def cmd_list(args: argparse.Namespace) -> int:
    rows = _jobs(args.all)
    if not rows:
        print(f"no {'jobs' if args.all else 'running jobs'} under {JOB_ROOT}")
        return 0
    now = time.time()
    print(f"{'JOB':14} {'STATE':9} {'ELAPSED':>9} {'OUT':>7} {'AGENT':22} {'LAST':10} SESSION")
    for row in rows:
        meta = row["meta"]
        state = "running" if row["alive"] else f"exit {row['code']}"
        agent = str(meta.get("agent_id") or "-")[:22]
        print(f"{row['id']:14} {state:9} {_dur(now - row['started']):>9} "
              f"{_human(row['size']):>7} {agent:22} {row['last']:10} "
              f"{meta.get('session_id') or '-'}")
        if args.verbose:
            print(f"    dir={row['path']} model={meta.get('model') or '-'} "
                  f"pid={meta.get('pid') or '-'} err={row['err']}B")
            cli_session = row["cli_session"]
            if cli_session:
                print(f"    claude --resume {cli_session}")
    if not args.all:
        print("\nuse 'list -a' for finished jobs, 'watch <job>' to follow one")
    return 0


# --------------------------------------------------------------------------- watch

class _Renderer:
    def __init__(self, show_thinking: bool = True) -> None:
        self.show_thinking = show_thinking
        self.thinking_chars = 0
        self.thinking_tokens = 0
        self.text_open = False
        self._last_thinking_note = 0.0

    def handle(self, event: Dict[str, Any], out) -> bool:
        """Render one event. Returns True when it was the final ``result``."""
        kind = event.get("type")
        if kind == "system":
            sub = event.get("subtype")
            if sub == "init":
                out.write(f"[init] model={event.get('model')} "
                          f"session={event.get('session_id')} "
                          f"tools={len(event.get('tools') or [])} "
                          f"version={event.get('claude_code_version')}\n")
            elif sub == "status":
                out.write(f"[status] {event.get('status')}\n")
            elif sub == "thinking_tokens":
                self.thinking_tokens = int(event.get("estimated_tokens") or 0)
                self.thinking_chars += len(str(event.get("estimated_tokens_delta") or ""))
                now = time.time()
                if now - self._last_thinking_note >= 2.0:
                    self._last_thinking_note = now
                    out.write(f"[thinking] ~{self.thinking_tokens} tokens\n")
            out.flush()
            return False
        if kind == "stream_event":
            inner = event.get("event") or {}
            itype = inner.get("type")
            if itype == "content_block_start":
                block = inner.get("content_block") or {}
                if block.get("type") == "tool_use":
                    self._close_text(out)
                    out.write(f"\n[tool] {block.get('name')} "
                              f"{json.dumps(block.get('input') or {}, ensure_ascii=False)[:160]}\n")
                    out.flush()
            elif itype == "content_block_delta":
                delta = inner.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "thinking_delta":
                    if not self.show_thinking:
                        return False
                    piece = str(delta.get("thinking") or "")
                    if not piece:
                        return False
                    self.thinking_chars += len(piece)
                    now = time.time()
                    if now - self._last_thinking_note >= 2.0:
                        self._last_thinking_note = now
                        out.write(f"[thinking] {self.thinking_chars} chars"
                                  f"{', ~' + str(self.thinking_tokens) + ' tokens' if self.thinking_tokens else ''}\n")
                        out.flush()
                elif dtype == "text_delta":
                    piece = str(delta.get("text") or "")
                    if piece:
                        if not self.text_open:
                            out.write("\n[text] ")
                            self.text_open = True
                        out.write(piece)
                        out.flush()
                elif dtype == "input_json_delta":
                    pass
            elif itype == "message_stop":
                self._close_text(out)
            return False
        if kind == "assistant":
            msg = event.get("message") or {}
            for block in msg.get("content") or []:
                if block.get("type") == "tool_use":
                    self._close_text(out)
                    out.write(f"\n[tool] {block.get('name')}\n")
                    out.flush()
            return False
        if kind == "result":
            self._close_text(out)
            usage = event.get("usage") or {}
            out.write("\n[result] "
                      f"subtype={event.get('subtype')} "
                      f"is_error={event.get('is_error')} "
                      f"duration={_dur((event.get('duration_ms') or 0) / 1000)} "
                      f"api={_dur((event.get('duration_api_ms') or 0) / 1000)} "
                      f"turns={event.get('num_turns')} "
                      f"in={usage.get('input_tokens')} out={usage.get('output_tokens')}\n")
            if event.get("result"):
                out.write(str(event.get("result"))[:2000] + "\n")
            out.flush()
            return True
        return False

    def _close_text(self, out) -> None:
        if self.text_open:
            out.write("\n")
            out.flush()
            self.text_open = False


def cmd_watch(args: argparse.Namespace) -> int:
    job = args.job
    if not job:
        running = [r for r in _jobs(False)]
        if not running:
            print(f"no running job under {JOB_ROOT}; showing the newest one instead")
            running = _jobs(True)
        if not running:
            return 1
        job = running[0]["id"]
    path = job if os.path.isdir(job) else os.path.join(JOB_ROOT, job)
    meta = _read_json(os.path.join(path, "meta.json")) or {}
    out_path = os.path.join(path, "out.jsonl")
    if not os.path.exists(out_path):
        print(f"no out.jsonl in {path}")
        return 1

    print(f"# job {meta.get('id') or os.path.basename(path)}  agent={meta.get('agent_id')} "
          f"session={meta.get('session_id')}  model={meta.get('model')}\n"
          f"# dir {path}\n# claude session {_cli_session(path) or '-'}\n")

    renderer = _Renderer(show_thinking=not args.no_thinking)
    offset = 0 if args.from_start else _size(out_path)
    if offset:
        print(f"# following from the end ({_human(offset)} already written); "
              f"use --from-start for the full transcript\n")
    partial = ""
    finished = False
    with open(out_path, encoding="utf-8", errors="replace") as fh:
        idle_since = time.time()
        while True:
            fh.seek(offset)
            chunk = fh.read()
            if chunk:
                offset += len(chunk)
                idle_since = time.time()
                partial += chunk
                *lines, partial = partial.split("\n")
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if args.raw:
                        print(line)
                        continue
                    if renderer.handle(event, __import__("sys").stdout):
                        finished = True
                if finished:
                    break
            code = _exit_code(path)
            if code is not None and not chunk:
                if finished:
                    break
                break
            if args.exit_on_finish and _exit_code(path) is not None:
                break
            if time.time() - idle_since > args.idle_warn and not args.quiet:
                print(f"[idle] no new event for {int(time.time() - idle_since)}s "
                      f"(out={_human(_size(out_path))})")
                idle_since = time.time()
            time.sleep(POLL)

    code = _exit_code(path)
    if code is None:
        print("\n# job still running (watch detached)")
    else:
        err = ""
        try:
            with open(os.path.join(path, "err.log"), encoding="utf-8", errors="replace") as fh:
                err = fh.read().strip()
        except OSError:
            pass
        print(f"\n# exit {code}" + (f"\n# stderr: {err[-1500:]}" if err else ""))
    return 0


# --------------------------------------------------------------------------- cli

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="list job directories")
    p_list.add_argument("-a", "--all", action="store_true", help="include finished jobs")
    p_list.add_argument("-v", "--verbose", action="store_true", help="show dir, model, pid")
    p_list.set_defaults(func=cmd_list)

    p_watch = sub.add_parser("watch", help="follow a job's stream-json output")
    p_watch.add_argument("job", nargs="?", help="job id or path (default: newest running)")
    p_watch.add_argument("--from-start", action="store_true", help="replay the whole file")
    p_watch.add_argument("--raw", action="store_true", help="print raw JSONL records")
    p_watch.add_argument("--no-thinking", action="store_true", help="hide thinking progress")
    p_watch.add_argument("--idle-warn", type=int, default=60,
                         help="warn after N seconds without a new event (0 disables)")
    p_watch.add_argument("--exit-on-finish", action="store_true",
                         help="stop as soon as the job writes its exit code")
    p_watch.add_argument("-q", "--quiet", action="store_true", help="no idle warnings")
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args()
    if not getattr(args, "func", None):
        args = parser.parse_args(["list"])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
