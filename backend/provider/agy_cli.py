"""Google Antigravity access through the official ``agy`` CLI.

Evonic never reads or stores the Google login: the user signs in with ``agy`` and
Evonic only spawns it in print mode. The CLI runs here as a plain LLM, like the
Claude Code CLI provider. This matters because ``agy -p`` runs shell commands and
writes files on the host *by default*, even without
``--dangerously-skip-permissions``. Two layers stop that:

* a throwaway custom agent whose tool list is empty (``finish`` only when
  structured output is needed), and
* session-only ``permissions.deny`` rules passed through ``--settings``.

Pictures are the one exception. ``agy`` takes only text as input and sees an
image through its ``view_file`` tool, so a call that carries pictures gets that
tool, confined three ways: a ``PreToolUse`` hook that allows only the picture
folder, deny rules on the places secrets live (``agy`` hooks fail open), and a
check that discards the reply if anything else was read.

Evonic's own tools are emulated through ``--json-schema``, so the agent loop,
workplaces and safety checks in Evonic stay in charge of every action.
"""

import base64
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from backend.provider.claude_cli import (
    MAX_IMAGES,
    _IMAGE_MARKER,
    _classify_error,
    _content_text,
    _format_transcript,
    _resolve_tool_name,
    resolve_effort,
)

_logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 300
STATUS_TTL = 30
AGENT_PREFIX = "evonic-llm"

_BASE_DENY = ["command(*)", "write_file(*)", "read_url(*)", "mcp(*)"]
_DENY_SETTINGS = json.dumps({"permissions": {"deny": _BASE_DENY + ["read_file(*)"]}})

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# ``read_file`` deny rules are literal path prefixes (regex rules are ignored),
# so a call with pictures names the places that must stay closed.
_PROTECTED_ROOTS = (
    "~", _PROJECT_ROOT, "/Users", "/home", "/root", "/etc", "/private/etc",
    "/Volumes", "/proc", "/sys", "/opt", "/srv", "/var/lib", "/var/log", "/var/www",
)
_READ_TOOLS = ("read_file", "view_file")

# Runs before every native tool call of a picture request.
_GATE_SCRIPT = """import json, os, sys
call = json.load(sys.stdin).get("toolCall") or {}
path = str((call.get("args") or {}).get("Path") or (call.get("args") or {}).get("AbsolutePath") or "")
allowed = call.get("name") == "finish" or (
    call.get("name") in ("read_file", "view_file") and os.path.isabs(path)
    and os.path.realpath(path).startswith(sys.argv[1] + os.sep))
print(json.dumps({"decision": "allow" if allowed else "deny",
                  "reason": "Evonic only allows viewing the attached pictures."}))
"""

_PICTURE_INSTRUCTIONS = (
    "\n\n# Attached pictures\n"
    "You also have one native file viewer, `read_file`. Call it natively on an "
    "attached picture's path to see the picture before you answer about it. The "
    "native viewer opens those paths only: any other path is refused, so for other "
    "files use the tools listed above through `finish`. Do not quote the picture "
    "paths to the user."
)

# ``arguments`` travels as a JSON string: a free-form object has no declared
# properties, which Gemini structured output cannot be relied on to fill.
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
                    "arguments_json": {"type": "string"},
                },
                "required": ["name", "arguments_json"],
            },
        },
    },
    "required": ["text"],
}

_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
_BRAIN_DIR = os.path.join("~", ".gemini", "antigravity-cli", "brain")
_CONVERSATION_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")

_status_lock = threading.Lock()
_status_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def agy_binary() -> Optional[str]:
    return shutil.which("agy")


def _run_query(args: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        [agy_binary(), *args], capture_output=True, text=True, timeout=timeout,
        stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())


def get_status(force: bool = False) -> Dict[str, Any]:
    """Return ``{installed, logged_in, version, error}`` (cached)."""
    with _status_lock:
        cached = _status_cache["value"]
        if cached is not None and not force and time.time() - _status_cache["at"] < STATUS_TTL:
            return cached

    status: Dict[str, Any] = {
        "installed": bool(agy_binary()), "logged_in": False, "version": "", "error": "",
    }
    if not status["installed"]:
        status["error"] = "Antigravity CLI not found. Install it, then run `agy` to sign in."
    else:
        try:
            status["version"] = _run_query(["--version"], timeout=10).stdout.strip()
            # There is no ``auth status`` command; the quota query needs a login.
            usage = _run_query(["usage", "--output-format", "json"])
            data = json.loads(usage.stdout or "{}")
            status["logged_in"] = usage.returncode == 0 and data.get("status") == "SUCCESS"
            if not status["logged_in"]:
                status["error"] = (data.get("error")
                                   or "Not logged in. Run `agy` in a terminal and sign in.")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, AttributeError) as exc:
            status["error"] = f"Could not query Antigravity CLI: {exc}"

    with _status_lock:
        _status_cache.update(at=time.time(), value=status)
    return status


def list_models() -> List[Dict[str, str]]:
    """Models from ``agy models``, with the effort suffix folded away.

    ``agy`` lists one entry per effort level (``gemini-x-low``, ``gemini-x-high``).
    Evonic picks the level from the model's thinking budget instead.
    """
    if not agy_binary():
        return []
    try:
        output = _run_query(["models"]).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    models: Dict[str, str] = {}
    for line in output.splitlines():
        model_id, sep, name = line.partition("\t")
        if not sep:
            continue
        base = _EFFORT_SUFFIX.sub("", model_id.strip())
        models.setdefault(base, re.sub(r"\s*\([^)]*\)$", "", name.strip()))
    return [{"id": model_id, "name": name} for model_id, name in models.items()]


def _tool_instructions(tools: List[Dict[str, Any]], tool_choice: Optional[str]) -> str:
    specs = [{
        "name": t.get("function", {}).get("name", ""),
        "description": t.get("function", {}).get("description", ""),
        "parameters": t.get("function", {}).get("parameters", {}),
    } for t in tools]
    rule = (f"You MUST call the tool `{tool_choice}` in this reply."
            if tool_choice else
            "Call tools only when they are needed; otherwise leave tool_calls empty.")
    return (
        "\n\n# Tools\n"
        "Your only native tool is `finish`. Deliver EVERY reply, including a plain "
        "chat answer, by calling `finish` right away; text written outside it is "
        "discarded and costs a second round. The tools listed below are NOT native "
        "tools: calling one natively fails with 'unknown tool'. Request them inside "
        "the `finish` payload instead: `text` (what you say to the user, may be empty "
        "when calling tools) and `tool_calls`, a list of {name, arguments_json}, where "
        "`arguments_json` is the JSON-encoded arguments object following that tool's "
        "schema. Evonic executes every entry and the conversation continues with "
        "[tool_result] entries. Every tool below is available in every turn; never "
        "claim one is unavailable and never invent a tool result.\n\n"
        f"{rule}\n\n{json.dumps(specs, ensure_ascii=False)}")


def _write_agent(workdir: str, name: str, system_prompt: str, tools: List[str]) -> None:
    """The agent file body is the only way to set a system prompt."""
    folder = os.path.join(workdir, ".agents", "agents")
    os.makedirs(folder)
    with open(os.path.join(folder, f"{name}.md"), "w", encoding="utf-8") as handle:
        handle.write(
            f"---\nname: {name}\ndescription: Evonic LLM bridge\n"
            f"mainAgent: true\nsubagent: false\ntools: [{', '.join(tools)}]\n---\n"
            f"{system_prompt}\n")


def _protected_roots() -> List[str]:
    roots = []
    for root in _PROTECTED_ROOTS:
        expanded = os.path.expanduser(root)
        roots += [expanded, os.path.realpath(expanded)]
    return [r for r in dict.fromkeys(roots) if r != os.sep]


def _write_pictures(workdir: str, transcript: str, images: List[Dict[str, Any]]):
    """Save the newest pictures and point the transcript at them.

    Returns ``(transcript, picture_dir)``. ``picture_dir`` is empty when no
    picture can be shown safely, for instance when the temp folder sits inside a
    protected root and so could not be read without opening that root.
    """
    folder = os.path.join(os.path.realpath(workdir), "images")
    safe = not any(folder.startswith(root + os.sep) for root in _protected_roots())
    paths: Dict[int, str] = {}
    for number, block in enumerate(images, start=1):
        source = block.get("source") or {}
        if not safe or number <= len(images) - MAX_IMAGES or source.get("type") != "base64":
            continue
        try:
            raw = base64.b64decode(source.get("data", ""))
        except (ValueError, TypeError):
            continue
        extension = re.sub(r"\W", "", str(source.get("media_type", "")).split("/")[-1]) or "png"
        os.makedirs(folder, exist_ok=True)
        paths[number] = os.path.join(folder, f"picture-{number}.{extension}")
        with open(paths[number], "wb") as handle:
            handle.write(raw)

    def describe(match):
        number = int(match.group(1))
        if number in paths:
            return f"[image {number}: open natively with read_file {paths[number]}]"
        return f"[image {number}: not attached]"

    return _IMAGE_MARKER.sub(describe, transcript), folder if paths else ""


def _write_gate(workdir: str, script: str, argument: str) -> None:
    """Install ``script`` as the ``PreToolUse`` hook for every native tool."""
    gate = os.path.join(os.path.realpath(workdir), "gate.py")
    with open(gate, "w", encoding="utf-8") as handle:
        handle.write(script)
    command = " ".join(shlex.quote(part) for part in (sys.executable, "-I", gate, argument))
    with open(os.path.join(workdir, ".agents", "hooks.json"), "w", encoding="utf-8") as handle:
        json.dump({"evonic-gate": {"PreToolUse": [
            {"matcher": "*", "hooks": [{"command": command, "timeout": 30}]}]}}, handle)


def _escaped_reads(stdout: str, picture_dir: str) -> List[str]:
    """Native tools that succeeded and should not have."""
    escaped = []
    for line in (stdout or "").splitlines():
        try:
            step = json.loads(line).get("step_update") or {}
        except (json.JSONDecodeError, AttributeError):
            continue
        info = step.get("tool_info") or {}
        name = info.get("name", "")
        # ``manage_task`` is always declared and can only look at existing tasks.
        if step.get("state") != "DONE" or not info or name == "manage_task":
            continue
        path = str((info.get("parameters") or {}).get("Path") or "")
        if (picture_dir and name in _READ_TOOLS and os.path.isabs(path)
                and os.path.realpath(path).startswith(picture_dir + os.sep)):
            continue
        escaped.append(f"{name} {path}".strip())
    return escaped


def _parse_events(stdout: str):
    """Split stream-json output into ``(result, native_calls, plain_answer)``.

    ``plain_answer`` is text the model wrote before ``agy`` forced it to call
    ``finish``. The forced reply is often a bare acknowledgement of that nudge
    ("Understood. Ready for your next instruction."), so the earlier text is the
    real answer. It is empty when nothing was forced.

    ``native_calls`` are attempts to call a tool natively that failed as unknown:
    the model picked the wrong channel, but the intent and arguments are intact.
    """
    result: Optional[Dict[str, Any]] = None
    native_calls: List[Dict[str, Any]] = []
    written: Dict[Any, str] = {}  # step_index -> text, in order of appearance
    plain_answer: Optional[str] = None
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("event") == "result":
            result = event.get("result") or {}
        elif event.get("event") == "step_update":
            step = event.get("step_update") or {}
            if step.get("step_type") == "agent_response":
                index = step.get("step_index")
                written[index] = written.get(index, "") + (step.get("text_delta") or "")
            elif (step.get("step_type") == "user_input" and step.get("step_index")
                    and plain_answer is None):
                # A "user" step after the first one is agy's own nudge.
                plain_answer = list(written.values())[-1].strip() if written else None
            info = step.get("tool_info") or {}
            error = (info.get("error") or {}).get("message", "")
            if "unknown tool" in error:
                native_calls.append({"name": info.get("name", ""),
                                     "arguments": info.get("parameters") or {}})
    if plain_answer and plain_answer.startswith("{"):
        plain_answer = None
    return result, native_calls, plain_answer or ""


def _forget_conversation(conversation_id: str) -> None:
    """Delete what ``agy`` saved for this one-shot call."""
    if not _CONVERSATION_ID.match(conversation_id or ""):
        return

    def _clean():
        # ``conversations clean`` leaves this folder behind, with the full
        # transcript and any generated files in it.
        shutil.rmtree(os.path.join(os.path.expanduser(_BRAIN_DIR), conversation_id),
                      ignore_errors=True)
        try:
            _run_query(["conversations", "clean", "--yes", conversation_id])
        except (OSError, subprocess.TimeoutExpired) as exc:
            _logger.debug("agy conversation cleanup failed: %s", exc)

    threading.Thread(target=_clean, daemon=True).start()


def _fail(error_type: str, detail: str, start: float) -> Dict[str, Any]:
    return {"success": False, "error_type": error_type, "error": detail,
            "duration_ms": int((time.time() - start) * 1000)}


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
    binary = agy_binary()
    if not binary:
        return _fail("connection_error", get_status()["error"], start)

    system_parts = [_content_text(m.get("content")) for m in messages if m.get("role") == "system"]
    system_prompt = "\n\n".join(p for p in system_parts if p) or "You are a helpful assistant."
    if tools:
        system_prompt += _tool_instructions(tools, tool_choice)
    images: List[Dict[str, Any]] = []
    transcript = _format_transcript(
        [m for m in messages if m.get("role") != "system"], images)

    # Unique per call, so concurrent turns can never pick up each other's prompt.
    agent = f"{AGENT_PREFIX}-{uuid.uuid4().hex[:8]}"
    cmd = [
        binary, "--agent", agent, "--model", model,
        "--input-format", "stream-json", "--output-format", "stream-json",
        "--disable-slash-commands",
    ]
    if not _EFFORT_SUFFIX.search(model):
        effort = resolve_effort(thinking, thinking_budget)
        cmd += ["--effort", "xhigh" if effort == "max" else effort]
    if tools:
        cmd += ["--json-schema", json.dumps(_OUTPUT_SCHEMA)]

    # A fresh empty directory per call: concurrent turns carry different system
    # prompts, and no project rules may leak in.
    with tempfile.TemporaryDirectory(prefix="evonic-agy-cli-") as workdir:
        transcript, picture_dir = _write_pictures(workdir, transcript, images)
        native = ["view_file"] if picture_dir else []
        _write_agent(workdir, agent,
                     system_prompt + (_PICTURE_INSTRUCTIONS if picture_dir else ""),
                     native + (["finish"] if tools else []))
        if picture_dir:
            _write_gate(workdir, _GATE_SCRIPT, picture_dir)
            deny = _BASE_DENY + [f"read_file({root})" for root in _protected_roots()]
            cmd += ["--settings", json.dumps({"permissions": {"deny": deny}})]
        else:
            cmd += ["--settings", _DENY_SETTINGS]
        stdin_text = json.dumps({"event": "user", "message": {
            "content": transcript or "[user]\n(empty)"}}) + "\n"
        try:
            proc = subprocess.run(
                cmd, input=stdin_text, capture_output=True, text=True,
                timeout=timeout or DEFAULT_TIMEOUT, cwd=workdir)
        except subprocess.TimeoutExpired:
            return _fail("timeout_error", "agy timed out", start)
        except OSError as exc:
            return _fail("connection_error", str(exc), start)

    data, native_calls, plain_answer = _parse_events(proc.stdout)
    if data is None:
        detail = (proc.stderr or proc.stdout or "empty output").strip()[:500]
        return _fail(_classify_error(detail), detail, start)
    _forget_conversation(data.get("conversation_id", ""))
    escaped = _escaped_reads(proc.stdout, picture_dir)
    if escaped:
        _logger.error("agy-cli discarded a reply, blocked tools ran: %s", escaped)
        return _fail("llm_error", "agy ran a tool that Evonic blocks; reply discarded", start)
    if data.get("status") != "SUCCESS" or proc.returncode != 0:
        detail = str(data.get("error") or proc.stderr or "agy failed")[:500]
        low = detail.lower()
        error_type = ("rate_limit_error" if "quota" in low or "resource_exhausted" in low
                      else _classify_error(detail))
        return _fail(error_type, detail, start)

    text = (data.get("response") or "").strip()
    tool_calls: List[Dict[str, Any]] = []
    if tools:
        structured = data.get("structured_output")
        if not isinstance(structured, dict):
            try:
                structured = json.loads(text)
            except json.JSONDecodeError:
                structured = None
        if not isinstance(structured, dict):
            structured = {"text": text}
        text = structured.get("text") or ""

        known = {t.get("function", {}).get("name") for t in tools}
        known.discard(None)
        requested = []
        for call in structured.get("tool_calls") or []:
            try:
                arguments = json.loads(call.get("arguments_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                arguments = None
            if not isinstance(arguments, dict):
                _logger.warning("agy-cli dropped %r: arguments are not a JSON object",
                                call.get("name"))
                continue
            requested.append({"name": call.get("name", ""), "arguments": arguments})
        # Exact names only: an agy tool name would carry agy's argument names.
        salvaged = [c for c in native_calls if c["name"] in known]
        if not requested and salvaged:
            # The reply only complains that the native call failed. Run the call
            # through Evonic and drop the complaint.
            requested, text = salvaged, ""
        elif not requested and plain_answer:
            text = plain_answer

        for call in requested:
            resolved = _resolve_tool_name(call["name"], known)
            if not resolved:
                _logger.warning("agy-cli dropped tool call with unknown name %r", call["name"])
                continue
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": resolved,
                             "arguments": json.dumps(call["arguments"], ensure_ascii=False)},
            })

    # ``input_tokens`` excludes cache reads; ``output_tokens`` includes thinking.
    usage = data.get("usage") or {}
    cached = usage.get("cache_read_tokens", 0) or 0
    prompt_tokens = (usage.get("input_tokens", 0) or 0) + cached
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
                "prompt_tokens_details": (
                    {"cached_tokens": cached} if usage.get("cache_read_tokens") is not None else {}),
            },
        },
        "duration_ms": int((time.time() - start) * 1000),
    }
