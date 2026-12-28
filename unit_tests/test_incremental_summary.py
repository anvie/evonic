"""Summary deltas, prompt prefix stability and privacy across both storage paths."""
import json
import threading
from unittest.mock import Mock

import pytest

from backend.agent_runtime import summarizer as s
from models.chatlog import _SUMMARY_COUNT_TYPES


def result(text="saved", finish="stop"):
    return {"success": True, "response": {"choices": [
        {"finish_reason": finish, "message": {"content": text}}]}}


@pytest.fixture
def io(monkeypatch, tmp_path):
    db, client, events = Mock(), Mock(), Mock()
    db.get_summary.return_value = None
    client.chat_completion.return_value = result()
    monkeypatch.setattr(s, "db", db)
    monkeypatch.setattr(s, "llm_client", client)
    monkeypatch.setattr(s, "_LOGS_DIR", str(tmp_path))
    monkeypatch.setattr("backend.event_stream.event_stream", events)
    return db, client.chat_completion, events.emit


def rows(*contents):
    return [dict(id=i, ts=i, type="user" if i % 2 else "final",
                 role="user" if i % 2 else "assistant", content=text)
            for i, text in enumerate(contents, 1)]


def run(source, records, tail=2):
    agent = {"id": "owner"}
    if source == "sqlite":
        s.db.get_message_count.return_value = len(records)
        s.db.get_session_messages.return_value = records
        s.db.get_messages_between.side_effect = lambda sid, lo, hi, **kw: records[lo:hi]
        return s._do_summarize_sqlite(agent, "session", threading.Lock(), 2, tail)
    log = Mock()
    log.get_all_for_session.return_value = records
    updated = s._do_summarize_jsonl(agent, "session", threading.Lock(), log, 2, tail, _SUMMARY_COUNT_TYPES)
    log.get_all_for_session.assert_called_once_with(types=_SUMMARY_COUNT_TYPES)
    log.count_entries.assert_not_called()
    log.get_entries_between_ts.assert_not_called()
    return updated


def test_default_rules_precede_all_live_fields_and_custom_order_is_unchanged():
    template = s._summary_template({})
    constraints = s._ENTITY_PRESERVATION_CLAUSE + s._LENGTH_CAP_CLAUSE
    assert template.index(constraints) < template.index("{current_datetime}")
    assert template.index(constraints) < template.index("{existing_summary_section}")
    assert template.count("{messages_text}") == 1
    custom = 'Custom {current_datetime} {messages_text} {existing_summary_section}'
    assert s._summary_template({"summarize_prompt": custom}) == custom + constraints


@pytest.mark.parametrize("source", ["jsonl", "sqlite"])
def test_repeat_keeps_raw_tail_and_new_pair_advances_once(io, source):
    db, call, event = io
    data = rows("old", "saved", "new task", "new answer")
    db.get_summary.return_value = dict(summary="previous facts", message_count=2,
                                       last_message_id=2, last_message_ts=2)
    assert not run(source, data)
    call.assert_not_called()
    db.upsert_summary.assert_not_called()
    event.assert_not_called()
    data = rows("old", "saved", "new task", "new answer", "raw question", "raw reply")
    assert run(source, data)
    prompt = call.call_args.kwargs["messages"][0]["content"]
    assert "previous facts" in prompt and "new task" in prompt and "new answer" in prompt
    assert "raw question" not in prompt and "USER: old" not in prompt
    assert call.call_count == 1
    write = db.upsert_summary.call_args
    assert write.kwargs["agent_id"] == "owner"
    assert write.kwargs.get("last_message_ts", write.args[2]) == 4
    assert write.args[3] == 4


@pytest.mark.parametrize("source", ["jsonl", "sqlite"])
def test_filtered_only_delta_never_rewrites_memory(io, source):
    db, call, event = io
    data = rows("private", "command", "raw question", "raw reply")
    data[0]["metadata"] = {"no_memory": True}
    data[1]["metadata"] = json.dumps({"slash_command": True})
    assert not run(source, data)
    call.assert_not_called()
    db.upsert_summary.assert_not_called()
    event.assert_not_called()


@pytest.mark.parametrize("source", ["jsonl", "sqlite"])
def test_mixed_chunks_exclude_private_data_from_prompt_focus_and_event(io, source, monkeypatch):
    db, call, event = io
    monkeypatch.setattr(s, "MAX_SUMMARIZE_BATCH", 2)
    compact = Mock(return_value="saved")
    monkeypatch.setattr(s, "compact_summary", compact)
    data = rows("hidden command", "hidden state", "order", "decision", "hidden note", "visible")
    data[0]["metadata"] = {"bash_exec": True}
    data[1]["metadata"] = {"agent_state": True}
    data[4]["metadata"] = '{"no_memory":true}'
    assert run(source, data)
    assert call.call_count == 1
    assert "decision" in str(call.call_args)
    assert "hidden" not in str((call.call_args, compact.call_args, event.call_args))
    assert "visible" in compact.call_args.kwargs["focus_text"]
    assert [m["content"] for m in event.call_args.args[1]["tail_messages"]] == ["visible"]
    assert db.upsert_summary.call_args.args[3] == 4


def test_recover_from_old_watermark_inside_tail(io):
    db, call, _ = io
    db.get_summary.return_value = dict(summary="facts", message_count=4, last_message_ts=4)
    assert run("jsonl", rows("one", "two", "three", "four", "fresh", "reply"), tail=4)
    assert "USER: fresh" in call.call_args.kwargs["messages"][0]["content"]
    assert db.upsert_summary.call_args.kwargs["last_message_ts"] == 6


def test_tied_timestamps_do_not_hide_a_raw_message(io):
    db, call, _ = io
    data = rows("one", "two", "three", "four", "raw", "reply")
    data[4]["ts"] = data[3]["ts"]
    assert run("jsonl", data)
    assert "USER: three" not in call.call_args.kwargs["messages"][0]["content"]
    assert db.upsert_summary.call_args.kwargs["last_message_ts"] == 2


@pytest.mark.parametrize("tied", [False, True])
def test_failed_chunk_never_advances_past_a_retryable_row(io, monkeypatch, tied):
    db, call, _ = io
    monkeypatch.setattr(s, "MAX_SUMMARIZE_BATCH", 2)
    call.side_effect = [result("first"), result("truncated", "length")]
    data = rows("one", "two", "three", "four", "raw", "reply")
    if tied:
        data[2]["ts"] = data[1]["ts"]
    assert run("jsonl", data) == (not tied)
    if tied:
        db.upsert_summary.assert_not_called()
    else:
        assert db.upsert_summary.call_args.kwargs["last_message_ts"] == 2


def test_guard_is_scoped_by_owner_and_rechecks_memory_flag(monkeypatch):
    active = {("another", "session")}
    guard, lock = threading.Lock(), threading.Lock()
    worker = Mock(return_value=True)
    monkeypatch.setattr(s, "_do_summarize", worker)
    monkeypatch.setattr("backend.ephemeral_sessions.is_memory_blocked", lambda _: False)
    assert not s.maybe_summarize({"id": "another"}, "session", guard, active, lock)
    assert s.maybe_summarize({"id": "owner"}, "session", guard, active, lock)
    monkeypatch.setattr("backend.ephemeral_sessions.is_memory_blocked", lambda _: True)
    assert not s.maybe_summarize({"id": "owner"}, "session", guard, active, lock)
    worker.assert_called_once()
    assert active == {("another", "session")}


@pytest.mark.parametrize("source", ["jsonl", "sqlite"])
@pytest.mark.parametrize("marker", ["privnt_notify", "no_memory_turn"])
def test_notification_replies_stay_out_of_memory_across_batches(io, source, marker, monkeypatch):
    db, call, event = io
    monkeypatch.setattr(s, "MAX_SUMMARIZE_BATCH", 1)
    data = rows("private brief", "private digest", "real question", "real answer", "private again", "private tail")
    for i in (0, 4):
        data[i]["metadata"] = json.dumps({"no_memory": True, marker: True})
    assert run(source, data)
    assert "real answer" in str(call.call_args_list)
    assert "private" not in str((call.call_args_list, event.call_args, db.upsert_summary.call_args))
    assert "metadata" not in data[1]
