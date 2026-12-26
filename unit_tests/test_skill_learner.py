"""Coverage for the skill learner's gates and reporting (backend/agent_runtime/skill_learner.py)."""
import pytest

from backend import agent_oneshot, ephemeral_sessions
from backend.agent_runtime import skill_learner
from backend.tools import _workspace, write_file, use_skill
from models.db import db

OK = {"exit_code": 0}
LONG_TRACE = [{"tool": "bash", "args": {"script": "ls"}, "result": OK}] * 5


class InlineThread:
    """Runs the learner in the calling thread so a test can assert on its effects."""

    def __init__(self, target, daemon=None):
        self._target = target

    def start(self):
        self._target()


class _FakeChatlogManager:
    """Stub for ``models.chatlog.chatlog_manager`` returning a fixed last entry."""

    def __init__(self, last_entry=None):
        self._last_entry = last_entry

    def get(self, agent_id, session_id):
        return self

    def get_last_entry(self, types=None):
        return self._last_entry


@pytest.fixture
def learner(monkeypatch):
    """Wire the learner to fakes; returns a dict the test can inspect and steer."""
    state = {"learned": [], "notes": [], "agent": {"id": "agent-a", "learned_skills_enabled": 1}}
    monkeypatch.setattr(db, "get_agent", lambda agent_id: state["agent"])
    monkeypatch.setattr(ephemeral_sessions, "is_memory_blocked", lambda session_id: False)
    monkeypatch.setattr(skill_learner, "_learn", lambda *args: state["learned"].append(args))
    monkeypatch.setattr(skill_learner, "_note",
                        lambda agent_id, session_id, user, text, **meta: state["notes"].append(meta))
    monkeypatch.setattr(skill_learner.threading, "Thread", InlineThread)
    monkeypatch.setattr(skill_learner, "_running", set())
    monkeypatch.setattr(skill_learner, "_last_run", {})
    return state


def _event(**overrides):
    return {"agent_id": "agent-a", "session_id": "s1", "external_user_id": "web",
            "tool_trace": LONG_TRACE, "response": "done", "is_error": False, **overrides}


def test_long_turn_triggers_the_learner(learner):
    skill_learner.on_turn_complete(_event())
    assert len(learner["learned"]) == 1


def test_error_then_success_triggers_even_when_short(learner):
    trace = [{"tool": "bash", "args": {}, "result": {"error": "boom"}},
             {"tool": "bash", "args": {}, "result": OK}]
    skill_learner.on_turn_complete(_event(tool_trace=trace))
    assert len(learner["learned"]) == 1


@pytest.mark.parametrize("overrides", [
    {"tool_trace": LONG_TRACE[:2]},                              # too short, no errors
    {"is_error": True},
    {"external_user_id": "__agent__oneshot__skilllearner_1"},    # the learner's own session
])
def test_turns_that_must_not_trigger(learner, overrides):
    skill_learner.on_turn_complete(_event(**overrides))
    assert learner["learned"] == []


def test_feature_off_or_sub_agent_does_nothing(learner):
    learner["agent"] = {"id": "agent-a", "learned_skills_enabled": 0}
    skill_learner.on_turn_complete(_event())
    learner["agent"] = None   # sub-agents have no agents row
    skill_learner.on_turn_complete(_event())
    assert learner["learned"] == []


def test_cooldown_blocks_a_second_run(learner):
    skill_learner.on_turn_complete(_event())
    skill_learner.on_turn_complete(_event())
    assert len(learner["learned"]) == 1


def test_monitor_triggered_turn_is_skipped(learner):
    skill_learner.on_turn_complete(_event(
        trigger_metadata={"monitor_id": "mon-1", "monitor_state": "fired"}))
    assert learner["learned"] == []
    assert learner["notes"] == []


def test_monitor_injected_user_entry_is_skipped(learner, monkeypatch):
    monkeypatch.setattr("models.chatlog.chatlog_manager", _FakeChatlogManager(
        {"content": "hello", "metadata": {"monitor_id": "mon-1"}}))
    skill_learner.on_turn_complete(_event())
    assert learner["learned"] == []
    assert learner["notes"] == []


def test_monitor_content_fallback_is_skipped(learner, monkeypatch):
    monkeypatch.setattr("models.chatlog.chatlog_manager", _FakeChatlogManager(
        {"content": "[SYSTEM/MONITOR] Monitor fired on dl_spark.log", "metadata": {}}))
    skill_learner.on_turn_complete(_event())
    assert learner["learned"] == []
    assert learner["notes"] == []


def test_legacy_monitor_prefix_fallback_is_skipped(learner, monkeypatch):
    # Entries stored before the tag was renamed to [SYSTEM/MONITOR].
    monkeypatch.setattr("models.chatlog.chatlog_manager", _FakeChatlogManager(
        {"content": "[MONITOR] Monitor fired on dl_spark.log", "metadata": {}}))
    skill_learner.on_turn_complete(_event())
    assert learner["learned"] == []
    assert learner["notes"] == []


def test_skipped_monitor_turn_does_not_consume_cooldown(learner):
    skill_learner.on_turn_complete(_event(
        trigger_metadata={"monitor_id": "mon-1", "monitor_state": "fired"}))
    assert learner["learned"] == []
    skill_learner.on_turn_complete(_event())
    assert len(learner["learned"]) == 1


def test_user_request_is_passed_into_learn(learner, monkeypatch):
    monkeypatch.setattr("models.chatlog.chatlog_manager", _FakeChatlogManager(
        {"content": "make a pdf", "metadata": {}}))
    skill_learner.on_turn_complete(_event())
    assert len(learner["learned"]) == 1
    # _learn signature: (agent, session_id, external_user_id, user_request, tool_trace, response)
    assert learner["learned"][0][3] == "make a pdf"


def test_inline_edit_of_a_learned_skill_is_reported(learner, monkeypatch):
    monkeypatch.setattr(skill_learner.learned_skills, "validate_written_skill", lambda agent, sid: None)
    trace = [{"tool": "str_replace", "args": {"file_path": "/_self/skills/make-pdf/SYSTEM.md"}, "result": {"result": "success"}},
             {"tool": "write_file", "args": {"file_path": "/_self/skills/broken/SYSTEM.md"}, "result": {"error": "denied"}},
             {"tool": "write_file", "args": {"file_path": "/_self/kb/note.md"}, "result": {"result": "success"}}]
    skill_learner.on_turn_complete(_event(tool_trace=trace))
    assert learner["notes"] == [{"stage": "saved", "id": "make-pdf"}]


@pytest.mark.parametrize("filename", ["SYSTEM.md", "SKILL.md"])
def test_sandbox_inline_instructions_become_loadable(learner, monkeypatch, tmp_path, filename):
    monkeypatch.setattr(_workspace, "_sim_agents_dir", lambda agent: str(tmp_path))
    agent = learner["agent"]
    agent["sandbox_enabled"] = 1
    args = {"file_path": f"/_self/skills/browser_demo/{filename}", "content": "Open the browser."}
    result = write_file.execute(agent, args)
    assert result["result"] == "success"
    skill_learner.on_turn_complete(_event(tool_trace=[
        {"tool": "write_file", "args": args, "result": result}]))
    assert learner["notes"] == [{"stage": "saved", "id": "browser_demo"}]
    assert use_skill.execute(agent, {"id": "browser_demo"})["system_md"] == args["content"]


def test_inline_invalid_manifest_is_reported_and_preserved(learner, monkeypatch, tmp_path):
    monkeypatch.setattr(_workspace, "_sim_agents_dir", lambda agent: str(tmp_path))
    folder = tmp_path / "agent-a" / "skills" / "draft"
    folder.mkdir(parents=True)
    (folder / "SYSTEM.md").write_text("Instructions")
    (folder / "skill.json").write_text("{")
    skill_learner.on_turn_complete(_event(tool_trace=[
        {"tool": "write_file", "args": {"file_path": "/_self/skills/draft/skill.json"},
         "result": {"result": "success"}}]))
    assert learner["notes"] == [{"stage": "invalid", "id": "draft"}]
    assert (folder / "skill.json").read_text() == "{"


def test_background_learner_completes_missing_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr(_workspace, "_sim_agents_dir", lambda agent: str(tmp_path))
    agent = {"id": "agent-a", "sandbox_enabled": 1, "learned_skills_enabled": 1}
    notes = []
    monkeypatch.setattr(skill_learner, "_note", lambda *args, **meta: notes.append(meta))
    monkeypatch.setattr(skill_learner, "_decide", lambda *args: "create")

    def ask(*args, **kwargs):
        result = write_file.execute(agent, {"file_path": "/_self/skills/draft/SYSTEM.md",
                                           "content": "Instructions"})
        assert result["result"] == "success"
        return {"success": True, "reply": "DONE"}

    monkeypatch.setattr(agent_oneshot, "ask", ask)
    skill_learner._learn(agent, "s1", "web", "task", LONG_TRACE, "done")
    assert notes[-1] == {"stage": "created", "id": "draft"}
    assert skill_learner.learned_skills.validate(agent, "draft") is None


def _run_learn(monkeypatch, *, decision, write=None, reply=None, purge=None):
    """Run _learn with a fake one-shot; `write` mutates the fake skill listing.

    `purge` replaces learned_skills.purge_expired (a no-op by default), so the
    learner never touches a real agent's skills directory.
    """
    skills = {"old": 1.0}
    notes, asked = [], []

    def fake_ask(agent_id, message, **kwargs):
        asked.append(message)
        if write:
            write(skills)
        return reply or {"success": True, "reply": "DONE"}

    monkeypatch.setattr(skill_learner, "_decide", lambda *args: decision)
    monkeypatch.setattr(agent_oneshot, "ask", fake_ask)
    monkeypatch.setattr(skill_learner.learned_skills, "list_skills",
                        lambda agent, include_invalid=False: [
                            {"id": sid, "updated_at": mtime, "brief": "", "description": ""}
                            for sid, mtime in skills.items()])
    monkeypatch.setattr(skill_learner.learned_skills, "validate_written_skill", lambda agent, sid: None)
    monkeypatch.setattr(skill_learner.learned_skills, "purge_expired",
                        purge or (lambda agent, keep=(), now=None: []))
    monkeypatch.setattr(skill_learner, "_note",
                        lambda agent_id, session_id, user, text, **meta: notes.append(meta))
    skill_learner._learn({"id": "agent-a"}, "s1", "web", "make a pdf", LONG_TRACE, "done")
    return notes, asked


def test_decision_skip_makes_no_llm_call_and_no_notes(monkeypatch):
    notes, asked = _run_learn(monkeypatch, decision="skip")
    assert notes == [] and asked == []


def test_created_and_updated_skills_are_reported(monkeypatch):
    def write(skills):
        skills["old"] = 2.0
        skills["make-pdf"] = 2.0

    notes, asked = _run_learn(monkeypatch, decision=None, write=write)

    assert notes == [{"stage": "reviewing"}, {"stage": "updated", "id": "old"},
                     {"stage": "created", "id": "make-pdf"}]
    assert "make a pdf" in asked[0] and "/_self/skills/<skill_id>/" in asked[0]


def test_no_change_and_failure_are_reported(monkeypatch):
    notes, _ = _run_learn(monkeypatch, decision="create")
    assert notes[-1] == {"stage": "none"}
    notes, _ = _run_learn(monkeypatch, decision="create",
                          reply={"success": False, "error": "timed out"})
    assert notes[-1] == {"stage": "failed"}


def test_new_skill_triggers_expiry_purge_keeping_touched_skills(monkeypatch):
    purges = []

    def write(skills):
        skills["old"] = 2.0
        skills["make-pdf"] = 2.0

    _run_learn(monkeypatch, decision=None, write=write,
               purge=lambda agent, keep=(), now=None: purges.append(sorted(keep)) or [])
    assert purges == [["make-pdf", "old"]]


def test_updating_a_skill_does_not_purge(monkeypatch):
    def write(skills):
        skills["old"] = 2.0

    notes, _ = _run_learn(monkeypatch, decision=None, write=write,
                          purge=lambda *a, **k: pytest.fail("must not purge on update"))
    assert notes[-1] == {"stage": "updated", "id": "old"}


def test_purge_failure_does_not_break_the_review(monkeypatch):
    def write(skills):
        skills["make-pdf"] = 2.0

    def boom(agent, keep=(), now=None):
        raise RuntimeError("disk gone")

    notes, _ = _run_learn(monkeypatch, decision=None, write=write, purge=boom)
    assert notes[-1] == {"stage": "created", "id": "make-pdf"}
