"""
Unit tests for ``resolve_kb_agent_id`` and the ``kb_agent_id`` session field.

Ephemeral sub-agent / explorer / organizer rooms store a *logical* agent id
(e.g. ``agent-a_organizer_2``) that has no row in the ``agents`` table.  Every
KB-backed lookup (``/kb-graph``, ``/kb/<slug>.md``, ``/avatar``) therefore
404s for those rooms, which is why ``[[wiki links]]`` never rendered a preview
in the ``/sessions`` chat panel.  ``resolve_kb_agent_id`` maps such an id back
to the real agent that owns the knowledge base.
"""

import os
import sys
import threading
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.chat import AgentChatDB, agent_chat_manager
from models.db import db
from models.mixins.chat_delegation import resolve_kb_agent_id


# ---------------------------------------------------------------------------
# Pure resolution rules (no DB involved)
# ---------------------------------------------------------------------------

class TestResolveKbAgentIdSyntactic:
    """Without an ``agent_exists`` probe the helper is purely syntactic."""

    @pytest.mark.parametrize("logical,parent", [
        ("agent-a_organizer_2", "agent-a"),
        ("agent-a_organizer_10", "agent-a"),
        ("agent-c_sub_2", "agent-c"),
        ("agent-c_sub_1", "agent-c"),
        ("agent-b_explorer_1", "agent-b"),
        ("agent-b_explorer_42", "agent-b"),
    ])
    def test_reserved_suffix_is_stripped(self, logical, parent):
        assert resolve_kb_agent_id(logical) == parent

    def test_real_agent_id_returned_unchanged(self):
        assert resolve_kb_agent_id("agent-a") == "agent-a"
        assert resolve_kb_agent_id("agent-b") == "agent-b"

    @pytest.mark.parametrize("odd_id", [
        "foo_organizer_x",   # suffix is not numeric
        "foo_organizer_",    # missing suffix digits
        "foo_organizer",     # no numeric suffix at all
        "foo",               # plain id
        "foo_sub",           # reserved word without digits
        "sub_1",             # nothing left after stripping
        "foo_bar_baz_1",     # no reserved keyword
    ])
    def test_unknown_or_malformed_ids_returned_unchanged(self, odd_id):
        assert resolve_kb_agent_id(odd_id) == odd_id

    @pytest.mark.parametrize("empty", [None, ""])
    def test_empty_input_passes_through(self, empty):
        assert resolve_kb_agent_id(empty) == empty


class TestResolveKbAgentIdWithProbe:
    """With an ``agent_exists`` probe the parent must itself be a real agent."""

    def test_ephemeral_id_maps_to_existing_parent(self):
        real = {"agent-a", "agent-b"}
        assert resolve_kb_agent_id("agent-a_organizer_2",
                                   agent_exists=lambda a: a in real) == "agent-a"

    def test_ephemeral_id_with_missing_parent_kept_unchanged(self):
        real = {"agent-b"}
        assert resolve_kb_agent_id("agent-a_organizer_2",
                                   agent_exists=lambda a: a in real) == "agent-a_organizer_2"

    def test_real_agent_id_short_circuits(self):
        real = {"agent-a"}
        assert resolve_kb_agent_id("agent-a", agent_exists=lambda a: a in real) == "agent-a"

    def test_non_ephemeral_id_never_probed(self):
        calls = []

        def probe(aid):
            calls.append(aid)
            return False

        assert resolve_kb_agent_id("plain_agent", agent_exists=probe) == "plain_agent"
        assert calls == ["plain_agent"]


# ---------------------------------------------------------------------------
# Session payload integration
# ---------------------------------------------------------------------------

def _make_chat_db(agent_id, tmp_path):
    """Create an isolated per-agent chat DB and register it with the manager."""
    chat = AgentChatDB.__new__(AgentChatDB)
    chat.agent_id = agent_id
    chat.db_path = str(tmp_path / f"{agent_id}_chat.db")
    chat._conn = None
    chat._lock = threading.Lock()
    chat._init_tables()
    agent_chat_manager._dbs[agent_id] = chat
    return chat


@pytest.fixture
def db_env(tmp_path):
    """Point the singleton DB at a temp file and register a real ``agent-a`` agent."""
    original_path = db.db_path
    db.db_path = str(tmp_path / "main.sqlite")
    db._tls.conn = None
    db._init_tables()

    aid = f"agent-a_{uuid.uuid4().hex[:8]}"
    db.create_agent({"id": aid, "name": "Agent A", "system_prompt": "You are a test bot."})
    _make_chat_db(aid, tmp_path)

    yield aid

    chat = agent_chat_manager._dbs.pop(aid, None)
    if chat is not None:
        chat.close()
    db._tls.conn = None
    db.db_path = original_path


class TestSessionKbAgentId:
    def test_ephemeral_session_resolves_to_parent_agent(self, db_env):
        # The sub-agent room stores a logical agent id; its rows live in the
        # parent's chat DB (db_agent_id).
        sid = db.get_or_create_session(f"{db_env}_organizer_2", "user1",
                                       db_agent_id=db_env)
        session = db.get_session_with_details(sid)
        assert session is not None
        assert session["agent_id"] == f"{db_env}_organizer_2"
        assert session["kb_agent_id"] == db_env

    def test_normal_session_kb_agent_id_is_its_own_agent_id(self, db_env):
        sid = db.get_or_create_session(db_env, "user2")
        session = db.get_session_with_details(sid)
        assert session is not None
        assert session["kb_agent_id"] == session["agent_id"] == db_env

    def test_session_list_rows_carry_kb_agent_id(self, db_env):
        db.get_or_create_session(f"{db_env}_sub_1", "user3", db_agent_id=db_env)
        db.get_or_create_session(db_env, "user4")
        rows, total = db.get_all_sessions(limit=50)
        assert total >= 2
        by_agent = {r["agent_id"]: r["kb_agent_id"] for r in rows}
        assert by_agent.get(f"{db_env}_sub_1") == db_env
        assert by_agent.get(db_env) == db_env

# ---------------------------------------------------------------------------
# Frontend wiring (static assertions — the /sessions page ships as a template)
# ---------------------------------------------------------------------------

_TEMPLATE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "templates", "sessions.html",
)


def _template_src():
    with open(_TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def test_sessions_template_uses_kb_agent_id_for_wiki_link_preview():
    src = _template_src()
    # The wiki-link handler must resolve KB documents against the resolved
    # KB owner, never against the session's logical agent id.
    assert "let currentKbAgentId = null;" in src
    assert "currentKbAgentId = s.kb_agent_id || s.agent_id || null;" in src
    assert "encodeURIComponent(currentKbAgentId) + '/kb-graph'" in src
    assert "encodeURIComponent(currentKbAgentId) + '/kb/'" in src


def test_sessions_template_avatars_fall_back_to_kb_agent_id():
    src = _template_src()
    assert "const avatarAgent = s.kb_agent_id || s.agent_id;" in src
    assert "const hdrAvatarAgent = s.kb_agent_id || s.agent_id;" in src
