"""Check what the application exposes to usage observers."""
import json
from unittest.mock import patch

from backend.event_stream import event_stream
from backend.llm_usage_events import record_llm_usage, usage_context


def test_usage_event_reports_counts_without_request_or_reply_content():
    with patch.object(event_stream, "emit") as emit:
        record_llm_usage(
            model="example", prompt_tokens=10, cached_tokens=6, completion_tokens=2,
            duration_ms=123, messages=[{"role": "user", "content": "private-prompt"}],
            tools=[{"type": "function", "function": {"name": "private-tool"}}],
            response_text="private-reply",
        )

    emit.assert_called_once()
    name, record = emit.call_args.args
    assert name == "llm_usage"
    assert "private-" not in json.dumps(record)
    assert record["duration_ms"] == 123
    assert record["cached_tokens"] == 6
    assert record["total_tokens"] == 12


def test_usage_context_does_not_leak_session_across_calls():
    with patch.object(event_stream, "emit") as emit:
        with usage_context("agent", agent_id="agent-a", session_id="session-a"):
            record_llm_usage(model="example")
            with usage_context("agent", agent_id="agent-b", session_id="session-b"):
                record_llm_usage(model="example")
            record_llm_usage(model="example")
        record_llm_usage(model="example")

    records = [call.args[1] for call in emit.call_args_list]
    assert [(record["agent_id"], record["session_id"]) for record in records] == [
        ("agent-a", "session-a"), ("agent-b", "session-b"),
        ("agent-a", "session-a"), (None, None),
    ]
