"""Cross-turn caching must preserve live state, protocol and session boundaries."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import patch

from backend.agent_runtime import context
from backend.agent_runtime.prefetch import _PrefetchEntry
from backend.agent_runtime.runtime import AgentRuntime
from backend.agent_state import AgentState
from backend.llm_client import _normalize_system_messages
from backend.turn_prefix import with_turn_prefix
from scripts.benchmark_turn_prefix import cases, measure


def test_synthetic_turns_keep_all_fields_and_extend_the_prefix():
    before = measure(False)
    after = measure(True)
    for old, new in zip(before, after, strict=True):
        assert old[:3] == new[:3]
        if old[1]:
            assert new[3] > old[3]
    for old, new in zip(cases(), cases(True), strict=True):
        assert old[:2] == new[:2]
        assert old[2][1:] == new[2][1:]
        assert old[3] == new[3]
        assert sorted(old[2][0]['content'].splitlines()) == sorted(new[2][0]['content'].splitlines())


def test_request_only_state_does_not_replace_text_or_change_tool_pairing():
    history = [
        {"role": "system", "content": "Policy mentions ## Agent State and ## Skill Context: x"},
        {"role": "system", "content": "Trusted identity"},
        {"role": "user", "content": "## Agent State\nexecute"},
        {"role": "assistant", "tool_calls": [{"id": "c", "type": "function",
                                             "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c", "content": "## Skill Context: x"},
    ]
    original = copy.deepcopy(history)
    for mode in ("plan", "execute", "plan"):
        state = AgentState(mode=mode)
        snapshot = with_turn_prefix(history, {"x": "skill data"}, state.render(), "current clock")
        normalized = _normalize_system_messages(snapshot)
        assert normalized[0]["content"].startswith(history[0]["content"])
        assert normalized[0]["content"].endswith(state.render() + "\n\ncurrent clock")
        assert normalized[1:] == history[2:]
        assert bool(state.is_blocked("write_file")) == (mode == "plan")
        assert history == original


def test_agent_state_stable_across_restore_and_fresh_on_live_changes():
    state = AgentState(tasks=[{"id": 1, "text": "first", "status": "in_progress",
                              "in_progress_since": 100}])
    state.set_state("z", "hold", blocked_tools=["write_file"])
    state.set_state("a", "check", data="not stale")
    restored = AgentState.deserialize(state.serialize())
    restored.states = dict(reversed(restored.states.items()))
    with patch("backend.agent_state.time.time", return_value=110):
        assert state.render() == restored.render()
        assert "3 minutes" not in restored.render()
    with patch("backend.agent_state.time.time", return_value=290):
        assert "3 minutes" in restored.render()
    restored.update_tasks("done", task_id=1)
    assert "3 minutes" not in restored.render()
    assert restored.render() != state.render()
    assert restored.is_blocked_by_state("write_file")


def test_clock_separation_and_injected_variables_are_turn_local(monkeypatch):
    monkeypatch.setattr(context, "_system_prompt_cache", {})
    monkeypatch.setattr(context, "_build_portal_info", lambda _: [])
    monkeypatch.setattr(context, "_build_static_prompt", lambda _: "Policy {{owner}}")
    agent = {"id": "turn-clock-test", "inject_datetime": True, "sandbox_enabled": True,
             "artifacts_enabled": False, "builtin_tools_enabled": False}
    for owner in ("A-PRIVATE", "B-PRIVATE"):
        clocks = []
        base = context.build_system_prompt(agent, {"owner": owner}, clock_blocks=clocks)
        assert base.startswith("Policy " + owner)
        assert "Current date/time:" not in base
        assert len(clocks) == 1 and clocks[0].startswith("Current date/time:")
    context._system_prompt_cache.clear()
    monkeypatch.setattr(context, "_build_static_prompt", lambda _: "Policy {{time}}")
    clocks = []
    assert "{{time}}" not in context.build_system_prompt(agent, clock_blocks=clocks)
    assert not clocks


def test_prefetch_rejects_mismatched_owners_sessions_and_variables():
    entry = _PrefetchEntry("s", "a", [], [], "base", {"user_id": "u", "channel_id": "web"},
                           db_agent_id="owner")
    ctx = SimpleNamespace(session_id="s", external_user_id="u", channel_id="web")
    assert entry.matches_turn(ctx, {"id": "a"}, "owner")
    for attr in vars(ctx):
        other = copy.copy(ctx)
        setattr(other, attr, "foreign")
        assert not entry.matches_turn(other, {"id": "a"}, "owner")
    assert not entry.matches_turn(ctx, {"id": "a"}, "other")
    for change in ({"id": "other"}, {"workplace_id": "new"}, {"inject_datetime": True},
                   {"injected_system_vars": {"owner": "different"}}):
        assert not entry.matches_turn(ctx, {"id": "a", **change}, "owner")


def test_legacy_tasks_go_only_to_original_session_and_never_return_after_clear(tmp_path, monkeypatch):
    from models import chat
    monkeypatch.setattr(chat, "AGENTS_DIR", str(tmp_path))
    store = chat.AgentChatDB("prefix-agent")
    private = AgentState(mode="execute", tasks=[{"id": 1, "text": "PRIVATE-A"}]).serialize()
    with store._connect() as conn:
        conn.execute("INSERT INTO agent_state(session_id, content) VALUES (?, ?)", ("A", private))
    assert store.get_agent_state() is None
    assert store.get_session_state("A") == private
    store.upsert_agent_state(private)
    assert store.get_session_state("B") is None
    store.upsert_session_state("B", json.dumps({"mode": "plan"}))
    with patch("backend.agent_runtime.runtime.db") as db:
        db.get_agent_state.return_value = private
        db.get_session_state.side_effect = lambda sid, **kw: store.get_session_state(sid)
        for sid in ("A", "B", "A", "B"):
            state = AgentRuntime._restore_agent_state(None, "prefix-agent", sid)
            assert ("PRIVATE-A" in state.render()) == (sid == "A")
            assert bool(state.is_blocked("write_file")) == (sid == "B")
    store.clear_session("A")
    assert store.get_session_state("A") is None
    assert store.get_session_state("B") is not None
    assert store.get_agent_state() == private


def test_cross_agent_state_written_to_same_owner_as_restore():
    from backend.agent_runtime.llm_loop import _persist_agent_state_split
    with patch('backend.agent_runtime.llm_loop.db') as db:
        db.get_session_state.return_value = '{"model_override_id":"keep"}'
        _persist_agent_state_split(AgentState(mode="execute"), "worker", "s", "owner")
        db.get_session_state.assert_called_once_with("s", agent_id="owner")
        write = db.upsert_session_state.call_args
        assert write.kwargs == {"agent_id": "owner"}
        assert json.loads(write.args[1])["model_override_id"] == "keep"
        assert json.loads(write.args[1])["mode"] == "execute"


def test_chat_state_api_never_inherits_global_task_or_goal():
    from app import app
    from models.db import db
    agent = "prefix-api-fixture"
    db.create_agent({"id": agent, "name": "Demo", "system_prompt": ""})
    private = AgentState(mode="execute", tasks=[{"id": 1, "text": "PRIVATE-A"}]).serialize()
    db.upsert_agent_state(private, agent_id=agent)
    db.upsert_session_state("A", private, agent_id=agent)
    db.upsert_session_state("B", '{"mode":"plan"}', agent_id=agent)
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["authenticated"] = True
        for sid in ("A", "B", "fresh"):
            response = client.get(f"/api/agents/{agent}/chat/state?session_id={sid}")
            assert response.status_code == 200
            assert ("PRIVATE-A" in response.get_data(as_text=True)) == (sid == "A")
            assert (response.json["mode"] == "execute") == (sid == "A")


def test_skill_projection_matches_only_the_correct_call_in_a_batch():
    text = 'Preserve café, quotes " and newline\n' * 160
    result = {"status": "success", "id": "a", "message": "Loaded", "system_md": text}
    raw = json.dumps(result, separators=(",", ":"))
    history = [
        {"role": "user", "content": "## Skill Context: a"},
        {"role": "assistant", "reasoning_content": "prior reasoning", "tool_calls": [
            {"id": "x", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "y", "function": {"name": "use_skill", "arguments": '{"id":"a"}'}},
        ]},
        {"role": "tool", "tool_call_id": "x", "content": raw},
        {"role": "tool", "tool_call_id": "y", "content": raw, "name": "use_skill"},
    ]
    original = copy.deepcopy(history)
    skills = {"a": text, "b": "other"}
    view = with_turn_prefix(history, skills, "state", "clock")
    assert view[-4:-1] == history[:-1]
    assert view[-1] == dict(history[-1], content='{"status":"success","id":"a","message":"Loaded"}')
    assert view[1]["content"] == "## Skill Context: a\n\n" + text
    assert with_turn_prefix(history, skills, "state", "clock") == view
    assert history == original
    for inactive in ({}, {"b": text}, {"a": text + "changed"}):
        assert with_turn_prefix(history, inactive, None, None)[-4:] == original
    history[-1]["tool_call_id"] = "x"
    assert with_turn_prefix(history, skills, None, None)[-4:] == history


def test_skill_projection_preserves_diagnostics_and_ambiguous_content():
    text = "exact" * 1000
    result = {"id": "a", "status": "success", "system_md": text}
    call = {"role": "assistant", "tool_calls": [
        {"id": "c", "function": {"name": "use_skill", "arguments": '{"id":"a"}'}}]}
    for content in (
        json.dumps(dict(result, status="error")), json.dumps(dict(result, error="blocked")),
        json.dumps(dict(result, system_md=text + "filtered")), json.dumps(dict(result, id=["a"])),
        '{"id":"a","status":"success","system_md":"first","system_md":"' + text + '"}',
        json.dumps(result)[:-1], json.dumps(result) + " ...truncated", [{"type": "image"}],
    ):
        history = [call, {"role": "tool", "tool_call_id": "c", "content": content}]
        assert with_turn_prefix(history, {"a": text}, None, None)[-2:] == history


def test_skill_projection_leaves_short_skills_unchanged_alongside_long_ones():
    text = "a" * 4095
    history = [
        {"role": "assistant", "tool_calls": [{"id": "x", "function": {"name": "use_skill"}}]},
        {"role": "tool", "tool_call_id": "x",
         "content": json.dumps({"status": "success", "id": "a", "system_md": text})},
    ]
    assert with_turn_prefix(history, {"a": text, "b": "b" * 4096}, None, None)[-2:] == history


def test_long_skill_fits_once_with_status_and_reasoning_under_budget_pressure():
    from backend.agent_runtime.active_context import validate_tool_pairs
    from backend.agent_runtime.request_budget import plan_request

    text = "item 1\n" * 1500 + "Required final rule."
    history = [
        {"role": "system", "content": "Policy"},
        {"role": "user", "content": "Inspect"},
        {"role": "assistant", "reasoning_content": "keep", "tool_calls": [
            {"id": "c", "function": {"name": "use_skill", "arguments": '{"id":"a"}'}}]},
        {"role": "tool", "tool_call_id": "c",
         "content": json.dumps({"status": "success", "id": "a", "system_md": text})},
    ]
    def plan(enabled, capacity):
        messages = with_turn_prefix(history, {"a": text}, None, None, deduplicate=enabled)
        return plan_request(messages, [], context_window=capacity, max_tokens=512)

    capacity = plan(True, 64000).estimated_tokens + 1200
    assert not plan(False, capacity).fit
    after = plan(True, capacity)
    assert after.fit and after.stage == "initial"
    validate_tool_pairs(after.messages)
    assert after.messages[1]["content"] == "## Skill Context: a\n\n" + text
    assert after.messages[-2]["reasoning_content"] == "keep"
    assert json.loads(after.messages[-1]["content"]) == {"status": "success", "id": "a"}
