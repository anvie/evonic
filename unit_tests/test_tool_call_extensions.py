"""Provider extension fields on tool calls, end to end (Kanban #932).

Gemini thinking models attach ``extra_content.google.thought_signature`` to a
tool call and reject the follow-up request with HTTP 400 ("Function call is
missing a thought_signature in functionCall parts") when the replayed
``functionCall`` lost it. Evonic used to drop the field in three places: the
streaming parser, the assistant-message write, and the outgoing payload.

These tests cover the whole path without touching Google:

* the stream parser keeps/merges extension fields (see also
  ``test_llm_stream.py``);
* the outgoing payload keeps them for the owning provider and strips them for
  everyone else;
* the chat DB round-trip is lossless and legacy rows replay exactly as before;
* a real ``run_tool_loop`` turn driven by a local OpenAI-compatible server
  replays the signature on its second request and finishes without falling
  back to another model.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from backend.llm_client import LLMClient, TOOL_CALL_EXTENSION_OWNERS
from models.chat import AgentChatDB

SIGNATURE = (
    "wYgVKmo5QO8cejvqZTYfWADou8Ka8vtyCLt7JuCQPic=GVC/rMkVwDqEAir6gfacAVlOa3/qy7yoZjZx4lGyPcE=QiiXGzOGSbJ2"
    "12qKYtpasAb1aV5pwy9n/m426Anz4H8=diXBpl/Bp2OB4SLbyPvNJiraNYbhxbwhsib17rNw2As=pnpF8ZKJ2mj2JcnablpcY+js"
    "c55hoUPnDUddS83Tg2M=ZhYfj3OuLDn1l7z3JeWgtaubxc9lK1zqIgBtldyey7k=RQIITzuBBD4JwUwzpfCMB/QFlbWwQkpIADYD"
    "vdgGYm8=S38ksge/gbCaa0cVZ/95SPoCo1dGDIpPNBFlLOwzu2A=S8OaPEwi2PjLVIQwSBL0oEb1Npu7UJhwpnVRJg7rwWc=sScS"
)


def _tool_call(with_extension=True):
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_time", "arguments": "{}"},
    }
    if with_extension:
        call["extra_content"] = {"google": {"thought_signature": SIGNATURE}}
    return call


def _assistant_message(with_extension=True):
    return {"role": "assistant", "content": "", "tool_calls": [_tool_call(with_extension)]}


# ── outgoing payload ─────────────────────────────────────────────────────────

def _client(provider, model_name, base_url="http://llm.example/v1"):
    client = LLMClient.__new__(LLMClient)
    client.api_format = "openai"
    client.adapter_key = None
    client.base_url = base_url
    client.model = model_name
    client.provider = provider
    client._cached_model_name = model_name
    client.max_tokens = 32
    client.temperature = None
    client.thinking = False
    client.thinking_budget = 0
    client.reasoning_effort = None
    client.chat_template_kwargs = None
    client.timeout = 30
    # No credential: the fake endpoints in these tests never authenticate.
    setattr(client, "api_key", "")
    client.max_retries = 0
    client.session_id = None
    client._allow_fallback = False
    client._explicit_model_config = None
    client._settings_cache = {}
    client._settings_cache_time = 0
    client.service_tier = None
    client.provider_type = "remote"
    client._model_api_key_override = False
    return client


def _response(body):
    return type("Response", (), {
        "status_code": 200,
        "text": "",
        "headers": {"Content-Type": "application/json"},
        "json": lambda self: body,
    })()


def _openai_body(content="pong"):
    return {
        "id": "chatcmpl-test",
        "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }


def _sent_payload(client, messages):
    with patch("backend.llm_client.requests.post",
               return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(messages, max_tokens=32)
    assert result["success"] is True, result
    return post.call_args.kwargs["json"]


def test_outgoing_payload_keeps_extension_for_the_owning_provider():
    client = _client("google-gemini", "gemini-4-neon")
    payload = _sent_payload(client, [{"role": "user", "content": "hi"},
                                     _assistant_message()])
    assistant = [m for m in payload["messages"] if m.get("tool_calls")][0]
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SIGNATURE


def test_outgoing_payload_strips_extension_for_a_non_owner_provider():
    client = _client("custom", "deepseek-v4-flash")
    payload = _sent_payload(client, [{"role": "user", "content": "hi"},
                                     _assistant_message()])
    assistant = [m for m in payload["messages"] if m.get("tool_calls")][0]
    assert "extra_content" not in assistant["tool_calls"][0]
    assert assistant["tool_calls"][0]["function"] == {"name": "get_time", "arguments": "{}"}


def test_outgoing_payload_keeps_extension_for_gemini_behind_a_router():
    client = _client("openrouter", "google/gemini-4-neon")
    payload = _sent_payload(client, [{"role": "user", "content": "hi"},
                                     _assistant_message()])
    assistant = [m for m in payload["messages"] if m.get("tool_calls")][0]
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SIGNATURE


def test_extension_owner_map_covers_google_extra_content():
    assert TOOL_CALL_EXTENSION_OWNERS["extra_content"] == "google"


def test_non_streaming_response_keeps_tool_call_extensions():
    """The non-streaming transport needs no rewrite: the JSON body passes through."""
    client = _client("google-gemini", "gemini-4-neon")
    body = {
        "id": "chatcmpl-test",
        "model": "gemini-4-neon",
        "choices": [{"index": 0, "finish_reason": "tool_calls",
                     "message": {"role": "assistant", "content": "",
                                 "tool_calls": [_tool_call()]}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }
    with patch("backend.llm_client.requests.post", return_value=_response(body)), \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "hi"}],
                                        tools=[{"type": "function",
                                                "function": {"name": "get_time"}}],
                                        max_tokens=32)

    assert result["success"] is True, result
    calls = client.extract_tool_calls(result)
    assert calls[0]["extra_content"]["google"]["thought_signature"] == SIGNATURE


# ── chat DB round-trip ──────────────────────────────────────────────────────

def _chat_db(tmp_path):
    chat = AgentChatDB.__new__(AgentChatDB)
    chat.agent_id = "tool-call-extension-test"
    chat.db_path = str(tmp_path / "chat.db")
    chat._conn = None
    chat._lock = threading.Lock()
    chat._init_tables()
    return chat


def test_chat_db_roundtrip_preserves_tool_call_extensions(tmp_path):
    chat = _chat_db(tmp_path)
    tool_calls = [_tool_call()]
    chat.add_chat_message("s1", "assistant", "", tool_calls=tool_calls)

    row = chat.get_session_messages("s1")[0]
    assert row["tool_calls"] == tool_calls
    assert row["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SIGNATURE


def test_legacy_row_without_extensions_replays_exactly_as_before(tmp_path):
    chat = _chat_db(tmp_path)
    legacy = [_tool_call(with_extension=False)]
    chat.add_chat_message("s1", "assistant", "", tool_calls=legacy)

    row = chat.get_session_messages("s1")[0]
    assert row["tool_calls"] == legacy
    assert all("extra_content" not in call for call in row["tool_calls"])


def test_chat_db_does_not_raise_on_a_non_serializable_extension(tmp_path):
    chat = _chat_db(tmp_path)
    sentinel = object()
    tool_calls = [{"id": "call_1", "type": "function",
                   "function": {"name": "get_time", "arguments": "{}"},
                   "x_vendor_blob": sentinel}]
    # Must not raise: losing the message would lose the whole tool-call record.
    chat.add_chat_message("s1", "assistant", "", tool_calls=tool_calls)
    assert chat.get_session_messages("s1")[0]["tool_calls"][0]["x_vendor_blob"]


# ── history reconstruction ──────────────────────────────────────────────────

def test_build_message_entry_replays_tool_call_extensions_verbatim():
    from backend.agent_runtime.context import build_message_entry

    msg = {"role": "assistant", "content": "", "tool_calls": [_tool_call()],
           "metadata": None}
    entry = build_message_entry(msg, {"video_enabled": False, "audio_enabled": False})
    assert entry["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SIGNATURE


# ── hermetic end-to-end through run_tool_loop ───────────────────────────────

def _sse(obj):
    return ("data: " + json.dumps(obj) + "\n\n").encode()


def _sse_chunk(delta, finish=None):
    return _sse({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


class _FakeOpenAICompatibleServer:
    """Local server that answers a two-request tool turn.

    Request 1 (stream) returns one tool call carrying the signature, request 2
    asserts the replayed history still has it, then streams a final answer.
    """

    def __init__(self):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):    # keep the test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append(body)
                if len(outer.requests) == 1:
                    frames = [
                        _sse_chunk({"role": "assistant", "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_time", "arguments": "{}"},
                            "extra_content": {"google": {"thought_signature": SIGNATURE}},
                        }]}),
                        _sse_chunk({}, finish="tool_calls"),
                        b"data: [DONE]\n\n",
                    ]
                else:
                    frames = [
                        _sse_chunk({"role": "assistant", "content": "All good."}),
                        _sse_chunk({}, finish="stop"),
                        b"data: [DONE]\n\n",
                    ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for frame in frames:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(frame), frame))
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def fake_provider():
    server = _FakeOpenAICompatibleServer()
    yield server
    server.close()


def test_loop_replays_gemini_signature_and_finishes_without_fallback(fake_provider):
    from backend.event_stream import event_stream
    from backend.agent_runtime import llm_loop

    config = {
        "provider": "google-gemini",
        "base_url": fake_provider.base_url,
        "api_key": "",
        "model_name": "gemini-4-neon",
        "timeout": 15,
        "thinking": False,
        "thinking_budget": 0,
        "max_tokens": 64,
        "temperature": None,
        "api_format": "openai",
        "adapter_key": "openai.chat_completions.v1",
    }
    with patch("models.db.db.resolve_model_config", lambda cfg: dict(cfg)), \
         patch.object(LLMClient, "_get_cached_setting", lambda self, *a, **k: None):
        client = LLMClient(model_config=config)

    agent = {"id": "tool-call-extension-agent", "name": "Test", "model": None,
             "send_intermediate_responses": False, "summarize_threshold": 0}
    context = {"user_id": "user", "channel_id": "channel", "is_super": False,
               "agent_state": None}
    database = MagicMock()
    database.get_setting.side_effect = lambda key, default=None: default or "0"
    database.get_agent_default_model.return_value = None
    database.get_agent_model.return_value = None
    database.get_agent_state.return_value = None
    database.get_agent_fallback_model.return_value = None
    database.get_summary.return_value = None
    registry = MagicMock()
    registry.get_builtin_executor.return_value = None
    registry.get_real_executor.return_value = lambda name, args: {"time": "12:00"}
    events = []

    with patch.object(llm_loop, "db", database), \
         patch.object(llm_loop, "tool_registry", registry), \
         patch.object(llm_loop, "llm_client", client), \
         patch.object(event_stream, "emit",
                      side_effect=lambda name, payload: events.append(name)), \
         patch("backend.llm_client.log_api_call"):
        result, _, _ = llm_loop.run_tool_loop(
            agent=agent,
            agent_context=context,
            messages=[{"role": "system", "content": "system"},
                      {"role": "user", "content": "what time is it?"}],
            tools=[{"type": "function", "function": {"name": "get_time"}}],
            session_id="tool-call-extension-session",
            llm_lock=threading.Lock(),
            stop_event=threading.Event(),
            session_skill_mds={},
            session_skill_tools={},
            llm_log_path=None,
        )

    assert result == "All good."
    assert len(fake_provider.requests) == 2, fake_provider.requests

    replayed = [m for m in fake_provider.requests[1]["messages"] if m.get("tool_calls")]
    assert replayed, fake_provider.requests[1]["messages"]
    assert replayed[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SIGNATURE
    assert "llm_fallback" not in events
