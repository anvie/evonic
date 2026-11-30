"""Claude subscription access through the official ``claude -p`` CLI.

Evonic never reads, copies or refreshes Claude OAuth tokens. The user logs in
with ``claude auth login`` and Evonic only spawns the CLI in print mode, so the
Claude Code client itself talks to Anthropic. The CLI runs here as a plain LLM:
its built-in tools, settings, MCP servers and session persistence are disabled,
and Evonic's own tools are emulated through ``--json-schema`` so the agent loop,
workplaces and safety checks in Evonic stay in charge of every action.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

DEFAULT_TIMEOUT = 300
STATUS_TTL = 30
# Above this size the system prompt goes through stdin instead of argv
# (single argv strings are capped at ~128 KB on Linux).
MAX_ARGV_SYSTEM_PROMPT = 100_000

KNOWN_MODELS = [
    {"id": "claude-fable-5-1", "name": "Claude Fable 5.1"},
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5"},
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5"},
]

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["name", "arguments"],
            },
        },
    },
    "required": ["text"],
}

# Only the newest pictures are sent: older ones are long dealt with, and every
# image costs input tokens on each turn of the agent loop.
MAX_IMAGES = 4

# Same child-env policy as pi-claude-bridge: no claude.ai cloud MCP discovery,
# and Evonic owns context management so the CLI must not auto-compact.
CHILD_ENV = {
    "ENABLE_CLAUDEAI_MCP_SERVERS": "0",
    "DISABLE_AUTO_COMPACT": "1",
}

# Thinking-budget (tokens) upper bounds -> Claude Code ``--effort`` level.
_EFFORT_STEPS = ((2_048, "low"), (8_192, "medium"), (24_576, "high"), (65_536, "xhigh"))
_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Progress marker: the CLI redacts thinking text (thinking_delta arrives empty and
# only `estimated_tokens` moves), so the live row gets a small tick while the model
# deliberates instead of sitting silent for minutes.
THINKING_TICK_SECONDS = 5.0
THINKING_TICK = "\u00b7"

_reaped = False
_status_lock = threading.Lock()
_status_cache: Dict[str, Any] = {"at": 0.0, "value": None}
_workdir: Optional[str] = None


def claude_binary() -> Optional[str]:
    return shutil.which("claude")


def _neutral_cwd() -> str:
    """Empty directory so no project CLAUDE.md or settings leak into prompts."""
    global _workdir
    if not _workdir or not os.path.isdir(_workdir):
        _workdir = tempfile.mkdtemp(prefix="evonic-claude-cli-")
    return _workdir


def get_status(force: bool = False) -> Dict[str, Any]:
    """Return ``{installed, logged_in, version, auth_method, error}`` (cached)."""
    with _status_lock:
        now = time.time()
        cached = _status_cache["value"]
        if cached is not None and not force and now - _status_cache["at"] < STATUS_TTL:
            return cached

    binary = claude_binary()
    status: Dict[str, Any] = {
        "installed": bool(binary), "logged_in": False, "version": "",
        "auth_method": "", "error": "",
    }
    if not binary:
        status["error"] = "Claude Code CLI not found. Install it, then run `claude auth login`."
    else:
        try:
            version = subprocess.run(
                [binary, "--version"], capture_output=True, text=True, timeout=10,
                stdin=subprocess.DEVNULL, cwd=_neutral_cwd())
            status["version"] = version.stdout.strip().split(" ")[0]
            auth = subprocess.run(
                [binary, "auth", "status"], capture_output=True, text=True, timeout=15,
                stdin=subprocess.DEVNULL, cwd=_neutral_cwd())
            info = json.loads(auth.stdout or "{}")
            status["logged_in"] = bool(info.get("loggedIn"))
            status["auth_method"] = info.get("authMethod") or ""
            if not status["logged_in"]:
                status["error"] = "Not logged in. Run `claude auth login` in a terminal."
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            status["error"] = f"Could not query Claude Code CLI: {exc}"

    with _status_lock:
        _status_cache.update(at=time.time(), value=status)
    return status


def resolve_effort(thinking: bool, budget: int = 0) -> str:
    """Map Evonic's thinking flag/budget onto a ``--effort`` level.

    Thinking off -> ``low``. Thinking on without a budget -> ``medium``; with a
    budget the closest level is chosen. An explicit level name is passed through.
    """
    if isinstance(budget, str) and budget.lower() in _VALID_EFFORTS:
        return budget.lower()
    if not thinking:
        return "low"
    try:
        budget = int(budget or 0)
    except (TypeError, ValueError):
        budget = 0
    if budget <= 0:
        return "medium"
    for limit, level in _EFFORT_STEPS:
        if budget <= limit:
            return level
    return "max"


def _content_text(content: Any, images: Optional[List[Dict[str, Any]]] = None) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif part.get("type") in ("image_url", "image"):
                    block = _image_block(part)
                    if block is not None and images is not None:
                        images.append(block)
                        parts.append(f"[image {len(images)} attached]")
                    else:
                        parts.append("[image omitted: could not be read as an inline image]")
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(p for p in parts if p)
    return json.dumps(content, ensure_ascii=False)


_DATA_URL = re.compile(r"^data:(image/[\w.+-]+);base64,(.+)$", re.DOTALL)


def _image_block(part: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """OpenAI ``image_url`` (data URL) / Anthropic ``image`` part -> Claude image block."""
    if part.get("type") == "image" and isinstance(part.get("source"), dict):
        return {"type": "image", "source": part["source"]}
    url = part.get("image_url")
    url = url.get("url", "") if isinstance(url, dict) else (url or "")
    match = _DATA_URL.match(url)
    if not match:
        return None
    return {"type": "image", "source": {
        "type": "base64", "media_type": match.group(1), "data": match.group(2)}}


_IMAGE_MARKER = re.compile(r"\[image (\d+) attached\]")


def _stream_content(transcript: str, images: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Content blocks with each image right where the transcript mentions it.

    Putting every picture in front of the text left the model matching "[image 3
    attached]" against a pile of images, and it sometimes claimed it saw none.
    """
    first_sent = len(images) - MAX_IMAGES
    blocks: List[Dict[str, Any]] = []
    pos = 0

    def add_text(text: str) -> None:
        if text:
            blocks.append({"type": "text", "text": text})

    for match in _IMAGE_MARKER.finditer(transcript):
        number = int(match.group(1))
        add_text(transcript[pos:match.start()])
        pos = match.end()
        if number - 1 < first_sent:
            add_text(f"[image {number}: an older picture, no longer attached]")
        else:
            add_text(f"[image {number}, shown below]")
            blocks.append(images[number - 1])
    add_text(transcript[pos:])
    return blocks


def _format_transcript(messages: List[Dict[str, Any]],
                       images: Optional[List[Dict[str, Any]]] = None) -> str:
    """Flatten OpenAI-style messages (incl. tool calls/results) into a transcript."""
    blocks = []
    for message in messages:
        role = message.get("role")
        text = _content_text(message.get("content"), images)
        if role == "user":
            blocks.append(f"[user]\n{text}")
        elif role == "assistant":
            lines = [f"[assistant]\n{text}"] if text else []
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                lines.append(
                    f"[assistant tool_call id={call.get('id', '')} name={fn.get('name', '')}]\n"
                    f"{fn.get('arguments', '{}')}")
            if lines:
                blocks.append("\n".join(lines))
        elif role == "tool":
            blocks.append(f"[tool_result id={message.get('tool_call_id', '')}]\n{text}")
    return "\n\n".join(blocks)


def _tool_instructions(tools: List[Dict[str, Any]], tool_choice: Optional[str]) -> str:
    specs = []
    for tool in tools:
        fn = tool.get("function", {})
        specs.append({
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        })
    rule = (f"You MUST call the tool `{tool_choice}` in this reply."
            if tool_choice else
            "Call tools only when they are needed; otherwise leave tool_calls empty.")
    return (
        "\n\n# Tools\n"
        "The tools listed below are NOT native function-calling tools in this session; "
        "never invoke them as native tool calls (that fails with 'No such tool "
        "available'). Instead you call them by writing them into your final structured "
        "reply, a JSON object with `text` (what you say to the user, may be empty when "
        "calling tools) and `tool_calls` (list of {name, arguments}). Evonic executes "
        "every entry in `tool_calls` and the conversation continues with [tool_result] "
        "entries. `arguments` must follow the tool's JSON schema. You have no other "
        f"tools. {rule}\n\n{json.dumps(specs, ensure_ascii=False)}")


def _final_result(stdout: str) -> Dict[str, Any]:
    """Pick the ``result`` event out of ``--output-format stream-json`` output."""
    for line in reversed((stdout or "").splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    raise json.JSONDecodeError("no result event", stdout or "", 0)


def _classify_error(text: str) -> str:
    low = (text or "").lower()
    if any(s in low for s in ("not logged in", "login", "authenticat", "401", "oauth token")):
        return "auth_error"
    if any(s in low for s in ("rate limit", "usage limit", "429", "limit reached")):
        return "rate_limit_error"
    if any(s in low for s in ("prompt is too long", "context")):
        return "context_length_error"
    if any(s in low for s in ("overloaded", "529", "500", "502", "503")):
        return "provider_error"
    return "llm_error"


def _fail(error_type: str, detail: str, duration_ms: int) -> Dict[str, Any]:
    return {"success": False, "error_type": error_type, "error": detail,
            "duration_ms": duration_ms}


def _setting(key: str, default: str) -> str:
    raw = os.environ.get("EVONIC_" + key.upper())
    if raw is None:
        try:
            from models.db import db
            raw = db.get_setting(key, default)
        except Exception:  # noqa: BLE001 - a missing DB must not break the provider
            raw = default
    return str(default if raw is None else raw)


def _setting_int(key: str, default: int) -> int:
    try:
        return int(_setting(key, str(default)).strip())
    except (TypeError, ValueError):
        return int(default)


def transport_name() -> str:
    """``tmux`` (default) or ``subprocess`` (fallback, used by unit tests)."""
    choice = (_setting("claude_cli_transport", "tmux") or "tmux").strip().lower()
    if choice not in ("tmux", "subprocess"):
        choice = "tmux"
    if choice == "tmux":
        try:
            from backend.provider import claude_cli_jobs
            if not claude_cli_jobs.tmux_available():
                return "subprocess"
        except Exception:  # noqa: BLE001
            return "subprocess"
    return choice


def _build_command(binary: str, model: str, messages: List[Dict[str, Any]],
                   tools: Optional[List[Dict[str, Any]]], tool_choice: Optional[str],
                   thinking: bool, thinking_budget: int) -> tuple:
    """Return ``(argv, stdin_text)``. Session persistence stays on, so a call can
    be resumed with ``--resume <session_id>`` after an idle timeout."""
    system_parts = [_content_text(m.get("content")) for m in messages if m.get("role") == "system"]
    system_prompt = "\n\n".join(p for p in system_parts if p) or "You are a helpful assistant."
    if tools:
        system_prompt += _tool_instructions(tools, tool_choice)
    images: List[Dict[str, Any]] = []
    transcript = _format_transcript([m for m in messages if m.get("role") != "system"], images)

    cmd = [
        binary, "-p", "--model", model, "--output-format", "stream-json", "--verbose",
        "--include-partial-messages", "--tools", "", "--disable-slash-commands",
        "--setting-sources", "", "--strict-mcp-config",
    ]
    cmd += ["--effort", resolve_effort(thinking, thinking_budget)]
    if tools:
        cmd += ["--json-schema", json.dumps(_OUTPUT_SCHEMA)]

    stdin_text = transcript or "[user]\n(empty)"
    if len(system_prompt.encode("utf-8")) <= MAX_ARGV_SYSTEM_PROMPT:
        cmd += ["--system-prompt", system_prompt]
    else:
        cmd += ["--system-prompt", "Follow the instructions in the <system> block of the input."]
        stdin_text = f"<system>\n{system_prompt}\n</system>\n\n{stdin_text}"

    if images:
        # Plain-text stdin cannot carry images; stream-json input can.
        cmd += ["--input-format", "stream-json", "--verbose"]
        stdin_text = json.dumps({"type": "user", "message": {
            "role": "user", "content": _stream_content(stdin_text, images)}}) + "\n"
    return cmd, stdin_text


def _consume_event(event: Dict[str, Any], state: Dict[str, Any],
                   stream_callback: Optional[Callable[[str, str], None]]) -> bool:
    """Fold one stream-json event into ``state``. Returns True on the final result."""
    kind = event.get("type")
    if kind == "system":
        subtype = event.get("subtype")
        if subtype == "init":
            state["session_id"] = event.get("session_id") or state.get("session_id")
        elif subtype == "thinking_tokens":
            tokens = event.get("estimated_tokens")
            if isinstance(tokens, int):
                state["thinking_tokens"] = tokens
            now = time.time()
            if stream_callback and now - state.get("tick", 0.0) >= THINKING_TICK_SECONDS:
                state["tick"] = now
                state["ticked"] = True
                stream_callback("thinking", THINKING_TICK)
        return False
    if kind == "stream_event":
        inner = event.get("event") or {}
        if inner.get("type") == "content_block_delta":
            delta = inner.get("delta") or {}
            if delta.get("type") == "thinking_delta" and stream_callback:
                text = delta.get("thinking") or ""
                if text:
                    state["real_text"] = True
                    stream_callback("thinking", text)
        return False
    if kind == "result":
        state["result"] = event
        return True
    return False


def _run_subprocess(cmd: List[str], stdin_text: str, wall: int,
                    stream_callback: Optional[Callable[[str, str], None]] = None) -> Dict[str, Any]:
    state: Dict[str, Any] = {"session_id": None, "result": None}
    try:
        proc = subprocess.run(
            cmd, input=stdin_text, capture_output=True, text=True, timeout=wall,
            cwd=_neutral_cwd(), env={**os.environ, **CHILD_ENV})
    except subprocess.TimeoutExpired:
        return {"data": None, "timed_out": True, "cancelled": False,
                "stderr": "", "stdout": "", "session_id": None}
    except OSError as exc:
        return {"data": None, "timed_out": False, "cancelled": False,
                "stderr": str(exc), "stdout": "", "session_id": None, "error": "connection_error"}
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            _consume_event(event, state, stream_callback)
    return {"data": state["result"], "timed_out": False, "cancelled": False,
            "stderr": proc.stderr or "", "stdout": proc.stdout or "",
            "session_id": state["session_id"]}


def _reap_once() -> None:
    """Drop tmux sessions and job dirs left over by an earlier process."""
    global _reaped
    if _reaped:
        return
    _reaped = True
    try:
        from backend.provider import claude_cli_jobs as jobs
        jobs.reap(wall_timeout=_setting_int("claude_cli_wall_timeout", 1800))
    except Exception:  # noqa: BLE001 - housekeeping must never break a call
        pass


def _run_once(cmd: List[str], stdin_text: str, *, model: str, idle: int, wall: int,
              stream_callback: Optional[Callable[[str, str], None]]) -> Dict[str, Any]:
    if transport_name() == "subprocess":
        return _run_subprocess(cmd, stdin_text, wall, stream_callback)

    from backend.provider import claude_cli_jobs as jobs

    state: Dict[str, Any] = {"session_id": None, "result": None}

    def on_event(event: Dict[str, Any]) -> bool:
        return _consume_event(event, state, stream_callback)

    # Who the job belongs to, so /stop can kill it instead of waiting for the model to finish
    # (agent_runtime.request_stop -> claude_cli_jobs.cancel_for_session).
    meta: Dict[str, Any] = {}
    try:
        from backend.llm_client import llm_call_context
        ctx = llm_call_context.get() or {}
        meta = {k: ctx[k] for k in ('agent_id', 'session_id') if ctx.get(k)}
    except Exception:  # noqa: BLE001 - binding is best effort, never a reason to fail the call
        meta = {}

    try:
        job = jobs.new_job(argv=cmd, stdin_text=stdin_text, env=dict(CHILD_ENV), model=model, meta=meta)
        jobs.start(job, cwd=_neutral_cwd())
    except OSError as exc:  # tmux missing or broken: run it inline instead
        outcome = _run_subprocess(cmd, stdin_text, wall, stream_callback)
        outcome.setdefault("stderr", "")
        outcome["stderr"] = outcome["stderr"] or str(exc)
        return outcome

    cancel_event = None
    try:
        from backend.llm_client import llm_cancel_event
        cancel_event = llm_cancel_event.get()
    except Exception:  # noqa: BLE001
        cancel_event = None

    outcome = jobs.run(
        job, on_event=on_event, idle_timeout=idle, wall_timeout=wall,
        is_cancelled=(lambda: bool(cancel_event.is_set())) if cancel_event is not None else None)
    if outcome.get("timed_out") or outcome.get("cancelled"):
        _log.info("claude-cli job %s stopped after %.0fs (thinking %s tokens, session %s)",
                  job["id"], outcome["duration_ms"] / 1000.0,
                  state.get("thinking_tokens"), state.get("session_id"))
    if state.get("ticked") and not state.get("real_text") and stream_callback:
        # The only thing the live row received was progress ticks; clear it so a
        # row of dots does not linger after the call.
        stream_callback("reset", "")
    outcome["data"] = state["result"]
    outcome["session_id"] = state["session_id"]
    return outcome


def _response_from(data: Dict[str, Any], model: str, tools: Optional[List[Dict[str, Any]]],
                   duration_ms: int) -> Dict[str, Any]:
    if data.get("is_error"):
        detail = str(data.get("result") or "claude -p failed")[:500]
        error_type = "rate_limit_error" if data.get("api_error_status") == 429 else _classify_error(detail)
        return _fail(error_type, detail, duration_ms)

    text = data.get("result") or ""
    tool_calls = []
    if tools:
        structured = data.get("structured_output")
        if not isinstance(structured, dict):
            try:
                structured = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                structured = {"text": text}
        text = structured.get("text") or ""
        known = {t.get("function", {}).get("name") for t in tools}
        for call in structured.get("tool_calls") or []:
            if call.get("name") in known:
                tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                    },
                })

    usage = data.get("usage") or {}
    cached = usage.get("cache_read_input_tokens", 0) or 0
    prompt_tokens = (usage.get("input_tokens", 0) or 0) + cached + (
        usage.get("cache_creation_input_tokens", 0) or 0)
    completion_tokens = usage.get("output_tokens", 0) or 0
    message: Dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "success": True,
        "response": {
            "model": model,
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        },
        "duration_ms": duration_ms,
    }


# Sent when a killed call is retried with --resume: the CLI already has the
# system prompt and the original turn in its session, so only a nudge is needed.
_RESUME_PROMPT = "[user]\nYour previous attempt was interrupted before it finished. Continue and give the final reply now.\n"


def send_request(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    thinking: bool = False,
    thinking_budget: int = 0,
    timeout: Optional[int] = None,
    stream_callback: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """Run one completion. Returns ``{success, response}`` in OpenAI chat shape.

    The call runs detached in tmux and is bounded by an *idle* timeout (no event
    at all) plus a safety wall clock, so a model that deliberates for many minutes
    is not killed mid-thought. If it is killed anyway, the call is retried once
    with ``--resume <session_id>`` so the loaded context is not thrown away.
    """
    start = time.time()
    binary = claude_binary()
    if not binary:
        return _fail("connection_error", get_status()["error"], 0)
    _reap_once()

    cmd, stdin_text = _build_command(binary, model, messages, tools, tool_choice,
                                     thinking, thinking_budget)
    idle = _setting_int("claude_cli_idle_timeout", 120)
    wall = max(int(timeout or 0), _setting_int("claude_cli_wall_timeout", 1800))
    retries = max(0, _setting_int("claude_cli_resume_retries", 1))

    attempt = 0
    session_id: Optional[str] = None
    while True:
        run_cmd, run_stdin = cmd, stdin_text
        if attempt and session_id:
            run_cmd = cmd + ["--resume", session_id]
            run_stdin = _RESUME_PROMPT
        outcome = _run_once(run_cmd, run_stdin, model=model, idle=idle, wall=wall,
                            stream_callback=stream_callback)
        session_id = outcome.get("session_id") or session_id
        duration_ms = int((time.time() - start) * 1000)

        if outcome.get("cancelled"):
            return _fail("cancelled", "Claude CLI call cancelled", duration_ms)
        if outcome.get("data") is not None:
            return _response_from(outcome["data"], model, tools, duration_ms)
        if outcome.get("error") == "connection_error":
            return _fail("connection_error", outcome.get("stderr") or "claude -p failed", duration_ms)
        if outcome.get("timed_out") and session_id and attempt < retries:
            attempt += 1
            continue
        if outcome.get("timed_out"):
            return _fail("timeout_error", "claude -p timed out", duration_ms)
        detail = (outcome.get("stderr") or outcome.get("stdout") or "empty output").strip()[:500]
        return _fail(_classify_error(detail), detail, duration_ms)
