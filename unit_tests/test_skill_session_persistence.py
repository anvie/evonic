"""
Unit tests for lazy skill state persistence across turns in AgentRuntime.

Covers:
  - use_skill populates _session_skill_mds / _session_skill_tools
  - On the next turn, persisted tools are injected into the tool list
  - On the next turn, persisted SYSTEM.md is injected as a system message
  - unload_skill removes skill from session state
  - clear_session wipes skill state for that session
  - No injection when session state is empty
"""

import json
import os
import sys
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ─── Constants ───────────────────────────────────────────────────────────────

SKILL_ID = 'test_skill'
SKILL_SYSTEM_MD = '# Test Skill\nFollow this workflow carefully.'
SKILL_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'skill_tool_a',
        'parameters': {'type': 'object', 'properties': {}, 'required': []},
    }},
]

SESSION_ID = 'sess-test-001'
AGENT_ID = 'agent-test-001'

# ─── LLM response helpers ─────────────────────────────────────────────────────

def _llm_text(content='done'):
    return {
        'success': True,
        'response': {'choices': [{'message': {'content': content}}]},
    }


def _llm_tool_call(fn_name, args=None, cid='c1', content=''):
    return {
        'success': True,
        'response': {'choices': [{'message': {
            'content': content,
            'tool_calls': [{'id': cid, 'type': 'function',
                            'function': {'name': fn_name,
                                         'arguments': json.dumps(args or {})}}],
        }}]},
    }


# ─── Executor helpers ─────────────────────────────────────────────────────────

def _use_skill_executor():
    """Returns an executor that handles use_skill → injects SKILL_TOOLS + SKILL_SYSTEM_MD."""
    def executor(fn_name, args):
        if fn_name == 'use_skill':
            return {
                'id': SKILL_ID,
                'inject_tools': list(SKILL_TOOLS),  # fresh list — pop'd by runtime
                'system_md': SKILL_SYSTEM_MD,
                'status': 'loaded',
                'message': f'Skill {SKILL_ID} loaded',
            }
        return None
    return executor


def _unload_skill_executor():
    """Returns an executor that handles unload_skill."""
    def executor(fn_name, args):
        if fn_name == 'unload_skill':
            return {
                'id': SKILL_ID,
                'remove_tools': True,
                'message': f'Skill {SKILL_ID} unloaded',
            }
        return None
    return executor


# ─── Fixture ─────────────────────────────────────────────────────────────────

@pytest.fixture
def rt():
    """AgentRuntime with all external I/O mocked out.

    Patches are kept alive for the duration of the test via the yield.
    """
    import sys
    # test_tool_guard.py and test_llm_loop_recovery.py stub backend.agent_runtime
    # with a bare module (or one with a mock AgentRuntime).  Remove the stub and
    # all its cached submodules so the real package can be imported cleanly.
    if 'backend.agent_runtime' in sys.modules:
        ar_mod = sys.modules['backend.agent_runtime']
        ar_class = getattr(ar_mod, 'AgentRuntime', None)
        if not (ar_class is not None and isinstance(ar_class, type)):
            # Remove stub + all backend.agent_runtime.* submodules.  If submodules
            # stay in sys.modules, Python skips the "set parent attribute" step on
            # re-import, causing AttributeError when patch() traverses the dotted path.
            to_remove = [k for k in sys.modules
                         if k == 'backend.agent_runtime'
                         or k.startswith('backend.agent_runtime.')]
            for k in to_remove:
                del sys.modules[k]
            # Also reset the parent package attribute so that getattr(backend,
            # 'agent_runtime') returns the real module after re-import, not the stub.
            import backend as _bpkg
            if getattr(_bpkg, 'agent_runtime', None) is ar_mod:
                try:
                    delattr(_bpkg, 'agent_runtime')
                except AttributeError:
                    pass

    with patch('backend.agent_runtime.llm_loop.db') as _db, \
         patch('backend.agent_runtime.llm_loop.llm_client') as _llm, \
         patch('backend.agent_runtime.llm_loop.tool_registry') as _tr, \
         patch('backend.agent_runtime.context.SkillsManager'), \
         patch('backend.event_stream.event_stream'), \
         patch('backend.plugin_manager.check_tool_guards', return_value=None), \
         patch('backend.plugin_manager.run_message_interceptors', return_value=[]):

        _db.get_setting.side_effect = lambda key, default=None: default or '0'
        _db.add_chat_message.return_value = None
        _db.get_agent_model.return_value = None  # no agent model → use mocked llm_client
        _db.get_agent_default_model.return_value = None  # no custom model → use llm_client mock
        _tr.get_builtin_tools.return_value = []
        _tr.get_all_tool_defs.return_value = []
        _tr.get_builtin_executor.return_value = lambda fn, args: None
        _tr.get_real_executor.return_value = lambda fn, args: None
        # Prevent TypeError when llm_client.thinking_budget is compared with int
        _llm.thinking_budget = 0
        _llm.thinking = False

        from backend.agent_runtime import AgentRuntime
        runtime = AgentRuntime()
        runtime._mock_llm = _llm
        runtime._mock_tr = _tr
        yield runtime


# ─── Helper: run one turn ────────────────────────────────────────────────────

def _run_turn(rt, llm_responses, executor=None, session_id=SESSION_ID):
    """Drive one call to _run_tool_loop with controlled LLM responses."""
    rt._mock_llm.chat_completion.side_effect = llm_responses
    if executor is not None:
        rt._mock_tr.get_builtin_executor.return_value = executor
    agent = {'id': AGENT_ID}
    ctx = {
        'id': AGENT_ID, 'user_id': 'user-1', 'channel_id': None,
        'session_id': session_id, 'assigned_tool_ids': [], 'is_super': False,
    }
    return rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}], [], session_id)


# ─── Tests ───────────────────────────────────────────────────────────────────

class TestUseSkillWritesSessionState:
    """use_skill → session dicts are populated."""

    def test_system_md_stored_in_session(self, rt):
        _run_turn(rt, [_llm_tool_call('use_skill'), _llm_text()],
                  executor=_use_skill_executor())

        assert rt._session_skill_mds.get(SESSION_ID, {}).get(SKILL_ID) == SKILL_SYSTEM_MD

    def test_tool_defs_stored_in_session(self, rt):
        _run_turn(rt, [_llm_tool_call('use_skill'), _llm_text()],
                  executor=_use_skill_executor())

        stored = rt._session_skill_tools.get(SESSION_ID, {}).get(SKILL_ID, [])
        stored_names = [t.get('function', {}).get('name') for t in stored]
        assert 'skill_tool_a' in stored_names

    def test_second_use_skill_updates_stored_md(self, rt):
        """Re-loading a skill updates the stored SYSTEM.md."""
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: 'old content'}
        _run_turn(rt, [_llm_tool_call('use_skill'), _llm_text()],
                  executor=_use_skill_executor())

        assert rt._session_skill_mds[SESSION_ID][SKILL_ID] == SKILL_SYSTEM_MD


class TestSkillRestorationNextTurn:
    """Pre-populated session state → tools and SYSTEM.md appear in next turn."""

    def test_skill_tools_added_to_tool_list(self, rt):
        rt._session_skill_tools[SESSION_ID] = {SKILL_ID: list(SKILL_TOOLS)}

        captured_tools = []

        def capture_and_respond(*args, **kwargs):
            captured_tools.extend(kwargs.get('tools') or [])
            return _llm_text()

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        agent = {'id': AGENT_ID}
        ctx = {'id': AGENT_ID, 'user_id': 'u', 'channel_id': None,
               'session_id': SESSION_ID, 'assigned_tool_ids': [], 'is_super': False}
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}], [], SESSION_ID)

        tool_names = [t.get('function', {}).get('name') for t in captured_tools]
        assert 'skill_tool_a' in tool_names

    def test_system_md_injected_as_system_message(self, rt):
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}

        captured_messages = []

        def capture_and_respond(*args, **kwargs):
            captured_messages.extend(kwargs.get('messages') or [])
            return _llm_text()

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        agent = {'id': AGENT_ID}
        ctx = {'id': AGENT_ID, 'user_id': 'u', 'channel_id': None,
               'session_id': SESSION_ID, 'assigned_tool_ids': [], 'is_super': False}
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}], [], SESSION_ID)

        system_contents = [m['content'] for m in captured_messages if m.get('role') == 'system']
        skill_context_msg = next(
            (c for c in system_contents if f'Skill Context: {SKILL_ID}' in c), None
        )
        assert skill_context_msg is not None
        assert SKILL_SYSTEM_MD in skill_context_msg

    def test_no_injection_without_session_state(self, rt):
        """Empty session state → no extra tools added."""
        captured_tools = []

        def capture_and_respond(*args, **kwargs):
            captured_tools.extend(kwargs.get('tools') or [])
            return _llm_text()

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        agent = {'id': AGENT_ID}
        ctx = {'id': AGENT_ID, 'user_id': 'u', 'channel_id': None,
               'session_id': SESSION_ID, 'assigned_tool_ids': [], 'is_super': False}
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}], [], SESSION_ID)

        assert captured_tools == []

    def test_different_sessions_isolated(self, rt):
        """Session A state must not leak into session B."""
        rt._session_skill_tools['sess-A'] = {SKILL_ID: list(SKILL_TOOLS)}

        captured_tools = []

        def capture_and_respond(*args, **kwargs):
            captured_tools.extend(kwargs.get('tools') or [])
            return _llm_text()

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        agent = {'id': AGENT_ID}
        ctx = {'id': AGENT_ID, 'user_id': 'u', 'channel_id': None,
               'session_id': 'sess-B', 'assigned_tool_ids': [], 'is_super': False}
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}], [], 'sess-B')

        assert captured_tools == []


class TestLazySkillToolsSurvivePruning:
    """Lazy-loaded tools remain available after the normal pruning threshold."""

    def test_late_load_keeps_new_skill_tools_on_next_iteration(self, rt):
        captured_tool_names = []
        warmup_tool = {
            'type': 'function',
            'function': {
                'name': 'warmup_tool',
                'parameters': {'type': 'object', 'properties': {}, 'required': []},
            },
        }
        unused_tool = {
            'type': 'function',
            'function': {
                'name': 'unused_tool',
                'parameters': {'type': 'object', 'properties': {}, 'required': []},
            },
        }
        responses = iter([
            _llm_tool_call('warmup_tool', cid='warmup-1'),
            _llm_tool_call('warmup_tool', cid='warmup-2'),
            _llm_tool_call('use_skill', cid='late-load'),
            _llm_text(),
        ])

        def capture_and_respond(*args, **kwargs):
            captured_tool_names.append({
                tool['function']['name'] for tool in (kwargs.get('tools') or [])
            })
            return next(responses)

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        rt._mock_tr.get_builtin_executor.return_value = _use_skill_executor()
        agent = {'id': AGENT_ID}
        ctx = {
            'id': AGENT_ID, 'user_id': 'user-1', 'channel_id': None,
            'session_id': SESSION_ID, 'assigned_tool_ids': [], 'is_super': False,
        }
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}],
                          [warmup_tool, unused_tool], SESSION_ID)

        assert 'skill_tool_a' in captured_tool_names[3]
        assert 'warmup_tool' in captured_tool_names[3]
        assert 'unused_tool' not in captured_tool_names[3]

    def test_repeated_load_keeps_skill_tools_after_pruning_threshold(self, rt):
        captured_tool_names = []
        unused_tool = {
            'type': 'function',
            'function': {
                'name': 'unused_tool',
                'parameters': {'type': 'object', 'properties': {}, 'required': []},
            },
        }
        responses = iter([
            _llm_tool_call('use_skill', cid='load-1'),
            _llm_tool_call('use_skill', cid='load-2'),
            _llm_tool_call('use_skill', cid='load-3'),
            _llm_text(),
        ])

        def capture_and_respond(*args, **kwargs):
            captured_tool_names.append({
                tool['function']['name'] for tool in (kwargs.get('tools') or [])
            })
            return next(responses)

        rt._mock_llm.chat_completion.side_effect = capture_and_respond
        rt._mock_tr.get_builtin_executor.return_value = _use_skill_executor()
        agent = {'id': AGENT_ID}
        ctx = {
            'id': AGENT_ID, 'user_id': 'user-1', 'channel_id': None,
            'session_id': SESSION_ID, 'assigned_tool_ids': [], 'is_super': False,
        }
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': 'hi'}],
                          [unused_tool], SESSION_ID)

        assert 'skill_tool_a' in captured_tool_names[3]
        assert 'unused_tool' not in captured_tool_names[3]


class TestUnloadSkillClearsSessionState:
    """unload_skill → skill removed from session dicts."""

    def test_tools_removed_from_session(self, rt):
        rt._session_skill_tools[SESSION_ID] = {SKILL_ID: list(SKILL_TOOLS)}
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}

        _run_turn(rt, [_llm_tool_call('unload_skill'), _llm_text()],
                  executor=_unload_skill_executor())

        assert SKILL_ID not in rt._session_skill_tools.get(SESSION_ID, {})

    def test_system_md_removed_from_session(self, rt):
        rt._session_skill_tools[SESSION_ID] = {SKILL_ID: list(SKILL_TOOLS)}
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}

        _run_turn(rt, [_llm_tool_call('unload_skill'), _llm_text()],
                  executor=_unload_skill_executor())

        assert SKILL_ID not in rt._session_skill_mds.get(SESSION_ID, {})

    def test_other_skills_unaffected_by_unload(self, rt):
        """Unloading skill A must not remove skill B from session."""
        other_tool = [{'type': 'function', 'function': {'name': 'other_tool', 'parameters': {'type': 'object', 'properties': {}}}}]
        rt._session_skill_tools[SESSION_ID] = {
            SKILL_ID: list(SKILL_TOOLS),
            'other_skill': other_tool,
        }
        rt._session_skill_mds[SESSION_ID] = {
            SKILL_ID: SKILL_SYSTEM_MD,
            'other_skill': '# Other skill',
        }

        _run_turn(rt, [_llm_tool_call('unload_skill'), _llm_text()],
                  executor=_unload_skill_executor())

        assert 'other_skill' in rt._session_skill_tools.get(SESSION_ID, {})
        assert 'other_skill' in rt._session_skill_mds.get(SESSION_ID, {})


class TestClearSessionRemovesSkillState:
    """clear_session → both session dicts cleaned up for that session."""

    def test_skill_mds_cleared(self, rt):
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}
        with patch('backend.agent_runtime.runtime.db') as mock_db:
            mock_db.get_or_create_session.return_value = SESSION_ID
            mock_db.clear_session.return_value = None
            rt.clear_session(AGENT_ID, 'user-1')
        assert SESSION_ID not in rt._session_skill_mds

    def test_skill_tools_cleared(self, rt):
        rt._session_skill_tools[SESSION_ID] = {SKILL_ID: list(SKILL_TOOLS)}
        with patch('backend.agent_runtime.runtime.db') as mock_db:
            mock_db.get_or_create_session.return_value = SESSION_ID
            mock_db.clear_session.return_value = None
            rt.clear_session(AGENT_ID, 'user-1')
        assert SESSION_ID not in rt._session_skill_tools

    def test_other_session_unaffected_by_clear(self, rt):
        rt._session_skill_mds['sess-other'] = {SKILL_ID: SKILL_SYSTEM_MD}
        rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}
        with patch('backend.agent_runtime.runtime.db') as mock_db:
            mock_db.get_or_create_session.return_value = SESSION_ID
            mock_db.clear_session.return_value = None
            rt.clear_session(AGENT_ID, 'user-1')
        assert 'sess-other' in rt._session_skill_mds


@pytest.mark.parametrize("enabled", [True, False])
def test_duplicate_instructions_only_removed_from_active_provider_view(rt, enabled):
    from backend.agent_runtime import llm_loop

    text = "Follow this exact procedure.\n" * 300 + "Final instruction: verify the receipt."
    snapshots = []
    replies = iter([_llm_tool_call("use_skill", {"id": SKILL_ID}),
                    _llm_tool_call("unload_skill", {"id": SKILL_ID}, cid="c2"),
                    _llm_text()])

    def respond(*args, **kwargs):
        snapshots.append([m.copy() for m in kwargs["messages"]])
        return next(replies)

    def execute(name, args):
        if name == "use_skill":
            return {"status": "success", "id": SKILL_ID, "message": "Loaded", "system_md": text}
        return _unload_skill_executor()(name, args)

    with patch.object(llm_loop, "DEDUPLICATE_SKILL_CONTEXT", enabled):
        _, trace, _ = _run_turn(rt, respond, executor=execute)
    active, unloaded = snapshots[1:]
    assert any(m["role"] == "system" and m["content"] == f"## Skill Context: {SKILL_ID}\n\n{text}"
               for m in active)
    result = json.loads(next(m["content"] for m in active if m.get("tool_call_id") == "c1"))
    assert result.pop("system_md", None) == (None if enabled else text)
    assert result == {"status": "success", "id": SKILL_ID, "message": "Loaded"}
    assert not any(text in m["content"] for m in unloaded if m["role"] == "system")
    restored = next(m for m in unloaded if m.get("tool_call_id") == "c1")
    assert json.loads(restored["content"])["system_md"] == text
    assert trace[0]["result"]["system_md"] == text
    saved = next(c for c in llm_loop.db.add_chat_message.call_args_list
                 if c.kwargs.get("tool_call_id") == "c1")
    assert json.loads(saved.args[2])["system_md"] == text


def test_restored_skill_stays_stable_until_unloaded(rt):
    rt._session_skill_mds[SESSION_ID] = {SKILL_ID: SKILL_SYSTEM_MD}
    snapshots = []
    replies = iter([_llm_tool_call("skill_tool_a"), _llm_tool_call("unload_skill", cid="c2"), _llm_text()])

    def respond(*args, **kwargs):
        snapshots.append([m.copy() for m in kwargs["messages"]])
        return next(replies)

    def execute(name, args):
        if name == "skill_tool_a":
            return {"items": [1, 2], "text": "a, b"}
        return _unload_skill_executor()(name, args)

    rt._session_skill_tools[SESSION_ID] = {SKILL_ID: list(SKILL_TOOLS)}
    _run_turn(rt, respond, executor=execute)
    blocks = [[m["content"] for m in snapshot if m["role"] == "system"]
              for snapshot in snapshots]
    assert blocks[0] == blocks[1]
    assert SKILL_SYSTEM_MD in "\n".join(blocks[1])
    assert SKILL_SYSTEM_MD not in "\n".join(blocks[2])
    tool = next(m for m in snapshots[1] if m["role"] == "tool")
    assert tool["content"] == '{"items":[1,2],"text":"a, b"}'


def test_interleaved_requests_preserve_only_own_state_and_skill(rt):
    from backend.agent_state import AgentState
    from backend.llm_client import _normalize_system_messages

    observed = []

    def capture(*args, **kwargs):
        observed.append(_normalize_system_messages(kwargs["messages"])[0]["content"])
        return _llm_text("Completed the requested check.")

    rt._mock_llm.chat_completion.side_effect = capture
    for sid, mode, minute in [("alpha", "plan", 10), ("beta", "execute", 11), ("alpha", "execute", 12)]:
        rt._session_skill_mds[sid] = {"help": f"private-skill-{sid}"}
        state = AgentState(mode=mode)
        state.set_state("private", f"private-state-{sid}")
        ctx = {"id": AGENT_ID, "session_id": sid, "user_id": sid, "assigned_tool_ids": [],
               "channel_id": None, "agent_state": state, "_turn_clock": f"12:{minute}"}
        messages = [{"role": "system", "content": "Stable policy"}, {"role": "user", "content": "Inspect"}]
        rt._run_tool_loop({"id": AGENT_ID}, ctx, messages, [], sid)
        system = observed[-1]
        assert system.startswith(f"Stable policy\n\n## Skill Context: help\n\nprivate-skill-{sid}")
        assert system.count("## Agent State") == 1
        assert f"**Mode**: {mode}" in system and system.endswith(f"12:{minute}")
        assert f"private-state-{sid}" in system
        assert ("beta" if sid == "alpha" else "alpha") not in system
        assert not any("## Agent State" in str(m) for m in messages)


def _catalog_turn(rt, responses, session=SESSION_ID, *, enabled=True, subagent=False,
                  builtins=True, user='hi', state=None, extra=()):
    from scripts.benchmark_tool_exposure import fixture

    tools = fixture() + [{'type': 'function', 'function': {'name': 'use_skill'}}]
    tools.extend(extra)
    catalog = []
    replies = iter(responses)

    def respond(*args, **kwargs):
        catalog.append(list(kwargs['tools']))
        return next(replies)

    rt._mock_llm.chat_completion.side_effect = respond
    agent = {'id': AGENT_ID, 'builtin_tools_enabled': builtins}
    ctx = {'id': AGENT_ID, 'user_id': 'u', 'channel_id': None, 'session_id': session,
           'assigned_tool_ids': [t['function']['name'] for t in tools], 'is_super': False,
           'is_subagent': subagent, 'agent_state': state}
    with patch('backend.agent_runtime.llm_loop.SELECTIVE_TOOL_EXPOSURE', enabled):
        rt._run_tool_loop(agent, ctx, [{'role': 'user', 'content': user}], tools, session)
    assert 'load_tool_schemas' not in ctx['assigned_tool_ids']
    return [{t['function']['name']: t for t in group} for group in catalog]


def test_discovery_preserves_tool_access_guard_and_session_isolation(rt):
    executor = MagicMock(return_value={'status': 'completed'})
    rt._mock_tr.get_real_executor.return_value = executor
    rt._mock_tr.get_builtin_executor.return_value = _use_skill_executor()
    with patch('backend.plugin_manager.check_tool_guards', return_value=None) as guard:
        views = _catalog_turn(rt, [
            _llm_tool_call('use_skill', cid='skill'),
            _llm_tool_call('calculator', {'expression': '1+2'}, cid='calc1'),
            _llm_tool_call('calculator', {'expression': '3+4'}, cid='calc2'),
            _llm_tool_call('load_tool_schemas', {'tool': 'copy_status'}, cid='discover'),
            _llm_tool_call('copy_status', {'job_id': 'demo-73'}, cid='status'),
            _llm_text(),
        ])
    assert len(views) == 6
    assert 'load_tool_schemas' in views[0] and 'copy_status' not in views[0]
    assert list(views[1]) == list(views[0]) + ['skill_tool_a']
    assert views[1] == views[2] == views[3]
    assert list(views[4])[:len(views[3])] == list(views[3])
    assert 'copy_status' in views[4] and views[4] == views[5]
    assert [c.args[1] for c in guard.call_args_list][-2:] == ['load_tool_schemas', 'copy_status']
    assert [c.args[0] for c in executor.call_args_list] == ['calculator', 'calculator', 'copy_status']
    executor.assert_called_with('copy_status', {'job_id': 'demo-73'})
    assert _catalog_turn(rt, [_llm_text()], 'other-session')[0] == views[0]
    restored = _catalog_turn(rt, [_llm_text()])[0]
    assert list(restored) == list(views[1])


def test_discovered_tool_cannot_bypass_guard(rt):
    executor = MagicMock()
    rt._mock_tr.get_real_executor.return_value = executor

    def guard(agent_id, name, args, ctx):
        return {'error': 'denied'} if name == 'copy_status' else None

    with patch('backend.plugin_manager.check_tool_guards', side_effect=guard):
        views = _catalog_turn(rt, [_llm_tool_call('load_tool_schemas'),
                                   _llm_tool_call('copy_status', {'job_id': 'x'}, cid='denied'),
                                   _llm_text()])
    assert 'copy_status' in views[1]
    executor.assert_not_called()


@pytest.mark.parametrize('options', [{'enabled': False}, {'subagent': True}, {'builtins': False}])
def test_discovery_disabled_keeps_original_tools(rt, options):
    first = _catalog_turn(rt, [_llm_text()], **options)[0]
    assert 'copy_status' in first and 'load_tool_schemas' not in first


def test_restricted_state_keeps_allowed_tool_directly_accessible(rt):
    from backend.agent_state import AgentState
    state = AgentState()
    state.set_state('workflow', 'poll', allowed_tools=['copy_status'])
    first = _catalog_turn(rt, [_llm_text()], state=state)[0]
    assert 'copy_status' in first and 'load_tool_schemas' not in first


def test_claim_of_missing_specialist_gets_corrected_with_schema(rt):
    views = _catalog_turn(rt, [_llm_text('I cannot call copy_status here, it is unavailable.'),
                               _llm_text()])
    assert 'copy_status' not in views[0]
    assert {'copy_status', 'portal_copy'} <= views[1].keys()


def test_short_loop_and_last_tool_round_never_require_discovery(rt):
    with patch('backend.agent_runtime.llm_loop.MAX_TOOL_ITERATIONS', 3):
        assert 'copy_status' in _catalog_turn(rt, [_llm_text()])[0]
    with patch('backend.agent_runtime.llm_loop.MAX_TOOL_ITERATIONS', 4):
        views = _catalog_turn(rt, [
            _llm_tool_call('calculator', {'expression': '1+1'}, cid='calc1'),
            _llm_tool_call('calculator', {'expression': '2+2'}, cid='calc2'),
            _llm_tool_call('copy_status', {'job_id': 'demo-73'}, cid='status'),
            _llm_text(),
        ])
    assert len(views) == 4
    assert 'copy_status' not in views[1] and 'copy_status' in views[2]


def test_skill_instructions_can_require_deferred_tools(rt):
    rt._session_skill_mds[SESSION_ID] = {SKILL_ID: 'Use copy_status to poll the transfer.'}
    first = _catalog_turn(rt, [_llm_text()])[0]
    assert {'copy_status', 'portal_copy'} <= first.keys()


@pytest.mark.parametrize('name,args', [
    ('cleanup_attachments', {'older_than_days': 30}),
    ('copy_status', {'job_id': 'demo-73'}),
    ('portal_copy', {'source': 'demo.txt', 'destination': '/_portal/demo/a.txt'}),
    ('resolve_agent_approval', {'approval_id': 'test', 'decision': 'reject'}),
    ('send_channel_message', {'target': 'mock', 'message': 'test'}),
])
def test_each_deferred_tool_reaches_mock_executor_with_original_arguments(rt, name, args):
    from backend.tools.agent_messaging import get_agent_messaging_tool_defs

    executor = MagicMock(return_value={'status': 'mocked'})
    rt._mock_tr.get_real_executor.return_value = executor
    extra = get_agent_messaging_tool_defs()
    original = _catalog_turn(rt, [_llm_text()], enabled=False, extra=extra)[0]
    views = _catalog_turn(rt, [_llm_tool_call('load_tool_schemas', {'tool': name}),
                               _llm_tool_call(name, args, cid='task'), _llm_text()], extra=extra)
    assert name not in views[0]
    assert views[1][name] == original[name]
    executor.assert_called_once_with(name, args)
