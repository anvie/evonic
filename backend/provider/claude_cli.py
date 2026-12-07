"""Claude subscription access through the official ``claude -p`` CLI.

Evonic never reads, copies or refreshes Claude OAuth tokens. The user logs in
with ``claude auth login`` and Evonic only spawns the CLI in print mode, so the
Claude Code client itself talks to Anthropic. The CLI runs here as a plain LLM:
its built-in tools, settings, MCP servers and session persistence are disabled,
and Evonic's own tools are emulated through ``--json-schema`` so the agent loop,
workplaces and safety checks in Evonic stay in charge of every action.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

_logger = logging.getLogger(__name__)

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
        "tools.\n\n"
        "## Why your usual tools look missing\n"
        "This process drives the Claude Code CLI as a plain text LLM: its own `Bash`, "
        "`Read`, `Write`, `Edit`, `Grep`, `Glob`, `Task`, `WebFetch` and similar tools "
        "were switched off on purpose and do not exist here. When you feel the urge to "
        "call one of them natively, that is the wrong channel, not a missing tool: the "
        "equivalent action is a `tool_calls` entry for the matching tool below (a shell "
        "command is the `bash` tool). Every tool below is available in every turn. "
        "Never claim a tool is unavailable, and never end your turn just because the "
        "native channel failed — re-issue the action through `tool_calls` instead. "
        "Writing a tool call as text (`<invoke ...>` markup, ```tool blocks, or "
        "function-call JSON inside `text`) does nothing: it is not executed, and any "
        "result you write for it would be fabricated.\n\n"
        f"{rule}\n\n{json.dumps(specs, ensure_ascii=False)}")


# ── Wrong-channel tool attempts ───────────────────────────────────────────────
# Native tools are disabled (``--tools ""``). A model that reaches for them
# anyway either gets "No such tool available" or writes Claude Code's inner XML
# into its answer — sometimes inventing a ``<tool_result>`` for the fake call.
# Both are detected here so the caller can retry with a corrective instruction
# instead of returning a turn in which nothing actually ran.

_NATIVE_MARKUP_RE = re.compile(
    r"<\s*/?\s*(?:invoke|tool_use|tool_result|function_calls|function_results?)\b"
    r"|\bantml:(?:invoke|tool_use)\b",
    re.IGNORECASE,
)

# Whole ``<invoke ...>...</invoke>`` blocks, which also swallow the fabricated
# tool result the model may have written underneath them.
_NATIVE_BLOCK_RE = re.compile(
    r"<\s*(?:invoke|tool_use|tool_result|function_calls)\b[^>]*>.*?"
    r"<\s*/\s*(?:invoke|tool_use|tool_result|function_calls)\s*>",
    re.IGNORECASE | re.DOTALL,
)

_NATIVE_SELF_CLOSE_RE = re.compile(
    r"<\s*(?:invoke|tool_use)\b[^>]*/\s*>", re.IGNORECASE)

_NATIVE_TAG_RE = re.compile(
    r"<\s*/?\s*(?:invoke|tool_use|tool_result|function_calls|function_results?)\b[^>]*>",
    re.IGNORECASE)

# "the tool is missing" claims, in the languages agents run in. The loop-level
# detector in ``agent_runtime/output_parser.py`` is the general one; this copy is
# provider-local so the CLI adapter stays self-contained.
_UNAVAILABLE_CLAIM_RE = re.compile(
    r"(?:is|are)\s+(?:not|no\s+longer)\s+(?:be\s+)?available"
    r"|(?:not|no\s+longer)\s+(?:be\s+)?available"
    r"|\bunavailable\b|no\s+such\s+tool"
    r"|\b(?:cannot|can't|unable\s+to)\s+(?:be\s+)?(?:call|invoke|use|access)\b"
    r"|\bnot\s+(?:enabled|exposed|registered)\b"
    r"|\btidak\s+(?:tersedia|aktif|di(?:s|z)inkan)\b"
    r"|\btidak\s+(?:bisa|dapat|boleh)\s+(?:di)?(?:pakai|gunakan|panggil|akses|jalankan)\b",
    re.IGNORECASE,
)

_CORRECTIVE_PROMPT = (
    "## Correction for this retry\n"
    "Your previous reply tried to act through a channel that does not exist here "
    "(a native tool call, `<invoke ...>` markup, or a fabricated `<tool_result>`), "
    "or it told the user that one of the tools above was unavailable. Both are "
    "wrong. The native tools of the CLI are disabled on purpose; the tools in the "
    "list above are available in this turn and are called by emitting `tool_calls` "
    "in the structured JSON reply. Re-issue the action you wanted as `tool_calls` "
    "now. Never claim a listed tool is unavailable and never invent a tool result."
)

# Claude Code tool names -> Evonic tool names, checked only against the tools
# actually offered in this request. Only names whose arguments line up are
# mapped (``Bash`` takes ``command``, ``Read``/``Write`` take ``file_path``);
# ``Edit`` is left out because it sends ``old_string``/``new_string`` while
# Evonic's ``str_replace`` expects ``old_str``/``new_str``.
_TOOL_ALIASES = {
    "shell": "bash",
    "run_command": "bash",
    "read": "read_file",
    "readfile": "read_file",
    "write": "write_file",
    "writefile": "write_file",
}


def _resolve_tool_name(name: str, known) -> Optional[str]:
    """Map a model-supplied tool name onto an offered one (case/alias tolerant)."""
    if not name or not known:
        return None
    if name in known:
        return name
    low = str(name).strip().lower()
    for candidate in known:
        if candidate.lower() == low:
            return candidate
    alias = _TOOL_ALIASES.get(low)
    if alias and alias in known:
        return alias
    return None


def _native_tool_misuse(text: str, tools: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """Describe a wrong-channel tool attempt in *text*, or return ``None``.

    Two shapes count: Claude Code's own tool-call markup in the reply text, and
    a claim that an offered tool is unavailable. Either one means the model did
    not use the structured ``tool_calls`` channel it was given.
    """
    if not text:
        return None
    if _NATIVE_MARKUP_RE.search(text):
        return "pseudo-native tool markup in the reply text"
    low = text.lower()
    for tool in tools or []:
        name = tool.get("function", {}).get("name", "")
        if not name:
            continue
        index = low.find(name.lower())
        if index < 0:
            continue
        window = text[max(0, index - 160): index + len(name) + 240]
        if _UNAVAILABLE_CLAIM_RE.search(window):
            return f"claim that `{name}` is unavailable"
    return None


def _strip_native_markup(text: str) -> str:
    """Remove Claude Code tool-call XML (and its fake results) from visible text."""
    if not text:
        return text
    cleaned = _NATIVE_BLOCK_RE.sub("", text)
    cleaned = _NATIVE_SELF_CLOSE_RE.sub("", cleaned)
    cleaned = _NATIVE_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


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


def send_request(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[str] = None,
    thinking: bool = False,
    thinking_budget: int = 0,
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """Run one completion. Returns ``{success, response}`` in OpenAI chat shape."""
    start = time.time()
    binary = claude_binary()
    if not binary:
        return _fail("connection_error", get_status()["error"], 0)

    system_parts = [_content_text(m.get("content")) for m in messages if m.get("role") == "system"]
    system_prompt = "\n\n".join(p for p in system_parts if p) or "You are a helpful assistant."
    if tools:
        system_prompt += _tool_instructions(tools, tool_choice)
    images: List[Dict[str, Any]] = []
    transcript = _format_transcript([m for m in messages if m.get("role") != "system"], images)

    def _invoke(system_text: str):
        """Run the CLI once for *system_text*. Returns ``(data, failure)``."""
        cmd = [
            binary, "-p", "--model", model, "--output-format", "json",
            "--tools", "", "--no-session-persistence", "--disable-slash-commands",
            "--setting-sources", "", "--strict-mcp-config",
        ]
        cmd += ["--effort", resolve_effort(thinking, thinking_budget)]
        if tools:
            cmd += ["--json-schema", json.dumps(_OUTPUT_SCHEMA)]

        stdin_text = transcript or "[user]\n(empty)"
        if len(system_text.encode("utf-8")) <= MAX_ARGV_SYSTEM_PROMPT:
            cmd += ["--system-prompt", system_text]
        else:
            cmd += ["--system-prompt",
                    "Follow the instructions in the <system> block of the input."]
            stdin_text = f"<system>\n{system_text}\n</system>\n\n{stdin_text}"

        if images:
            # Plain-text stdin cannot carry images; stream-json input can.
            cmd += ["--input-format", "stream-json", "--verbose"]
            cmd[cmd.index("--output-format") + 1] = "stream-json"
            stdin_text = json.dumps({"type": "user", "message": {
                "role": "user", "content": _stream_content(stdin_text, images)}}) + "\n"

        try:
            proc = subprocess.run(
                cmd, input=stdin_text, capture_output=True, text=True,
                timeout=timeout or DEFAULT_TIMEOUT, cwd=_neutral_cwd(),
                env={**os.environ, **CHILD_ENV})
        except subprocess.TimeoutExpired:
            return None, _fail("timeout_error", "claude -p timed out",
                               int((time.time() - start) * 1000))
        except OSError as exc:
            return None, _fail("connection_error", str(exc),
                               int((time.time() - start) * 1000))

        try:
            data = _final_result(proc.stdout) if images else json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            detail = (proc.stderr or proc.stdout or "empty output").strip()[:500]
            return None, _fail(_classify_error(detail), detail,
                               int((time.time() - start) * 1000))

        if data.get("is_error") or proc.returncode != 0:
            detail = str(data.get("result") or proc.stderr or "claude -p failed")[:500]
            error_type = ("rate_limit_error" if data.get("api_error_status") == 429
                          else _classify_error(detail))
            return None, _fail(error_type, detail, int((time.time() - start) * 1000))
        return data, None

    run_attempts = 2  # one plain attempt + one corrective retry on a wrong channel
    data: Optional[Dict[str, Any]] = None
    failure: Optional[Dict[str, Any]] = None
    for attempt in range(run_attempts):
        attempt_system = system_prompt if attempt == 0 else (
            f"{system_prompt}\n\n{_CORRECTIVE_PROMPT}")
        data, failure = _invoke(attempt_system)
        if failure is not None:
            return failure
        misuse = _native_tool_misuse(data.get("result") or "", tools) if tools else None
        if not misuse:
            break
        if attempt + 1 < run_attempts:
            # The reply tried the disabled native channel (or claimed an offered
            # tool is missing), so nothing actually ran. Retry once with an
            # explicit instruction to use the structured channel.
            _logger.warning(
                "claude-cli wrong-channel tool attempt (%s) — retrying with a "
                "corrective instruction", misuse)
            continue
        _logger.warning(
            "claude-cli wrong-channel tool attempt (%s) survived the corrective "
            "retry — stripping the fake markup from the visible reply", misuse)

    if data is None:  # pragma: no cover - defensive, the loop above always sets it
        return _fail("llm_error", "claude -p produced no result",
                     int((time.time() - start) * 1000))

    duration_ms = int((time.time() - start) * 1000)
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
        known.discard(None)
        for call in structured.get("tool_calls") or []:
            # The names come back from a model: accept case variants and the
            # common Claude Code aliases instead of silently dropping the call,
            # which would end the turn with the action never executed.
            resolved = _resolve_tool_name(call.get("name", ""), known)
            if not resolved:
                _logger.warning("claude-cli dropped tool call with unknown name %r",
                                call.get("name"))
                continue
            if resolved != call.get("name"):
                _logger.info("claude-cli resolved tool name %r -> %r",
                             call.get("name"), resolved)
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": resolved,
                    "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                },
            })

    # Pseudo-native markup left in the text would show a tool call (and its
    # invented result) that never ran. Keep it out of the visible answer.
    if not tool_calls and _NATIVE_MARKUP_RE.search(text or ""):
        _logger.warning("claude-cli stripped pseudo-native tool markup from reply text")
        text = _strip_native_markup(text)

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
