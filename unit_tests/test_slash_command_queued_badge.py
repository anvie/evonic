"""Unit tests for slash command queued badge fix (task #1032).

Verifies that:
1. ``record_internal_event`` does NOT auto-attach turn_id to message_received events.
2. Turn-scoped events (turn_begin, response_chunk, etc.) still inherit current_turn_id.
3. Slash command echoes and done events carry explicit turn_id=None.
"""

import os
import tempfile

import pytest

import backend.realtime_store as realtime_module
from backend.realtime_store import RealtimeStore


@pytest.fixture
def store(monkeypatch):
    """Create a fresh RealtimeStore with a temp DB and monkeypatch the module singleton."""
    with tempfile.TemporaryDirectory() as tmpdir:
        local = RealtimeStore(os.path.join(tmpdir, "realtime.db"))
        monkeypatch.setattr(realtime_module, "realtime_store", local)
        yield local
        local.close()


def chat_events(store, session_id, agent_id):
    """Chat-channel events only (``chat`` streams also carry status/approval rows)."""
    rows = store.events_after(0, {"chat"}, session_id=session_id, agent_id=agent_id)
    return [r for r in rows if r["channel"] == "chat"]


def test_message_received_without_explicit_turn_id_gets_none(store):
    """A message_received event without explicit turn_id should NOT inherit current_turn_id."""
    # Simulate an active turn in the session.
    turn_id, created = store.queue_turn("agent-a", "session-a", None)
    assert created
    store.start_turn(turn_id)

    # Emit a message_received event (e.g., slash command echo) without turn_id.
    data = {
        "agent_id": "agent-a",
        "session_id": "session-a",
        "message": "/model gpt-4",
        "role": "user",
        "metadata": {"slash_command": True},
    }
    realtime_module.record_internal_event("message_received", data)

    # Retrieve the published event and verify turn_id is None.
    events = chat_events(store, "session-a", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    # The event should NOT have a turn_id field (or it should be None).
    assert payload.get("turn_id") is None


def test_turn_scoped_event_inherits_current_turn_id(store):
    """A turn-scoped event (e.g., turn_begin) should inherit current_turn_id."""
    # Create and start a turn.
    turn_id, created = store.queue_turn("agent-a", "session-b", None)
    assert created
    store.start_turn(turn_id)

    # Emit a turn_begin event without explicit turn_id.
    data = {
        "agent_id": "agent-a",
        "session_id": "session-b",
        "response": "",
    }
    realtime_module.record_internal_event("turn_begin", data)

    # Retrieve the published event and verify it has the current turn_id.
    events = chat_events(store, "session-b", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    assert payload.get("turn_id") == turn_id


def test_response_chunk_inherits_current_turn_id(store):
    """A response_chunk event should inherit current_turn_id."""
    turn_id, created = store.queue_turn("agent-a", "session-c", None)
    assert created
    store.start_turn(turn_id)

    data = {
        "agent_id": "agent-a",
        "session_id": "session-c",
        "chunk": "Hello",
    }
    realtime_module.record_internal_event("llm_response_chunk", data)

    events = chat_events(store, "session-c", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    assert payload.get("turn_id") == turn_id


def test_explicit_turn_id_none_suppresses_auto_attach(store):
    """An event with explicit turn_id=None should NOT inherit current_turn_id."""
    turn_id, created = store.queue_turn("agent-a", "session-d", None)
    assert created
    store.start_turn(turn_id)

    # Emit a message_received with explicit turn_id=None.
    data = {
        "agent_id": "agent-a",
        "session_id": "session-d",
        "message": "nudge text",
        "role": "user",
        "turn_id": None,  # Explicit suppression (goal_runtime pattern).
    }
    realtime_module.record_internal_event("message_received", data)

    events = chat_events(store, "session-d", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    assert payload.get("turn_id") is None


def test_slash_command_turn_complete_not_turn_scoped(store):
    """A turn_complete with slash_command=True should NOT inherit current_turn_id."""
    turn_id, created = store.queue_turn("agent-a", "session-e", None)
    assert created
    store.start_turn(turn_id)

    # Emit a turn_complete with slash_command=True (suppressed command).
    data = {
        "agent_id": "agent-a",
        "session_id": "session-e",
        "response": "Command suppressed.",
        "slash_command": True,
        "suppressed": True,
    }
    realtime_module.record_internal_event("turn_complete", data)

    events = chat_events(store, "session-e", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    # Should NOT have the running turn's id.
    assert payload.get("turn_id") is None


def test_non_turn_scoped_event_does_not_inherit(store):
    """Events outside _TURN_SCOPED_EVENTS (e.g., state:changed) should not inherit turn_id."""
    turn_id, created = store.queue_turn("agent-a", "session-f", None)
    assert created
    store.start_turn(turn_id)

    data = {
        "agent_id": "agent-a",
        "session_id": "session-f",
        "state": {"foo": "bar"},
    }
    realtime_module.record_internal_event("state:changed", data)

    events = chat_events(store, "session-f", "agent-a")
    assert len(events) == 1
    payload = events[0]["data"]
    assert payload.get("turn_id") is None