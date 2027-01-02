"""LLM client module for OpenAI-compatible API interactions.

Provides the LLMClient class for chat completions, thinking tag handling,
and response parsing. Supports multiple model backends and formats
including standard XML thinking tags, Gemma 4, and Qwen formats.

"""

import contextvars
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

import config
from backend.normalizer import normalize_llm_text
from evaluator.api_logger import log_api_call
from evaluator.gemma4_parser import is_gemma4_format, strip_gemma4_thinking

_logger = logging.getLogger(__name__)

# Read timeout (seconds between bytes, not total) when a model sets none, so a
# stalled provider cannot hang an agent thread forever.
DEFAULT_READ_TIMEOUT = 900

# A thinking model spends max_tokens on chain-of-thought before it answers, so the
# request budget is doubled when no thinking_budget is set. The doubled value is
# capped (never below the configured base): doubling an already large base (e.g.
# 64k -> 128k) let a runaway reasoner burn ~40 minutes in one call.
THINKING_MAX_EFFECTIVE_OUTPUT = int(os.environ.get("EVONIC_THINKING_MAX_EFFECTIVE_OUTPUT", "32768"))
# Abort a stream that has produced this many (estimated) reasoning tokens and
# still no answer/tool call; reported as generation_timeout. 0 disables.
REASONING_ONLY_ABORT_TOKENS = int(os.environ.get("EVONIC_REASONING_ONLY_ABORT_TOKENS", "24000"))


def effective_output_tokens(max_tokens, thinking, enable_thinking, thinking_budget):
    """The ``max_tokens`` actually sent to the provider for a call.

    Single source of truth shared with the request budget planner so the output
    reserve it subtracts matches the request. ``None`` passes through (the client
    then falls back to the model's configured value).
    """
    if max_tokens is None:
        return None
    if thinking and enable_thinking and not thinking_budget:
        return max(max_tokens, min(max_tokens * 2, THINKING_MAX_EFFECTIVE_OUTPUT))
    return max_tokens

# ── Centralized error formatting ──────────────────────────────────────────────

_LLM_ERROR_MESSAGES = {
    "api_error": "The LLM API is temporarily unavailable.",
    "request_shape_error": (
        "The model rejected the request as malformed for tool calling. "
        "This is a deterministic request-shape problem, not a temporary outage."
    ),
    "rate_limit_error": "API rate limit exceeded. Please wait and try again.",
    "auth_error": "API authentication failed. Check your API key.",
    "timeout_error": "Request timed out. The service may be slow or unavailable.",
    "request_timeout": "Request timed out. The service may be slow or unavailable.",
    "connection_error": "Cannot connect to the LLM server.",
    "context_length_error": "Conversation too long. Start a new session.",
    "generation_timeout": "The AI ran out of tokens before finishing. Try a shorter conversation.",
    "tool_call_json_error": "The AI generated an invalid tool call. Retrying with a correction.",
    "provider_error": "The LLM provider is experiencing issues. Please try again shortly.",
    "llm_error": "The LLM returned an error. Please try again.",
    "unknown_error": "An unexpected error occurred with the LLM service.",
    "parse_error": "The LLM provider returned an invalid response. Check the provider configuration.",
}


def _normalize_system_messages(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return a provider-safe message snapshot with system instructions first.

    Strict chat templates, including Qwen templates used by llama.cpp, reject
    any system-role message after the conversation begins. Consolidate every
    system message at index 0 while preserving the exact order and fields of
    all non-system messages. Caller-owned dictionaries and the input list are
    never mutated.
    """
    copied_messages = [message.copy() for message in messages]
    system_messages = [
        message for message in copied_messages
        if message.get("role") == "system"
    ]
    if not system_messages:
        return copied_messages

    non_system_messages = [
        message for message in copied_messages
        if message.get("role") != "system"
    ]
    merged_system = system_messages[0].copy()
    if len(system_messages) > 1:
        def _content_text(content: Any) -> str:
            if isinstance(content, str):
                return content
            if content is None:
                return ""
            return json.dumps(
                content,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )

        merged_system["content"] = "\n\n".join(
            _content_text(message.get("content", ""))
            for message in system_messages
        )

    return [merged_system, *non_system_messages]


def _format_llm_error(error_type: str, context: Optional[Dict[str, Any]] = None) -> str:
    """Format an LLM error type into a user-friendly message.

    Args:
        error_type: Internal error classification (e.g. 'api_error', 'timeout').
        context: Optional dict for appending non-sensitive context (e.g. session_id).

    Returns:
        User-friendly error string — never exposes API keys or raw API responses.
    """
    user_msg = _LLM_ERROR_MESSAGES.get(error_type, _LLM_ERROR_MESSAGES["unknown_error"])
    if context:
        if context.get("session_id"):
            user_msg += f" (Session: {context['session_id']})"
    return user_msg


# ── Request-shape failures (deterministic, not an outage) ─────────────────────
# A 400/422 whose body says the *request itself* is malformed (bad role, bad
# schema, a missing provider-required field such as Google's ``thought_signature``
# on replayed functionCall parts) is not transient: replaying the identical
# request regenerates the identical rejection, and the conversation shape stays
# broken on the next turn too. Retrying wastes a round trip and silently
# degrading to a fallback hides the real defect (Kanban #933).
_REQUEST_SHAPE_STATUS_CODES = frozenset((400, 422))

# Markers are matched case-insensitively against the raw error body. Keep them
# specific to *request validation* wording: a 400 that merely carries an HTTP
# status but describes auth/quota/model availability must stay ``api_error``.
_REQUEST_SHAPE_MARKERS = (
    "thought_signature",
    "functioncall",
    "invalid_request_error",
    "invalid request",
    "invalid role",
    "unsupported role",
    "invalid schema",
    "schema validation",
    "missing required parameter",
    "invalid value for",
    "request contains an invalid argument",
)


def is_context_overflow(detail: str) -> bool:
    """Recognize a rejected input, not a transient error mentioning context."""
    text = detail.lower().replace("_", " ")
    return bool(re.search(
        r"\b(?:exceed(?:s|ed)? (?:the )?(?:model's )?(?:available |maximum )?context"
        r"|maximum context length (?:is|of) \d+"
        r"|context (?:length|size|window)(?: limit)?(?: is| has been)? (?:exceeded|too (?:long|large)|overflow))\b",
        text,
    ))


def is_request_shape_error(status_code: int, body_text: Optional[str]) -> bool:
    """True when a non-200 response describes a malformed request, not an outage.

    Args:
        status_code: HTTP status returned by the provider.
        body_text: Raw response body (or its leading portion).

    Returns:
        ``True`` for a 400/422 whose body names a request-shape violation.
    """
    if status_code not in _REQUEST_SHAPE_STATUS_CODES:
        return False
    text = (body_text or "").lower()
    return any(marker in text for marker in _REQUEST_SHAPE_MARKERS)


def _parse_sse_error_frame(raw_text: str) -> Optional[Dict[str, str]]:
    """Extract the error type/message from an SSE ``event: error`` frame.

    Some OpenAI-compatible gateways (e.g. cavoti) return transient failures as
    Server-Sent-Events even for non-streaming requests (``"stream": false``)::

        event: error
        data: {"error": {"type": "service_unavailable",
                         "message": "Service temporarily unavailable, please retry later"}}

    Returns ``{"type": ..., "message": ...}`` when the body is an SSE error
    frame, otherwise ``None``.
    """
    if not raw_text or "event:" not in raw_text or "data:" not in raw_text:
        return None
    event_name = None
    data_chunks = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("event:"):
            event_name = stripped[len("event:"):].strip()
        elif stripped.startswith("data:"):
            data_chunks.append(stripped[len("data:"):].strip())
    if event_name != "error" or not data_chunks:
        return None
    try:
        payload = json.loads("\n".join(data_chunks))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    error_obj = payload.get("error", payload)
    if isinstance(error_obj, dict):
        return {
            "type": str(error_obj.get("type", "")),
            "message": str(error_obj.get("message", "")),
        }
    return {"type": "", "message": str(error_obj)}


def _split_trailing_think_close(text: str) -> Tuple[str, Optional[str]]:
    """Split text on </think> or </thinking> marker — returns (actual_thinking, trailing_final_response).

    Some backends accidentally include </think> and the final response inside
    the reasoning_content field. This extracts the trailing response.
    Returns (original_text, None) if no close tag found or nothing follows it.
    """
    if not text:
        return text, None
    close_tag = None
    if "</thinking>" in text:
        close_tag = "</thinking>"
    elif "</think>" in text:
        close_tag = "</think>"
    else:
        return text, None
    parts = text.split(close_tag, 1)
    actual = parts[0].strip()
    trailing = parts[1].strip() if len(parts) > 1 else ""
    return actual or text, trailing or None


def strip_thinking_tags(content: str) -> Tuple[str, Optional[str]]:
    """
    Strip thinking tags from content with auto-format detection.

    Supports:
    - Standard: <think>...</think> or <thinking>...</thinking>
    - Gemma 4: <|channel>thought...<channel|>

    Returns:
        Tuple of (cleaned_content, thinking_content)
    """
    if not content:
        return content, None

    if is_gemma4_format(content):
        return strip_gemma4_thinking(content)

    thinking_pattern = r"<(?:think|thinking)>(.*?)</(?:think|thinking)>"
    thinking_matches = re.findall(thinking_pattern, content, re.DOTALL)
    cleaned = re.sub(thinking_pattern, "", content, flags=re.DOTALL).strip()
    thinking_content = "\n".join(thinking_matches) if thinking_matches else None

    # Gemma4-12B tokenizer produces "** text**" (space after opening **)
    # for certain tokens, breaking markdown bold rendering.
    # Collapse the space: "** text**" → "**text**"
    _fix_bold = lambda s: re.sub(r'(^|\s)\*\* ', r'\1**', s) if s else s
    cleaned = _fix_bold(cleaned)

    # Edge case: model put the final response inside <think>/<thinking> tags, leaving cleaned empty.
    # Check if thinking_content itself has an embedded </think>/</thinking> that signals end-of-thinking.
    if not cleaned and thinking_content:
        actual_thinking, embedded_final = _split_trailing_think_close(thinking_content)
        if embedded_final:
            return _fix_bold(embedded_final), actual_thinking

    # Fallback: handle missing opening <think>/<thinking> tag (common with vLLM)
    if not thinking_content and ("</think>" in content or "</thinking>" in content):
        close_tag = "</thinking>" if "</thinking>" in content else "</think>"
        parts = content.split(close_tag, 1)
        thinking_text = parts[0].strip()
        cleaned_text = parts[1].strip() if len(parts) > 1 else ""
        if thinking_text:
            return _fix_bold(cleaned_text) or "", thinking_text
        return _fix_bold(cleaned_text) or content.replace(close_tag, "").strip(), None

    return cleaned, thinking_content


_VIDEO_OMITTED_NOTE = (
    "[Video omitted: inline video input is not supported. "
    "If it was saved as an attachment, use the `describe_video` tool on its path.]"
)


def _strip_video_parts(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Replace inline ``video_url`` parts with a text note.

    No configured model accepts inline video, and providers reject the whole
    request (HTTP 422) on an unknown content part. History rebuilds can still
    carry ``video_url`` from older messages, so this is the single guard.
    Returns ``messages`` itself when nothing needs changing.
    """
    def _has_video(msg: Dict[str, Any]) -> bool:
        content = msg.get("content")
        return isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "video_url" for p in content)

    if not any(_has_video(m) for m in messages):
        return messages
    return [
        {**m, "content": [
            {"type": "text", "text": _VIDEO_OMITTED_NOTE}
            if isinstance(p, dict) and p.get("type") == "video_url" else p
            for p in m["content"]]}
        if _has_video(m) else m
        for m in messages
    ]


def _convert_multimodal_to_claude(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert OpenAI-style multimodal content blocks to Anthropic format.

    Handles image_url, input_audio, and video_url content types.
    """
    result = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        new_parts = []
        for part in content:
            if not isinstance(part, dict):
                new_parts.append(part)
                continue
            ptype = part.get("type")
            if ptype == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if url.startswith("data:"):
                    try:
                        header, b64data = url.split(",", 1)
                        media_type = header.split(":")[1].split(";")[0]
                    except (ValueError, IndexError):
                        media_type, b64data = "image/jpeg", url
                    new_parts.append({
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": b64data},
                    })
                else:
                    new_parts.append({
                        "type": "image",
                        "source": {"type": "url", "url": url},
                    })
            elif ptype == "input_audio":
                # Convert to Claude audio format if supported; otherwise pass through
                audio_info = part.get("input_audio") or {}
                b64data = audio_info.get("data", "")
                fmt = audio_info.get("format", "wav")
                # Map format to MIME type for Claude
                fmt_to_mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "ogg": "audio/ogg",
                               "mpeg": "audio/mpeg", "webm": "audio/webm"}
                media_type = fmt_to_mime.get(fmt, f"audio/{fmt}")
                new_parts.append({
                    "type": "audio",
                    "source": {"type": "base64", "media_type": media_type, "data": b64data},
                })
            elif ptype == "video_url":
                # Convert video data URL to Claude format; pass through external URLs
                url = (part.get("video_url") or {}).get("url", "")
                if url.startswith("data:"):
                    try:
                        header, b64data = url.split(",", 1)
                        media_type = header.split(":")[1].split(";")[0]
                    except (ValueError, IndexError):
                        media_type, b64data = "video/mp4", url
                    new_parts.append({
                        "type": "video",
                        "source": {"type": "base64", "media_type": media_type, "data": b64data},
                    })
                else:
                    new_parts.append({
                        "type": "video",
                        "source": {"type": "url", "url": url},
                    })
            else:
                new_parts.append(part)
        result.append({**msg, "content": new_parts})
    return result


# Set by the agent loop (inside the worker thread running the call) so a /stop
# can sever a streaming request instead of letting the provider keep generating.
llm_cancel_event: "contextvars.ContextVar[Optional[threading.Event]]" = contextvars.ContextVar(
    "llm_cancel_event", default=None)


def _abort_stream_on_cancel(response: Any, cancel_event: threading.Event,
                            finished: threading.Event) -> None:
    """Block until cancelled or ``finished``; on cancel, drop the connection.

    ``response.close()`` alone does not wake a thread blocked in ``recv``, so the
    underlying socket is shut down first (best effort across urllib3 versions).
    """
    while not finished.is_set():
        if cancel_event.wait(0.1):
            if finished.is_set():
                return
            raw = getattr(response, "raw", None)
            for path in (("_connection", "sock"), ("_fp", "fp", "raw", "_sock")):
                try:
                    obj = raw
                    for attr in path:
                        obj = getattr(obj, attr)
                    obj.shutdown(socket.SHUT_RDWR)
                    break
                except Exception:
                    continue
            try:
                response.close()
            except Exception:
                pass
            return


def _iter_sse_lines(response: Any):
    """Yield raw lines from a streamed response as soon as they arrive.

    ``response.iter_lines()`` reads 512-byte blocks, so on servers that do not use
    chunked transfer encoding every small SSE event is held back until the block
    fills (or the stream ends) and the "live" text arrives all at once.  This reads
    whatever bytes are available (``read1``) and splits lines itself.  Test doubles
    without a real ``raw`` fall back to ``iter_lines()``.
    """
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    if read1 is None:
        yield from response.iter_lines()
        return
    try:
        raw.decode_content = True
    except Exception:
        pass
    buf = b""
    while True:
        chunk = read1(8192)
        if not chunk:
            break
        buf += chunk
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line, buf = buf[:nl], buf[nl + 1:]
            yield line.rstrip(b"\r")
    if buf:
        yield buf.rstrip(b"\r")


# ── Provider extension fields on tool calls ──────────────────────────────────
# A tool call returned by a provider is not always just {id, type, function}.
# Thinking models attach provider-specific top-level keys — Google/Gemini sends
# ``extra_content.google.thought_signature`` — and those fields MUST be replayed
# verbatim: Gemini rejects the follow-up request with HTTP 400 ("Function call is
# missing a thought_signature in functionCall parts") when the history ends with
# a tool result whose functionCall lost its signature (Kanban #932).
#
# Keys are wire-level field names; nothing is hardcoded to one provider beyond
# the ownership map, so a new extension travels end to end without touching the
# parser.
_TOOL_CALL_CORE_KEYS = frozenset(("index", "id", "type", "function"))

# Extension key -> provider family that produced (and can validate) it. An
# extension with no registered owner is preserved: it cannot be attributed, and
# dropping it would break the provider that emitted it.
TOOL_CALL_EXTENSION_OWNERS = {
    "extra_content": "google",
}


def provider_family(provider: Optional[str] = None,
                    model_name: Optional[str] = None) -> str:
    """Coarse provider family used to decide tool-call extension ownership.

    Derived from the model name first because a router (OpenRouter, custom
    gateways) may front a Gemini model behind a non-Google provider id; the
    model is what actually emits and validates the signature.
    """
    name = (model_name or "").lower()
    if "gemini" in name or "gemma" in name:
        return "google"
    prov = (provider or "").lower()
    if "gemini" in prov or prov in ("google", "google-gemini", "googleai"):
        return "google"
    return prov or "unknown"


def _merge_extension_value(current: Any, incoming: Any) -> Any:
    """Merge one streamed extension value into the value assembled so far.

    Streaming may split a value across deltas (dicts piecewise, strings as
    fragments), and some servers repeat the complete value in later frames.
    Dicts merge recursively, lists concatenate, strings append unless the
    incoming frame is identical (a resend) or empty.
    """
    if current is None:
        return incoming
    if isinstance(current, dict) and isinstance(incoming, dict):
        merged = dict(current)
        for key, value in incoming.items():
            merged[key] = _merge_extension_value(merged.get(key), value)
        return merged
    if isinstance(current, list) and isinstance(incoming, list):
        return current + incoming
    if isinstance(current, str) and isinstance(incoming, str):
        if not incoming or incoming == current:
            return current
        return current + incoming
    return incoming


def _merge_tool_call_extensions(slot: Dict[str, Any],
                                delta_tool_call: Dict[str, Any]) -> None:
    """Carry every non-core tool-call key from a stream delta onto ``slot``."""
    for key, value in delta_tool_call.items():
        if key in _TOOL_CALL_CORE_KEYS or value is None:
            continue
        slot[key] = _merge_extension_value(slot.get(key), value)


def strip_foreign_tool_call_extensions(
    messages: List[Dict[str, Any]],
    owner: str,
) -> List[Dict[str, Any]]:
    """Drop tool-call extension fields the target provider does not own.

    ``owner`` is the provider family (or raw provider id) of the request target.
    A tool call tagged with a known-but-foreign extension (e.g. Google's
    ``extra_content`` replayed to llama.cpp or Cerebras) is rewritten without it,
    because strict OpenAI-compatible validators may reject the unknown field with
    HTTP 400 — which is the very fallback path this bug already triggers.
    Per-message ownership metadata (``tool_call_provider`` / ``provider``) wins
    over the target when present.

    Messages without extensions are returned unchanged (same objects), so the
    hot path allocates nothing in the common case.
    """
    target = provider_family(owner)
    result: List[Dict[str, Any]] = []
    for msg in messages:
        tool_calls = msg.get("tool_calls")
        if not tool_calls:
            result.append(msg)
            continue
        declared = msg.get("tool_call_provider") or msg.get("provider")
        msg_owner = provider_family(str(declared)) if declared else target
        dropped = []
        new_calls = []
        for call in tool_calls:
            if not isinstance(call, dict):
                new_calls.append(call)
                continue
            kept = {}
            for key, value in call.items():
                known_owner = TOOL_CALL_EXTENSION_OWNERS.get(key)
                if known_owner is not None and known_owner != msg_owner:
                    dropped.append(key)
                    continue
                kept[key] = value
            new_calls.append(kept)
        if not dropped:
            result.append(msg)
            continue
        _logger.debug(
            "Stripping foreign tool-call extension(s) %s for provider family %r",
            sorted(set(dropped)), target)
        cleaned = dict(msg)
        cleaned["tool_calls"] = new_calls
        result.append(cleaned)
    return result


def _consume_openai_stream(
    response: Any,
    on_delta: Optional[Callable[[str, str], None]] = None,
    reasoning_only_abort_tokens: int = 0,
) -> Dict[str, Any]:
    """Consume an OpenAI-compatible SSE chat-completion stream.

    Reassembles the deltas into ONE response dict shaped exactly like a
    non-streaming ``chat.completion`` (``choices[0].message`` with ``content``,
    ``reasoning_content`` and ``tool_calls``, ``finish_reason``, ``usage``), so
    everything downstream is unaware the request was streamed.

    ``on_delta(kind, text)`` is called as text arrives; ``kind`` is
    ``"thinking"`` for reasoning deltas (``reasoning_content`` / ``reasoning``).

    ``reasoning_only_abort_tokens`` (>0): once the reasoning alone reaches this many
    estimated tokens with no content and no tool call yet, stop reading, close the
    connection and report ``finish_reason="length"`` with empty content, which the
    caller already treats as ``generation_timeout`` (a runaway reasoner).

    A frame carrying an ``error`` object returns ``{"error": ...}`` (handled by
    the caller like a non-streaming error body).  A stream that ends without a
    ``finish_reason`` and without ``[DONE]`` is a dropped connection and raises
    ``requests.exceptions.ConnectionError`` so the caller's retry path applies.
    """
    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finish_reason = None
    usage = None
    model = None
    resp_id = None
    done = False
    reasoning_chars = 0

    for raw in _iter_sse_lines(response):
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if line.startswith(":"):          # SSE comment / keep-alive
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            break
        try:
            frame = json.loads(data)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(frame, dict):
            continue
        if frame.get("error"):
            return {"error": frame["error"]}
        model = frame.get("model") or model
        resp_id = frame.get("id") or resp_id
        if frame.get("usage"):
            usage = frame["usage"]
        choices = frame.get("choices") or []
        if not choices:
            continue
        choice = choices[0] or {}
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}

        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if reasoning:
            reasoning_parts.append(reasoning)
            reasoning_chars += len(reasoning)
            if on_delta:
                try:
                    on_delta("thinking", reasoning)
                except Exception:
                    pass
            if (reasoning_only_abort_tokens and not content_parts and not tool_calls
                    and reasoning_chars // 3 >= reasoning_only_abort_tokens):
                _logger.warning(
                    "Aborting stream: ~%d reasoning tokens and no answer yet (limit %d)",
                    reasoning_chars // 3, reasoning_only_abort_tokens)
                finish_reason = "length"
                try:
                    response.close()
                except Exception:
                    pass
                break
        text = delta.get("content")
        if text:
            content_parts.append(text)
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index")
            if idx is None:
                idx = len(tool_calls) if tc.get("id") else (max(tool_calls) if tool_calls else 0)
            slot = tool_calls.setdefault(idx, {
                "id": "", "type": "function", "function": {"name": "", "arguments": ""},
            })
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]
            # Provider extensions (e.g. Google's thought_signature) must be
            # replayed on the next request, so carry every unknown top-level key
            # across deltas instead of rebuilding the slot from scratch.
            _merge_tool_call_extensions(slot, tc)

    if not done and finish_reason is None:
        raise requests.exceptions.ConnectionError("LLM stream ended unexpectedly")

    message: Dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result: Dict[str, Any] = {
        "id": resp_id,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason or "stop"}],
    }
    if usage:
        result["usage"] = usage
    return result


def _stopped_result(duration_ms: int) -> Dict[str, Any]:
    return {
        "response": {"error": "Request cancelled by user"},
        "duration_ms": duration_ms,
        "success": False,
        "error_type": "stopped",
        "error_detail": "cancelled by /stop",
    }


class LLMClient:
    """Client for OpenAI-compatible LLM chat completion APIs.

    Handles authentication, retry logic with exponential backoff,
    thinking/reasoning tag extraction, and response parsing.
    Supports llama.cpp, OpenAI, and other OpenAI-compatible backends.
    """

    def __init__(
        self,
        model_config: Optional[Dict[str, Any]] = None,
        fallback_model_config: Optional[Dict[str, Any]] = None,
        _allow_fallback: bool = True,
    ):
        """Initialize LLMClient with optional model_config.

        Args:
            model_config: Dict with keys: base_url, api_key, model_name, timeout,
                         thinking (bool), thinking_budget (int), max_tokens, temperature,
                         and optional service_tier.
                         If None, uses the default model from DB or config.py defaults.
            fallback_model_config: Optional model config retried once when the
                         primary call fails.  Explicitly passed by shared
                         callers (classifiers, plugins); None means no implicit
                         fallback unless this client uses the global default.
        """
        self.provider = None
        # Resolved provider kind ("local" vs "remote"); used to decide whether an
        # OpenAI-compatible endpoint is self-hosted (llama.cpp/vLLM) and can be
        # told to skip chain-of-thought via chat_template_kwargs.
        self.provider_type = None
        # Model diagnostics can show the full provider response while logs stay bounded.
        self.full_error_detail = bool(model_config and model_config.get("full_error_detail"))
        self.service_tier = model_config.get("service_tier") if model_config else None
        # Opt-in escape hatch for OpenAI-compatible servers that expose chat
        # template switches (llama.cpp/vLLM: {"enable_thinking": false}).
        # Only merged into OpenAI-format payloads — see _chat_completion_once.
        self.chat_template_kwargs = None
        # Opt-in reasoning effort for OpenAI-compatible providers that accept it
        # (e.g. DeepSeek: "low" | "high" | "max"). None keeps the provider default
        # by omitting the key entirely.
        self.reasoning_effort = None
        self._model_api_key_override = False
        if model_config:
            self._model_api_key_override = bool(model_config.get("api_key"))
            try:
                from models.db import db
                model_config = db.resolve_model_config(model_config)
            except Exception:
                pass
            self.provider = model_config.get("provider")
            self.provider_type = model_config.get("provider_type")
            self.base_url = model_config.get("base_url")
            self.api_key = model_config.get("api_key")
            self.model = model_config.get("model_name")
            self.timeout = model_config.get("timeout")
            self.thinking = model_config.get("thinking", False)
            self.thinking_budget = model_config.get("thinking_budget", 0)
            self.max_tokens = model_config.get("max_tokens")
            self.temperature = model_config.get("temperature")
            self.api_format = model_config.get("api_format", "openai")
            self.adapter_key = model_config.get("adapter_key")
            self.chat_template_kwargs = model_config.get("chat_template_kwargs")
            self.reasoning_effort = model_config.get("reasoning_effort") or None
        else:
            try:
                from models.db import db

                dm = db.get_default_model()
                if dm:
                    self._model_api_key_override = bool(dm.get("api_key"))
                    dm = db.resolve_model_config(dm)
                    self.provider = dm.get("provider")
                    self.provider_type = dm.get("provider_type")
                    self.base_url = dm.get("base_url")
                    self.api_key = dm.get("api_key")
                    self.model = dm.get("model_name")
                    self.timeout = dm.get("timeout")
                    self.thinking = bool(dm.get("thinking", False))
                    self.thinking_budget = int(dm.get("thinking_budget", 0))
                    self.max_tokens = dm.get("max_tokens")
                    self.temperature = dm.get("temperature")
                    self.api_format = dm.get("api_format", "openai")
                    self.adapter_key = dm.get("adapter_key")
                    self.reasoning_effort = dm.get("reasoning_effort") or None
                else:
                    self.base_url = None
                    self.api_key = None
                    self.model = None
                    self.timeout = None
                    self.thinking = False
                    self.thinking_budget = 0
                    self.max_tokens = None
                    self.temperature = None
                    self.api_format = "openai"
                    self.adapter_key = None
            except Exception:
                self.base_url = None
                self.api_key = None
                self.model = None
                self.timeout = None
                self.thinking = False
                self.thinking_budget = 0
                self.max_tokens = None
                self.temperature = None
                self.api_format = "openai"
                self.adapter_key = None
        self._cached_model_name = None
        # OpenCode Go/Zen require a stable session id (x-opencode-session) on
        # inference requests for routing and prompt caching. Prefer an explicit
        # conversation id supplied by the caller; otherwise fall back to a
        # per-client id (see _opencode_session_id) so requests are still routed.
        self.session_id = model_config.get("session_id") if model_config else None
        self._generated_session_id = None
        self._codex_provider_id = self.provider or "codex"
        # Fallback model support: retried once when the primary call fails.
        # An explicit model_config means the caller chose this model, so no
        # fallback is added implicitly; a client built with the global default
        # (model_config=None) resolves the global fallback chain instead.
        self._explicit_model_config = model_config
        self._fallback_config = fallback_model_config
        self._allow_fallback = _allow_fallback
        self._fallback_clients: List["LLMClient"] = []
        # Cache for global LLM settings (avoids repeated DB reads in hot path).
        # TTL-based, simple dict — intentionally lock-free (worst case: 1 extra DB read).
        # Optional per-call retry override. When set (not None), it takes
        # precedence over the global llm_max_retries setting. Callers that
        # need bounded latency (e.g. photo validation fallback chains) set
        # this to 0 so one slow provider cannot stall the whole request.
        self.max_retries: Optional[int] = None
        self._settings_cache = {}
        self._settings_cache_time = 0

    # OpenAI-compatible servers that forward chat_template_kwargs to the chat
    # template and therefore accept llama.cpp/vLLM's ``enable_thinking`` switch.
    _CHAT_TEMPLATE_PROVIDERS = frozenset(
        {"llama.cpp", "llama-cpp", "llamacpp", "vllm"})

    def tool_call_extension_family(self) -> str:
        """Provider family that owns this client's tool-call extension fields.

        Used to decide which replayed tool-call extensions are safe to send:
        the target's own are kept verbatim, foreign ones are stripped because
        strict OpenAI-compatible validators may reject unknown fields.
        ``getattr`` keeps hand-built/partial clients (tests, dry runs) working.
        """
        return provider_family(
            getattr(self, "provider", None),
            getattr(self, "_cached_model_name", None) or getattr(self, "model", None))

    def supports_thinking_toggle(self) -> bool:
        """Whether this provider can be told to skip chain-of-thought on the wire.

        llama.cpp and vLLM pass ``chat_template_kwargs`` into the chat template,
        so ``{"enable_thinking": False}`` actually changes what the model
        generates. Anthropic, Ollama and the Responses API speak their own
        protocols and never see that key, so "thinking off" is unrepresentable
        there and an identical retry is guaranteed to fail the same way.

        Callers that must decide between retrying and falling back (see
        ``generation_timeout`` handling in the agent loop) use this instead of
        guessing from the model name.
        """
        adapter_key = getattr(self, "adapter_key", None) or {
            "codex": "codex.responses.v1",
            "ollama": "ollama.chat.v1",
            "anthropic": "anthropic.messages.v1",
        }.get(getattr(self, "api_format", "openai"), "openai.chat_completions.v1")
        if adapter_key != "openai.chat_completions.v1":
            return False
        # An explicit static config is the operator declaring that the endpoint
        # supports the switch (e.g. a custom server behind the "custom" provider).
        if getattr(self, "chat_template_kwargs", None):
            return True
        provider = (getattr(self, "provider", "") or "").strip().lower()
        if provider in self._CHAT_TEMPLATE_PROVIDERS:
            return True
        if getattr(self, "provider_type", None) == "local":
            return True
        base_url = (getattr(self, "base_url", "") or "").lower()
        return any(host in base_url for host in ("localhost", "127.0.0.1", "[::1]"))

    def _get_cached_setting(self, cache_key: str, db_func, *args) -> Any:
        """Return a cached setting value with a 30-second TTL.

        On cache miss or TTL expiry, calls ``db_func(*args)`` and stores the
        result (including None) so absent settings don't trigger repeated DB reads.
        """
        now = time.time()
        if now - self._settings_cache_time > 30:
            self._settings_cache = {}
            self._settings_cache_time = now
        if cache_key not in self._settings_cache:
            self._settings_cache[cache_key] = db_func(*args)
        return self._settings_cache[cache_key]

    def get_actual_model_name(self, force_refresh: bool = False) -> str:
        """Get the actual model name from the remote endpoint.

        For llama.cpp servers, fetches from /props endpoint.
        Falls back to configured model name if endpoint is unavailable.
        """
        if self._cached_model_name and not force_refresh:
            return self._cached_model_name

        try:
            props_url = f"{self.base_url.rstrip('/v1')}/props"
            response = requests.get(props_url, timeout=5)
            if response.status_code == 200:
                data = response.json()
                if "model_alias" in data:
                    self._cached_model_name = data["model_alias"]
                    return self._cached_model_name
        except Exception:
            pass

        # Only trust /v1/models when exactly one model is returned (local servers).
        try:
            models_url = f"{self.base_url}/models"
            response = requests.get(models_url, timeout=5)
            if response.status_code == 200:
                data = response.json()
                models = data.get("data") or data.get("models") or []
                if len(models) == 1:
                    key = "id" if "id" in models[0] else "name"
                    self._cached_model_name = models[0].get(key, self.model)
                    return self._cached_model_name
        except Exception:
            pass

        return self.model

    def test_connection(self) -> Dict[str, Any]:
        """Test connection to the model endpoint."""
        if self.api_format == "codex":
            return self._test_codex_connection()
        if self.api_format == "claude_cli":
            from backend.provider.claude_cli import get_status
            status = get_status(force=True)
            if status["logged_in"]:
                return {"success": True, "message": f"Claude Code CLI {status['version']} ready"}
            return {"success": False, "error": status["error"]}
        if self.api_format == "agy_cli":
            from backend.provider.agy_cli import get_status
            status = get_status(force=True)
            if status["logged_in"]:
                return {"success": True, "message": f"Antigravity CLI {status['version']} ready"}
            return {"success": False, "error": status["error"]}
        try:
            if self.api_format == "ollama":
                models_url = f"{self.base_url}/tags"
            else:
                models_url = f"{self.base_url}/v1/models"
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            response = requests.get(models_url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if self.api_format == "ollama":
                    models_list = data.get("models") or []
                else:
                    models_list = data.get("data") or data.get("models") or []
                return {
                    "success": True,
                    "message": f"Connected to {self.base_url}",
                    "available_models": len(models_list),
                }
            return {"success": False, "error": _format_llm_error("api_error")}
        except requests.exceptions.Timeout:
            return {"success": False, "error": _format_llm_error("timeout_error")}
        except requests.exceptions.ConnectionError as e:
            return {"success": False, "error": _format_llm_error("connection_error")}
        except Exception as e:
            return {"success": False, "error": _format_llm_error("unknown_error")}

    def _codex_chat_completion(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        log_file: Optional[str] = None,
        tool_choice: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Delegate chat completion to CodexClient (Responses API)."""
        from models.db import db as _db
        from backend.provider.oauth_codex import get_valid_token
        from backend.provider.codex_client import CodexClient

        start_time = time.time()
        token = get_valid_token(_db, self._codex_provider_id)
        if not token:
            return {
                "response": {"error": _format_llm_error("auth_error")},
                "duration_ms": 0,
                "success": False,
                "error_type": "auth_error",
                "error_detail": "Codex OAuth token missing or expired. Reconnect in Settings.",
            }

        client = CodexClient(token, self.base_url)
        if max_tokens is None:
            max_tokens = self.max_tokens
        result = client.send_request(
            model=self.model,
            messages=messages,
            max_tokens=max_tokens or 4096,
            temperature=temperature if temperature is not None else self.temperature,
            tools=tools,
            reasoning=bool(self.thinking),
            timeout=self.timeout or 120,
            tool_choice=tool_choice,
            service_tier=getattr(self, "service_tier", None),
        )
        duration_ms = int((time.time() - start_time) * 1000)

        if not result.get("success"):
            from evaluator.api_logger import log_api_call as _log_call
            _log_call(messages, None, duration_ms, error=result.get("error", ""), log_file=log_file)
            return {
                "response": {"error": _format_llm_error(result.get("error_type", "unknown_error"))},
                "duration_ms": duration_ms,
                "success": False,
                "error_type": result.get("error_type", "unknown_error"),
                "error_detail": result.get("error", ""),
            }

        # Extract content for logging
        choices = result["response"].get("choices", [])
        response_text = ""
        thinking_text = ""
        if choices:
            msg = choices[0].get("message", {})
            response_text = msg.get("content", "")
            thinking_text = msg.get("reasoning_content", "")
        log_api_call(messages, response_text, duration_ms, log_file=log_file, thinking=thinking_text or None)

        # Usage is mapped by CodexClient from the Responses API's
        # input_tokens/output_tokens. Hardcoded zeros here previously froze
        # the context monitor (guarded on prompt_tokens > 0) at whatever the
        # last non-codex model reported.
        usage = result["response"].get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)
        prompt_details = usage.get("prompt_tokens_details") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        cached_tokens = prompt_details.get("cached_tokens", 0) or 0
        reasoning_tokens = completion_details.get("reasoning_tokens", 0) or 0
        usage_details_available = bool(prompt_details or completion_details)

        # Codex bypasses the standard completion path below, so emit the same
        # generic usage event here for consumers such as the Token Monitor.
        from backend.llm_usage_events import record_llm_usage
        record_llm_usage(
            model=result["response"].get("model") or self.model,
            provider=self.provider or self._codex_provider_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_tokens=cached_tokens,
            cache_read_available=prompt_details.get("cached_tokens") is not None,
            tools=tools,
            reasoning_tokens=reasoning_tokens,
            usage_details_available=usage_details_available,
            duration_ms=duration_ms,
            messages=messages,
            response_text=response_text,
        )

        return {
            "response": result["response"],
            "request_payload": {"model": self.model, "messages": messages,
                                "tools": tools},
            "duration_ms": duration_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "success": True,
        }

    def _cli_chat_completion(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        log_file: Optional[str] = None,
        tool_choice: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the completion through an official local CLI (``claude`` or ``agy``)."""
        if self.api_format == "agy_cli":
            from backend.provider.agy_cli import send_request
        else:
            from backend.provider.claude_cli import send_request

        result = send_request(
            model=self.model,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            thinking=bool(self.thinking),
            thinking_budget=self.thinking_budget,
            timeout=self.timeout,
        )
        duration_ms = result.get("duration_ms", 0)

        if not result.get("success"):
            log_api_call(messages, None, duration_ms, error=result.get("error", ""), log_file=log_file)
            return {
                "response": {"error": _format_llm_error(result.get("error_type", "unknown_error"))},
                "duration_ms": duration_ms,
                "success": False,
                "error_type": result.get("error_type", "unknown_error"),
                "error_detail": result.get("error", ""),
            }

        response = result["response"]
        message = response["choices"][0]["message"]
        response_text = message.get("content", "")
        log_api_call(messages, response_text, duration_ms, log_file=log_file)

        usage = response["usage"]
        prompt_details = usage.get("prompt_tokens_details") or {}
        from backend.llm_usage_events import record_llm_usage
        record_llm_usage(
            model=self.model,
            provider=self.provider or ("antigravity" if self.api_format == "agy_cli" else "claude-code"),
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            total_tokens=usage["total_tokens"],
            cached_tokens=prompt_details.get("cached_tokens", 0),
            cache_read_available=prompt_details.get("cached_tokens") is not None,
            cache_creation_tokens=prompt_details.get("cache_creation_tokens"),
            tools=tools,
            reasoning_tokens=0,
            usage_details_available=bool(prompt_details),
            duration_ms=duration_ms,
            messages=messages,
            response_text=response_text,
        )
        return {
            "response": response,
            "request_payload": {"model": self.model, "messages": messages, "tools": tools},
            "duration_ms": duration_ms,
            "prompt_tokens": usage["prompt_tokens"],
            "completion_tokens": usage["completion_tokens"],
            "total_tokens": usage["total_tokens"],
            "success": True,
        }

    def _test_codex_connection(self) -> Dict[str, Any]:
        """Test connection to Codex via OAuth token."""
        try:
            from models.db import db as _db
            from backend.provider.oauth_codex import get_valid_token
            from backend.provider.codex_client import CodexClient

            provider = _db.get_provider(self._codex_provider_id or "codex")
            if not provider:
                return {"success": False, "error": "Codex provider not found"}
            token = get_valid_token(_db, provider["id"])
            if not token:
                return {"success": False, "error": "Not connected to Codex. Complete OAuth flow first."}
            client = CodexClient(token, self.base_url)
            return client.test_connection()
        except Exception as e:
            return {"success": False, "error": str(e)}

    def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        enable_thinking: bool = True,
        max_tokens: Optional[int] = None,
        log_file: Optional[str] = None,
        tool_choice: Optional[str] = None,
        stream_callback: Optional[Callable[[str, str], None]] = None,
    ) -> Dict[str, Any]:
        """Send a chat completion, retrying once on the fallback model.

        Runs the primary model via :meth:`_chat_completion_once`.  When that
        fails and a fallback model applies, the same request is retried once
        on the fallback client.  This keeps callers that never touch the agent
        runtime (classifiers, plugins, dashboards) failing over exactly like
        agents do, instead of silently returning the primary error.

        A successful fallback result is tagged with ``fallback_used``,
        ``primary_model`` and ``primary_error_type``.  When the fallback also
        fails, the primary result is returned so callers keep the original
        error semantics.
        """
        result = self._chat_completion_once(
            messages=messages,
            tools=tools,
            temperature=temperature,
            enable_thinking=enable_thinking,
            max_tokens=max_tokens,
            log_file=log_file,
            tool_choice=tool_choice,
            stream_callback=stream_callback,
        )
        if (result.get("success") or not self._allow_fallback
                or result.get("error_type") == "stopped"):
            return result

        for fallback in self._get_fallback_clients():
            fallback_result = fallback._chat_completion_once(
                messages=messages,
                tools=tools,
                temperature=temperature,
                enable_thinking=enable_thinking,
                max_tokens=max_tokens,
                log_file=log_file,
                tool_choice=tool_choice,
                stream_callback=stream_callback,
            )
            if fallback_result.get("error_type") == "stopped":
                return fallback_result
            if not fallback_result.get("success"):
                continue
            fallback_result["fallback_used"] = True
            fallback_result["fallback_model"] = fallback.model
            fallback_result["primary_model"] = self.model
            fallback_result["primary_error_type"] = result.get("error_type")
            return fallback_result
        return result

    def _get_fallback_client(self) -> Optional["LLMClient"]:
        """Return the first fallback client, or None when none applies."""
        clients = self._get_fallback_clients()
        return clients[0] if clients else None

    def _get_fallback_clients(self) -> List["LLMClient"]:
        """Return the fallback clients to try in order (possibly empty).

        An explicitly configured fallback wins and is the only one tried.  A
        client created without an explicit model config (the global default
        model) resolves the global fallback chain (``default_model_fallback_ids``)
        instead, so shared callers get the same failover agents have.  Models
        identical to the primary, or repeated in the chain, are skipped to avoid
        retrying the same endpoint.  Positive resolutions are cached; the empty
        case is recomputed so a later setting change applies.
        """
        if self._fallback_clients:
            return self._fallback_clients
        try:
            if self._fallback_config is not None:
                configs = [self._fallback_config]
            elif self._explicit_model_config is None:
                from models.db import db
                from backend.default_model_chain import get_fallback_models
                configs = get_fallback_models(db)
            else:
                configs = []
            seen = {(self.model, self.base_url or "")}
            clients: List["LLMClient"] = []
            for config in configs:
                if not config or not config.get("enabled", True):
                    continue
                target = (config.get("model_name"), config.get("base_url") or "")
                if target in seen:
                    continue
                seen.add(target)
                clients.append(LLMClient(model_config=config, _allow_fallback=False))
            self._fallback_clients = clients
        except Exception as exc:
            print(f"[llm_client] could not build fallback client: {exc}")
            return []
        return self._fallback_clients

    def _is_opencode_provider(self) -> bool:
        """Return True for OpenCode Go/Zen endpoints.

        These gateways require a stable ``x-opencode-session`` header on
        inference requests for routing and prompt caching, unlike plain
        OpenAI-compatible providers.
        """
        provider = (self.provider or "").lower()
        base_url = (self.base_url or "").lower()
        return provider.startswith("opencode") or "opencode.ai" in base_url

    def _opencode_session_id(self) -> str:
        """Return a stable session id for OpenCode routing.

        Uses the caller-supplied conversation id when available; otherwise
        generates one per client instance so repeated turns on the same
        client share a session.
        """
        if self.session_id:
            return str(self.session_id)
        if self._generated_session_id is None:
            self._generated_session_id = uuid.uuid4().hex
        return self._generated_session_id

    def _chat_completion_once(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: Optional[float] = None,
        enable_thinking: bool = True,
        max_tokens: Optional[int] = None,
        log_file: Optional[str] = None,
        tool_choice: Optional[str] = None,
        stream_callback: Optional[Callable[[str, str], None]] = None,
    ) -> Dict[str, Any]:
        """Send chat completion request to OpenAI-compatible endpoint.

        Processes messages (normalizes quotes, injects thinking prompts for
        Gemma 4, merges multiple system messages), applies token budget
        adjustments for thinking mode, and retries on transient errors
        with exponential backoff.

        Args:
            messages: List of message dicts with role and content keys.
            tools: Optional list of tool definitions for function calling.
            temperature: Optional override for model temperature.
            enable_thinking: If True and model supports thinking, enables
                reasoning mode. Defaults to True.
            max_tokens: Optional override for max output tokens. If None,
                uses self.max_tokens (doubled when thinking is active).
            log_file: Optional path for API call logging.
            tool_choice: Optional function name that the provider must call.
            stream_callback: Optional ``callback(kind, text)`` for live deltas
                (``kind`` is ``"thinking"``, or ``"reset"`` when a retry starts
                over).  Only the OpenAI-compatible path streams; other providers
                ignore it and return the usual single response.

        Returns:
            Dict with response, duration_ms, token counts, success flag,
            and error_type/error_detail on failure.

        Note:
            Retries on 5xx errors, timeouts, and connection errors with
            exponential backoff (max 60s between retries). Configurable
            retry count via llm_max_retries setting (DB default: 5).
        """
        provider_messages = _strip_video_parts(_normalize_system_messages(messages))
        # Replaying another provider's tool-call extension (e.g. Google's
        # thought_signature onto llama.cpp/Cerebras) can be rejected outright,
        # so keep only the fields this target owns (Kanban #932).
        provider_messages = strip_foreign_tool_call_extensions(
            provider_messages, self.tool_call_extension_family())
        if self.api_format in ("claude_cli", "agy_cli"):
            return self._cli_chat_completion(
                provider_messages, tools, log_file, tool_choice)

        # The persisted versioned adapter is authoritative. Legacy api_format is
        # retained only as a compatibility alias while existing records migrate.
        # ``getattr`` keeps hand-built/partial clients (tests, dry runs) working
        # exactly like clients constructed through ``__init__``.
        adapter_key = getattr(self, "adapter_key", None) or {
            "codex": "codex.responses.v1",
            "ollama": "ollama.chat.v1",
            "anthropic": "anthropic.messages.v1",
        }.get(self.api_format, "openai.chat_completions.v1")
        if adapter_key == "codex.responses.v1":
            return self._codex_chat_completion(
                provider_messages, tools, temperature, max_tokens, log_file,
                tool_choice)

        is_ollama_fmt = adapter_key == "ollama.chat.v1"
        is_anthropic = adapter_key == "anthropic.messages.v1"
        # Claude-specific request options are protocol-driven, not hostname-driven.
        is_claude = is_anthropic
        anthropic_token = self.api_key
        if is_anthropic and not getattr(self, "_model_api_key_override", False):
            from backend.provider.claude_code import resolve_api_key
            from models.db import db as _provider_db
            anthropic_token = resolve_api_key(_provider_db, self.provider or "anthropic")
        # Cerebras is a strict OpenAI-compatible validator: it rejects the
        # non-standard reasoning_content field on input messages (unlike
        # OpenCode Go / MiniMax / DeepSeek, which require it round-tripped).
        is_cerebras = bool(self.base_url and "cerebras.ai" in self.base_url)
        if is_anthropic:
            url = f"{self.base_url}/messages"
        elif is_ollama_fmt:
            url = f"{self.base_url}/chat"
        else:
            url = f"{self.base_url}/chat/completions"
        if max_tokens is None:
            max_tokens = self.max_tokens
        # When thinking is active, the model's internal chain-of-thought consumes tokens
        # from the same max_tokens budget before producing any output. Double the budget
        # so actual output isn't crowded out by heavy reasoning. Only applied when thinking
        # is enabled and no explicit thinking_budget cap is configured (thinking_budget > 0
        # means the caller already sized the budget intentionally).
        max_tokens = effective_output_tokens(
            max_tokens, self.thinking, enable_thinking, self.thinking_budget)
        try:
            from models.db import db as _db

            _ctx_len = int(self._get_cached_setting("llm_context_length", _db.get_setting, "llm_context_length", 0) or 0)
            _prompt_buf = int(self._get_cached_setting("llm_prompt_buffer", _db.get_setting, "llm_prompt_buffer", 2048) or 2048)
            if _ctx_len > 0:
                max_tokens = min(max_tokens, _ctx_len - _prompt_buf)
        except Exception:
            pass

        # Caller > model setting > omit (let server decide)
        effective_temperature = (
            temperature if temperature is not None else self.temperature
        )

        # Normalize quote-like characters in all outgoing messages so the LLM is
        # less likely to reproduce them verbatim inside tool call argument strings,
        # which would cause llama.cpp --jinja to fail JSON parsing.
        processed_messages = []
        thinking_injected = False
        actual_model = self._cached_model_name or self.model or ""
        model_lower = actual_model.lower()
        is_gemma4 = (
            "gemma-4" in model_lower
            or "gemma4" in model_lower
            or "gemma-4-base" in model_lower
        )

        for msg in provider_messages:
            new_msg = msg.copy()
            if isinstance(new_msg.get("content"), str):
                new_msg["content"] = normalize_llm_text(new_msg["content"])
            if not thinking_injected and is_gemma4 and enable_thinking:
                role = msg.get("role", "")
                content = msg.get("content", "")
                if role in ("user", "system") and content:
                    new_msg["content"] = "<|think|>\n" + new_msg["content"]
                    thinking_injected = True
            processed_messages.append(new_msg)

        # Handle reasoning_content field based on thinking mode.
        # Some models (e.g. DeepSeek-v4) produce reasoning_content automatically
        # even without explicit thinking mode. Detect this by checking if any
        # assistant message already carries reasoning_content — if so, preserve
        # it so the API receives it back on the next call.
        _has_reasoning = any(
            _msg.get("reasoning_content")
            for _msg in processed_messages
            if _msg.get("role") == "assistant"
        )
        if is_cerebras:
            # Cerebras rejects reasoning_content on input messages entirely —
            # strip it regardless of thinking mode.
            for _msg in processed_messages:
                _msg.pop("reasoning_content", None)
        elif self.thinking or _has_reasoning:
            # Ensure every assistant message has the field (some APIs require it
            # even on turns where the model produced no reasoning).
            for _msg in processed_messages:
                if _msg.get("role") == "assistant" and "reasoning_content" not in _msg:
                    _msg["reasoning_content"] = ""
        else:
            # No thinking configured and no reasoning in history — strip the
            # field so APIs that reject unknown fields are not affected.
            for _msg in processed_messages:
                _msg.pop("reasoning_content", None)

        # Claude API uses {"type":"image","source":{...}} instead of OpenAI's image_url format.
        if is_claude:
            processed_messages = _convert_multimodal_to_claude(processed_messages)

        use_stream = False
        if is_ollama_fmt:
            payload = {
                "model": self.model,
                "messages": processed_messages,
                "stream": False,
                "options": {},
            }
            if max_tokens is not None:
                payload["options"]["num_predict"] = max_tokens
            if effective_temperature is not None:
                payload["options"]["temperature"] = effective_temperature
            if tools:
                payload["tools"] = tools
                if tool_choice:
                    payload["tool_choice"] = {
                        "type": "function", "function": {"name": tool_choice}}
        elif is_anthropic:
            # Anthropic API uses /messages endpoint with different payload structure.
            # Extract system messages into top-level "system" field.
            system_msgs = [m["content"] for m in processed_messages if m.get("role") == "system"]
            non_system_msgs = [m for m in processed_messages if m.get("role") != "system"]
            payload = {
                "model": self.model,
                "messages": non_system_msgs,
                "max_tokens": max_tokens,
            }
            if system_msgs:
                payload["system"] = "\n\n".join(system_msgs) if len(system_msgs) > 1 else system_msgs[0]
            if effective_temperature is not None:
                payload["temperature"] = effective_temperature
            # Transform OpenAI tools -> Anthropic tools format
            if tools:
                anthropic_tools = []
                for tool in tools:
                    fn = tool.get("function", {})
                    anthropic_tools.append({
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters", {}),
                    })
                payload["tools"] = anthropic_tools
                payload["tool_choice"] = (
                    {"type": "tool", "name": tool_choice}
                    if tool_choice else {"type": "auto"})
        else:
            payload = {
                "model": self.model,
                "messages": processed_messages,
                "max_tokens": max_tokens,
                "stream": False,
            }
            if stream_callback is not None:
                payload["stream"] = True
                payload["stream_options"] = {"include_usage": True}
                use_stream = True
            if effective_temperature is not None:
                payload["temperature"] = effective_temperature
            if tools:
                payload["tools"] = tools
                if tool_choice:
                    payload["tool_choice"] = {
                        "type": "function", "function": {"name": tool_choice}}
            # Self-hosted OpenAI-compatible servers (llama.cpp/vLLM) switch the
            # chat template via chat_template_kwargs, e.g.
            # {"enable_thinking": false} to stop a thinking model from spending
            # the whole output budget on chain-of-thought.
            #
            # The static model_config value is the opt-in baseline. A call-time
            # ``enable_thinking=False`` must win for that key: previously only
            # the static config reached the wire, so a generation_timeout retry
            # asking for "thinking off" replayed the identical request and
            # exhausted the same budget again (Kanban #928).
            # Anthropic and Ollama have their own protocols and never see it.
            _chat_template_kwargs = (
                dict(self.chat_template_kwargs)
                if getattr(self, "chat_template_kwargs", None) else None)
            if not enable_thinking and self.supports_thinking_toggle():
                _chat_template_kwargs = dict(_chat_template_kwargs or {})
                _chat_template_kwargs["enable_thinking"] = False
            if _chat_template_kwargs:
                payload["chat_template_kwargs"] = _chat_template_kwargs
            # Opt-in only (model_config["reasoning_effort"]). OpenAI-compatible
            # providers such as DeepSeek accept "low"/"medium"/"high"/"max";
            # an unset value omits the key so the provider default applies.
            # Anthropic and Ollama use their own protocols and never see it.
            #
            # An explicit "thinking off" switch conflicts with the effort hint.
            # Qwen-family chat templates reject the pair with HTTP 400
            # {"code": "conflicting_template_option", "message": "reasoning
            # effort conflicts with enable_thinking", "param":
            # "reasoning_effort"}, which broke describe_image and every other
            # non-reasoning helper (they pass enable_thinking=False). The
            # merged chat_template_kwargs — call-time override *or* static
            # model config — are therefore the source of truth: when they turn
            # thinking off, the effort hint is dropped instead of failing the
            # request. A static enable_thinking: true (or no key at all) keeps
            # both, so providers that understand the pair are unaffected.
            _effective_enable_thinking = (
                _chat_template_kwargs.get("enable_thinking")
                if _chat_template_kwargs else None)
            thinking_off = (
                _effective_enable_thinking is not None
                and not _effective_enable_thinking)
            if getattr(self, "reasoning_effort", None):
                if thinking_off:
                    _logger.debug(
                        "Dropping reasoning_effort=%s: chat_template_kwargs turn "
                        "thinking off (provider rejects the combination)",
                        self.reasoning_effort)
                else:
                    payload["reasoning_effort"] = self.reasoning_effort

        if is_anthropic:
            from backend.provider.claude_code import auth_headers
            headers = auth_headers(anthropic_token or "")
        else:
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            }
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            if self._is_opencode_provider():
                headers["x-opencode-session"] = self._opencode_session_id()

        try:
            from models.db import db as _db

            _val = self._get_cached_setting("llm_max_retries", _db.get_setting, "llm_max_retries", None)
            max_retries = self.max_retries if self.max_retries is not None else (int(_val) if _val is not None else 5)
        except Exception:
            max_retries = self.max_retries if self.max_retries is not None else 5
        last_error_result = None
        read_timeout = self.timeout or DEFAULT_READ_TIMEOUT

        for attempt in range(1 + max_retries):
            try:
                start_time = time.time()
                if use_stream and attempt > 0:
                    try:
                        stream_callback("reset", "")   # new attempt: drop the partial live text
                    except Exception:
                        pass
                response = requests.post(
                    url, json=payload, headers=headers, timeout=(10, read_timeout),
                    stream=use_stream,
                )
                if use_stream and response.status_code in (400, 422):
                    # Provider rejects stream / stream_options: redo non-streaming.
                    response.close()
                    use_stream = False
                    payload["stream"] = False
                    payload.pop("stream_options", None)
                    response = requests.post(
                        url, json=payload, headers=headers, timeout=(10, read_timeout)
                    )
                duration_ms = int((time.time() - start_time) * 1000)

                if response.status_code != 200:
                    body = response.text or ""
                    prefix = "LLM API server error" if response.status_code >= 500 else "LLM API error"
                    tool_parse_error = response.status_code >= 500 and "Failed to parse tool call arguments" in body
                    limit = 300 if tool_parse_error else 200
                    error_msg = f"{prefix}: {response.status_code} - {body[:limit]}"
                    detail = error_msg
                    if getattr(self, "full_error_detail", False):
                        detail = f"{prefix}: {response.status_code} - {body}"

                if response.status_code >= 500:
                    # llama.cpp returns 500 when it cannot parse tool call arguments
                    # as JSON (e.g. unescaped quotes from Jinja templates). Retrying
                    # regenerates the identical broken call — return a distinct error
                    # type so the caller can inject a correction prompt instead.
                    if tool_parse_error:
                        log_api_call(
                            messages,
                            None,
                            duration_ms,
                            error=error_msg,
                            log_file=log_file,
                        )
                        user_msg = _format_llm_error("tool_call_json_error")
                        return {
                            "response": {"error": user_msg},
                            "duration_ms": duration_ms,
                            "success": False,
                            "error_type": "tool_call_json_error",
                            "error_detail": detail,
                        }
                    # Some backends wrap a deterministic context rejection in a 5xx.
                    if is_context_overflow(body):
                        log_api_call(messages, None, duration_ms, error=error_msg, log_file=log_file)
                        return {
                            "response": {"error": _format_llm_error("context_length_error")},
                            "duration_ms": duration_ms,
                            "success": False,
                            "error_type": "context_length_error",
                            "error_detail": detail,
                        }
                    # Generic server error — retryable with exponential backoff
                    log_api_call(
                        messages,
                        None,
                        duration_ms,
                        error=f"[attempt {attempt + 1}/{1 + max_retries}] {error_msg}",
                        log_file=log_file,
                    )
                    last_error_result = {
                        "response": {"error": _format_llm_error("api_error")},
                        "duration_ms": duration_ms,
                        "success": False,
                        "error_type": "api_error",
                        "error_detail": detail,
                    }
                    if attempt < max_retries:
                        time.sleep(min(2 ** (attempt + 1), 60))
                        continue
                    return last_error_result

                if response.status_code != 200:
                    # Distinguish a deterministic request-shape rejection from a
                    # transient API failure. The caller (agent loop) must not
                    # persist a fallback for the former, because the primary's
                    # request will be valid again on the next turn (Kanban #933).
                    _err_type = (
                        "request_shape_error"
                        if is_request_shape_error(response.status_code, body)
                        else "api_error"
                    )
                    if _err_type == "request_shape_error":
                        _logger.warning(
                            "LLM request rejected as malformed (%s): %s",
                            response.status_code, body[:300])
                    log_api_call(
                        messages, None, duration_ms, error=error_msg, log_file=log_file
                    )
                    return {
                        "response": {"error": _format_llm_error(_err_type)},
                        "duration_ms": duration_ms,
                        "success": False,
                        "error_type": _err_type,
                        # Preserve the request-shape fallback policy while checking
                        # for overflow beyond the truncated diagnostic.
                        "context_overflow": (response.status_code in _REQUEST_SHAPE_STATUS_CODES
                                             and is_context_overflow(body)),
                        "error_detail": detail,
                    }

                if use_stream and "text/event-stream" in (response.headers.get("Content-Type") or "").lower():
                    _cancel = llm_cancel_event.get()
                    _finished = threading.Event()
                    if _cancel is not None:
                        threading.Thread(
                            target=_abort_stream_on_cancel,
                            args=(response, _cancel, _finished), daemon=True,
                        ).start()
                    try:
                        result = _consume_openai_stream(
                            response, stream_callback,
                            reasoning_only_abort_tokens=REASONING_ONLY_ABORT_TOKENS)
                    except Exception:
                        if _cancel is not None and _cancel.is_set():
                            return _stopped_result(int((time.time() - start_time) * 1000))
                        raise
                    finally:
                        _finished.set()
                    if _cancel is not None and _cancel.is_set():
                        return _stopped_result(int((time.time() - start_time) * 1000))
                    duration_ms = int((time.time() - start_time) * 1000)
                else:
                    result = response.json()

                # Transform Ollama native response to OpenAI-compatible format
                if is_ollama_fmt:
                    ollama_message = result.get("message", {})
                    ollama_content = ollama_message.get("content", "")
                    ollama_reasoning = ollama_message.get("reasoning_content", "")
                    prompt_eval = result.get("prompt_eval_count", 0)
                    eval_count = result.get("eval_count", 0)
                    transformed_message = {
                        "role": "assistant",
                        "content": ollama_content,
                    }
                    if ollama_reasoning:
                        transformed_message["reasoning_content"] = ollama_reasoning
                    result = {
                        "choices": [
                            {
                                "message": transformed_message,
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": prompt_eval,
                            "completion_tokens": eval_count,
                            "total_tokens": prompt_eval + eval_count,
                        },
                    }

                # Transform Anthropic native response to OpenAI-compatible format.
                # Check for Anthropic error first (before the transformation rewrites result).
                if is_anthropic and result.get("type") == "error":
                    error_obj = result.get("error", {})
                    error_type = error_obj.get("type", "") if isinstance(error_obj, dict) else ""
                    error_message = error_obj.get("message", "") if isinstance(error_obj, dict) else str(error_obj)
                    error_msg_lower = f"{error_type} {error_message}".lower()
                    is_transient = (
                        "rate_limit" in error_msg_lower
                        or "overloaded" in error_msg_lower
                        or "unavailable" in error_msg_lower
                        or "internal_error" in error_msg_lower
                        or "server_error" in error_msg_lower
                    )
                    error_detail = str(error_obj)
                    if is_transient and is_context_overflow(error_detail):
                        is_transient = False
                    log_api_call(
                        messages,
                        None,
                        duration_ms,
                        error=f"[attempt {attempt + 1}/{1 + max_retries}] {error_detail}"
                        if is_transient
                        else error_detail,
                        log_file=log_file,
                    )
                    _et = "provider_error" if is_transient else "llm_error"
                    last_error_result = {
                        "response": result,
                        "duration_ms": duration_ms,
                        "success": False,
                        "error_type": _et,
                        "error_detail": error_detail,
                    }
                    if is_transient and attempt < max_retries:
                        time.sleep(min(2 ** (attempt + 1), 60))
                        continue
                    last_error_result["response"] = {"error": _format_llm_error(_et)}
                    return last_error_result

                if is_anthropic:
                    anthropic_content = result.get("content", [])
                    anthropic_stop = result.get("stop_reason", "end_turn")
                    anthropic_usage = result.get("usage", {})

                    # Map stop_reason to finish_reason
                    stop_map = {
                        "end_turn": "stop",
                        "tool_use": "tool_calls",
                        "max_tokens": "length",
                        "stop_sequence": "stop",
                    }
                    mapped_finish = stop_map.get(anthropic_stop, "stop")

                    # Parse content blocks
                    text_parts = []
                    tool_calls_list = []
                    for block in anthropic_content:
                        if isinstance(block, dict):
                            if block.get("type") == "text":
                                text_parts.append(block.get("text", ""))
                            elif block.get("type") == "tool_use":
                                tool_calls_list.append({
                                    "id": block.get("id", ""),
                                    "type": "function",
                                    "function": {
                                        "name": block.get("name", ""),
                                        "arguments": json.dumps(block.get("input", {})),
                                    },
                                })

                    transformed_message = {
                        "role": "assistant",
                        "content": "\n".join(text_parts) if text_parts else None,
                    }
                    if tool_calls_list:
                        transformed_message["tool_calls"] = tool_calls_list

                    # Map usage from Anthropic to OpenAI field names
                    from backend.llm_usage_events import anthropic_prompt_usage
                    anthropic_input, anthropic_details = anthropic_prompt_usage(anthropic_usage)
                    anthropic_output = anthropic_usage.get("output_tokens", 0)
                    result = {
                        "choices": [
                            {
                                "message": transformed_message,
                                "finish_reason": mapped_finish,
                            }
                        ],
                        "usage": {
                            "prompt_tokens": anthropic_input,
                            "completion_tokens": anthropic_output,
                            "total_tokens": anthropic_input + anthropic_output,
                            "prompt_tokens_details": anthropic_details,
                        },
                    }

                if "error" in result:
                    error_obj = result.get("error", {})
                    error_code = (
                        error_obj.get("code") if isinstance(error_obj, dict) else None
                    )
                    error_msg_str = (
                        error_obj.get("message", "")
                        if isinstance(error_obj, dict)
                        else str(error_obj)
                    ).lower()
                    is_transient = (
                        (isinstance(error_code, int) and error_code >= 500)
                        or str(error_code) in ("429", "503", "502", "529", "500")
                        or "provider" in error_msg_str
                        or "overloaded" in error_msg_str
                        or "unavailable" in error_msg_str
                    )
                    error_detail = str(error_obj)
                    if is_transient and is_context_overflow(error_detail):
                        is_transient = False
                    log_api_call(
                        messages,
                        None,
                        duration_ms,
                        error=f"[attempt {attempt + 1}/{1 + max_retries}] {error_detail}"
                        if is_transient
                        else error_detail,
                        log_file=log_file,
                    )
                    _et = "provider_error" if is_transient else "llm_error"
                    last_error_result = {
                        "response": result,
                        "duration_ms": duration_ms,
                        "success": False,
                        "error_type": _et,
                        "error_detail": error_detail,
                    }
                    if is_transient and attempt < max_retries:
                        time.sleep(min(2 ** (attempt + 1), 60))
                        continue
                    last_error_result["response"] = {"error": _format_llm_error(_et)}
                    return last_error_result

                choices = result.get("choices", [])
                if choices:
                    finish_reason = choices[0].get("finish_reason")
                    message = choices[0].get("message", {})
                    content = message.get("content", "")
                    reasoning = (
                        message.get("reasoning_content")
                        or message.get("reasoning")
                        or ""
                    )

                    if finish_reason == "length" and not content:
                        error_detail = f"Generation hit max_tokens limit ({payload['max_tokens']}) without producing final answer. Reasoning length: {len(reasoning)} chars."
                        log_api_call(
                            messages,
                            None,
                            duration_ms,
                            error=error_detail,
                            log_file=log_file,
                        )
                        user_msg = _format_llm_error("generation_timeout")
                        return {
                            "response": {"error": user_msg},
                            "duration_ms": duration_ms,
                            "success": False,
                            "error_type": "generation_timeout",
                            "error_detail": error_detail,
                            # The server did answer (HTTP 200 with a choice); it
                            # only spent the whole budget on chain-of-thought.
                            # Callers that probe reachability (model ping) can
                            # tell this apart from a dead endpoint.
                            "answered": True,
                        }

                usage = result.get("usage", {})
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)
                total_tokens = usage.get(
                    "total_tokens", prompt_tokens + completion_tokens
                )
                prompt_details = usage.get("prompt_tokens_details") or {}
                completion_details = usage.get("completion_tokens_details") or {}
                # DeepSeek may report only its top-level hit count. Never add
                # it to the OpenAI-compatible count when both are present.
                cached_tokens = prompt_details.get("cached_tokens")
                if cached_tokens is None:
                    cached_tokens = usage.get("prompt_cache_hit_tokens")
                reasoning_tokens = completion_details.get("reasoning_tokens", 0) or 0
                usage_details_available = bool(prompt_details or completion_details or cached_tokens is not None)

                response_text = ""
                thinking_text = ""
                if choices:
                    msg = choices[0].get("message", {})
                    raw_content = msg.get("content", "") or ""
                    thinking_text = (
                        msg.get("reasoning_content") or msg.get("reasoning") or ""
                    )
                    if thinking_text:
                        response_text = raw_content
                    else:
                        response_text, thinking_text = strip_thinking_tags(raw_content)
                        thinking_text = thinking_text or ""
                log_api_call(
                    messages,
                    response_text,
                    duration_ms,
                    log_file=log_file,
                    thinking=thinking_text or None,
                )

                # Generic usage telemetry — emits an 'llm_usage' event any plugin
                # can observe. Never disturbs the LLM path (record_llm_usage swallows).
                from backend.llm_usage_events import record_llm_usage
                record_llm_usage(
                    model=self._cached_model_name or self.model,
                    provider=self.provider,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    cached_tokens=cached_tokens or 0,
                    cache_read_available=cached_tokens is not None,
                    cache_creation_tokens=prompt_details.get("cache_creation_tokens"),
                    tools=tools,
                    reasoning_tokens=reasoning_tokens,
                    usage_details_available=usage_details_available,
                    duration_ms=duration_ms,
                    messages=messages,
                    response_text=response_text,
                )

                return {
                    "response": result,
                    "request_payload": payload,  # byte-exact body POSTed to provider
                    "duration_ms": duration_ms,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "success": True,
                }

            except requests.exceptions.Timeout:
                elapsed_ms = int((time.time() - start_time) * 1000)
                log_api_call(
                    messages,
                    None,
                    elapsed_ms,
                    error=f"[attempt {attempt + 1}/{1 + max_retries}] Timeout after {read_timeout}s",
                    log_file=log_file,
                )
                last_error_result = {
                    "response": {"error": _format_llm_error("request_timeout")},
                    "duration_ms": elapsed_ms,
                    "success": False,
                    "error_type": "request_timeout",
                    "error_detail": f"HTTP request timed out after {read_timeout} seconds.",
                }
                if attempt < max_retries:
                    time.sleep(min(2 ** (attempt + 1), 60))
                    continue
                return last_error_result

            except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
                log_api_call(
                    messages,
                    None,
                    0,
                    error=f"[attempt {attempt + 1}/{1 + max_retries}] Connection error: {str(e)[:100]}",
                    log_file=log_file,
                )
                last_error_result = {
                    "response": {"error": _format_llm_error("connection_error")},
                    "duration_ms": 0,
                    "success": False,
                    "error_type": "connection_error",
                    "error_detail": f"Could not connect to LLM server at {self.base_url}.",
                }
                # Connection refused/unreachable means the server is down — the
                # full llm_max_retries exponential backoff (60s+) won't revive
                # it. Retry once with a short wait, then return so the caller
                # (llm_loop) can move to its own retry/fallback path quickly.
                if attempt < min(max_retries, 1):
                    time.sleep(2)
                    continue
                return last_error_result

            except json.JSONDecodeError:
                elapsed_ms = (
                    int((time.time() - start_time) * 1000)
                    if "start_time" in locals()
                    else 0
                )
                raw_text = getattr(response, "text", "(no response)")
                raw_snippet = raw_text[:500]

                # Some gateways return transient failures as SSE error frames
                # (`event: error` / `data: {...}`) even when the request is
                # non-streaming. Extract the embedded error and classify
                # transient upstream errors as provider_error so callers can
                # retry or fall back to the next configured model.
                sse_error = _parse_sse_error_frame(raw_text)
                if sse_error is not None:
                    err_type = (sse_error.get("type") or "").lower()
                    err_message = sse_error.get("message") or ""
                    err_blob = (err_type + ": " + err_message).strip(": ")
                    is_transient = (
                        "unavailable" in err_type
                        or "overloaded" in err_type
                        or "internal" in err_type
                        or "rate_limit" in err_type
                        or "timeout" in err_type
                        or "server_error" in err_type
                        or "unavailable" in err_message.lower()
                        or "overloaded" in err_message.lower()
                        or "retry later" in err_message.lower()
                    )
                    error_type = "provider_error" if is_transient else "parse_error"
                    error_detail = (
                        f"LLM provider returned SSE error event: "
                        f"{err_blob or '(unknown error)'}. "
                        f"Raw response: {raw_snippet}"
                    )
                    log_api_call(
                        messages,
                        None,
                        elapsed_ms,
                        error=(
                            f"[attempt {attempt + 1}/{1 + max_retries}] "
                            f"SSE error event: {err_blob or raw_snippet}"
                        ),
                        log_file=log_file,
                    )
                    last_error_result = {
                        "response": {"error": _format_llm_error(error_type)},
                        "duration_ms": elapsed_ms,
                        "success": False,
                        "error_type": error_type,
                        "error_detail": error_detail,
                    }
                    # Transient upstream error — retry once with a short wait,
                    # then return so the caller (llm_loop / describe_image) can
                    # move to its own retry/fallback path quickly.
                    if is_transient and attempt < min(max_retries, 1):
                        time.sleep(2)
                        continue
                    return last_error_result

                log_api_call(
                    messages,
                    None,
                    elapsed_ms,
                    error=f"JSON decode failed. Raw response: {raw_snippet}",
                    log_file=log_file,
                )
                return {
                    "response": {"error": _format_llm_error("parse_error")},
                    "duration_ms": elapsed_ms,
                    "success": False,
                    "error_type": "parse_error",
                    "error_detail": f"Received invalid (non-JSON) response from LLM server. Raw response: {raw_snippet}",
                }

            except Exception as e:
                elapsed_ms = (
                    int((time.time() - start_time) * 1000)
                    if "start_time" in locals()
                    else 0
                )
                log_api_call(
                    messages, None, elapsed_ms, error=str(e)[:200], log_file=log_file
                )
                return {
                    "response": {"error": _format_llm_error("unknown_error")},
                    "duration_ms": elapsed_ms,
                    "success": False,
                    "error_type": "unknown_error",
                    "error_detail": str(e),
                }

        return last_error_result

    def extract_content(
        self, response: Dict[str, Any], strip_thinking: bool = True
    ) -> str:
        """Extract text content from LLM response."""
        if not response.get("success"):
            error_type = response.get("error_type", "unknown_error")
            user_msg = _format_llm_error(error_type)
            # Include error_detail only for internal/admin contexts — never raw API responses
            error_detail = response.get("error_detail", "")
            if error_detail:
                return f"{user_msg}\n\nDetails: {error_detail}"
            return user_msg

        choices = response["response"].get("choices", [])
        if not choices:
            return "No response generated"

        message = choices[0].get("message", {})
        tool_calls = message.get("tool_calls")
        if tool_calls:
            return json.dumps({"tool_calls": tool_calls}, indent=2)

        content = message.get("content", "")
        if not content:
            content = message.get("reasoning_content", "")
        if not content:
            return "No content generated"

        if strip_thinking:
            cleaned, _ = strip_thinking_tags(content)
            return cleaned
        return content

    def extract_content_with_thinking(self, response: Dict[str, Any]) -> Dict[str, Any]:
        """Extract both thinking and final content from LLM response.

        Handles:
        1. llama.cpp --reasoning mode: thinking in message.reasoning_content
        2. Tag-based thinking: <think>...</think> or Gemma4/Qwen XML formats
        """
        if not response.get("success"):
            return {
                "content": self.extract_content(response),
                "thinking": None,
                "raw": None,
            }

        choices = response["response"].get("choices", [])
        if not choices:
            return {"content": "No response generated", "thinking": None, "raw": None}

        message = choices[0].get("message", {})
        content = message.get("content", "")
        reasoning_content = message.get("reasoning_content") or message.get("reasoning")
        tool_calls = message.get("tool_calls")

        if tool_calls:
            tool_content = json.dumps({"tool_calls": tool_calls}, indent=2)
            return {
                "content": tool_content,
                "thinking": (reasoning_content or "").strip() or None,
                "raw": tool_content,
                "tool_calls": tool_calls,
            }

        if content and "<|tool_call>" in content:
            from evaluator.gemma4_parser import (
                extract_gemma4_tool_calls,
                gemma4_tool_calls_to_openai_format,
            )

            gemma4_calls = extract_gemma4_tool_calls(content)
            if gemma4_calls:
                openai_calls = gemma4_tool_calls_to_openai_format(gemma4_calls)
                tool_content = json.dumps({"tool_calls": openai_calls}, indent=2)
                return {
                    "content": tool_content,
                    "thinking": reasoning_content,
                    "raw": content,
                    "tool_calls": openai_calls,
                }

        if content and "<tool_call>" in content:
            from evaluator.qwen_parser import (
                extract_qwen_tool_calls,
                qwen_tool_calls_to_openai_format,
                strip_qwen_tool_calls,
            )

            qwen_calls = extract_qwen_tool_calls(content)
            if qwen_calls:
                openai_calls = qwen_tool_calls_to_openai_format(qwen_calls)
                visible_content = strip_qwen_tool_calls(content)
                return {
                    "content": visible_content,
                    "thinking": (reasoning_content or "").strip() or None,
                    "raw": content,
                    "tool_calls": openai_calls,
                }

        reasoning_text = (reasoning_content or "").strip()
        embedded_final = None
        if reasoning_text and ("</think>" in reasoning_text or "</thinking>" in reasoning_text):
            reasoning_text, embedded_final = _split_trailing_think_close(reasoning_text)
        if reasoning_text:
            cleaned = strip_thinking_tags(content)[0] if content else ""
            if not cleaned and embedded_final:
                cleaned = embedded_final
            # Check for Qwen-style XML tool calls that may appear in
            # Fallback: when cleaned is empty and no embedded_final, the model
            # put its entire response in reasoning_content (e.g. Qwen via llama.cpp).
            if not cleaned and not embedded_final and not tool_calls:
                cleaned = reasoning_text
            # reasoning_content instead of content (common with Qwen-based models).
            # Two forms: (a) trailing after </think> or </thinking> in embedded_final,
            # (b) directly in reasoning_text when content is empty.
            xml_source = None
            if embedded_final and "<tool_call>" in embedded_final:
                xml_source = embedded_final
            elif not cleaned and reasoning_text and "<tool_call>" in reasoning_text:
                xml_source = reasoning_text
            if xml_source:
                from evaluator.qwen_parser import (
                    extract_qwen_tool_calls,
                    qwen_tool_calls_to_openai_format,
                    strip_qwen_tool_calls,
                )
                qwen_calls = extract_qwen_tool_calls(xml_source)
                if qwen_calls:
                    openai_calls = qwen_tool_calls_to_openai_format(qwen_calls)
                    visible_content = strip_qwen_tool_calls(xml_source)
                    return {
                        "content": visible_content,
                        "thinking": reasoning_text or None,
                        "raw": content,
                        "tool_calls": openai_calls,
                    }
            return {"content": cleaned, "thinking": reasoning_text, "raw": content}

        if content:
            cleaned, thinking = strip_thinking_tags(content)
            return {"content": cleaned, "thinking": thinking, "raw": content}

        return {"content": "No content generated", "thinking": None, "raw": None}

    def get_error_info(self, response: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """Get error information from a failed response."""
        if response.get("success"):
            return None
        return {
            "type": response.get("error_type", "unknown"),
            "message": response["response"].get("error", "Unknown error")
            if isinstance(response.get("response"), dict)
            else str(response.get("response")),
            "detail": response.get("error_detail", ""),
            "duration_ms": response.get("duration_ms", 0),
        }

    def extract_tool_calls(
        self, response: Dict[str, Any]
    ) -> Optional[List[Dict[str, Any]]]:
        """Extract tool calls from LLM response."""
        if not response.get("success"):
            return None
        choices = response["response"].get("choices", [])
        if not choices:
            return None
        message = choices[0].get("message", {})
        return message.get("tool_calls")


# Global LLM client instance (initialized once at startup, uses DB default model)
llm_client = LLMClient()


def get_llm_client() -> LLMClient:
    """Create a fresh LLMClient that reads the latest default model from DB.

    Use this in request handlers when you need the current default model
    without restarting the server.  Each call creates a new LLMClient
    instance that queries db.get_default_model() at init time.
    """
    return LLMClient()
