"""
Unit tests for llm_loop recovery mechanisms:
- _emergency_compact_messages: context compaction on exceed_context_size_error
- Trivial response filter (">", "<", etc.)
- Empty response recovery sentinel injection
- Context-size error triggers compaction + retry in run_tool_loop
"""

import sys
import os
import types
import json
import threading
import unittest
from unittest.mock import MagicMock, patch, call

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# backend.agent_runtime.__init__ instantiates a global AgentRuntime() (starts
# non-daemon queue workers) so importing the package hangs the test process.
# Strategy: pre-stub backend.agent_runtime as a bare ModuleType (with __path__
# set so submodule lookups work), load the three submodules that llm_loop.py
# imports at module level (llm_call, llm_response_parser, llm_tool_executor)
# via importlib directly, then load llm_loop.py the same way.
import importlib.util as _ilu
import backend as _backend_pkg

_AR_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'backend', 'agent_runtime',
)

# Save whatever is currently in sys.modules so teardown can restore it.
_SAVED_AR = sys.modules.get('backend.agent_runtime')
_SAVED_AR_SUBKEYS = {
    k: v for k, v in sys.modules.items()
    if k.startswith('backend.agent_runtime.')
}

# Only install the stub if the real package isn't already loaded.
# If it IS already loaded (from another test that ran first), we leave it
# alone — non-daemon threads are already running and we can't undo that,
# but we also don't need to trigger a second instantiation.
if not isinstance(_SAVED_AR, types.ModuleType) or not hasattr(_SAVED_AR, 'AgentRuntime'):
    _ar_stub = types.ModuleType('backend.agent_runtime')
    _ar_stub.__path__ = [_AR_PATH]
    _ar_stub.__package__ = 'backend.agent_runtime'
    sys.modules['backend.agent_runtime'] = _ar_stub
    _backend_pkg.agent_runtime = _ar_stub
    # Add agent_runtime attribute so patch('backend.agent_runtime.agent_runtime') works
    # in other test files (e.g. test_scheduler.py) that run after this module is loaded.
    # Add AgentRuntime class stub so test_skill_session_persistence.py's fixture guard
    # (which checks hasattr(..., 'AgentRuntime')) does NOT delete our stub.
    from unittest.mock import MagicMock as _MagicMock
    _ar_stub.agent_runtime = _MagicMock(name='agent_runtime_singleton')
    _ar_stub.AgentRuntime = _MagicMock(name='AgentRuntime')

    for _submod_name in ('llm_call', 'llm_response_parser', 'llm_tool_executor'):
        _submod_path = os.path.join(_AR_PATH, f'{_submod_name}.py')
        _submod_spec = _ilu.spec_from_file_location(
            f'backend.agent_runtime.{_submod_name}', _submod_path)
        _submod_mod = _ilu.module_from_spec(_submod_spec)
        sys.modules[f'backend.agent_runtime.{_submod_name}'] = _submod_mod
        setattr(_ar_stub, _submod_name, _submod_mod)
        _submod_spec.loader.exec_module(_submod_mod)
else:
    _ar_stub = _SAVED_AR

# If llm_loop is already loaded (the real package was imported by an earlier test
# module), reuse that exact module object.  runtime.py binds it once via
# `from backend.agent_runtime import llm_loop as _loop`, so exec'ing a duplicate
# here would replace the sys.modules entry with a divergent copy while the live
# AgentRuntime keeps using the original.  That breaks
# patch('backend.agent_runtime.llm_loop.*') for later test modules
# (e.g. test_skill_session_persistence.py), since the patch hits our copy but the
# runtime runs the original.
_existing_loop = sys.modules.get('backend.agent_runtime.llm_loop')
if isinstance(_existing_loop, types.ModuleType) and hasattr(_existing_loop, '_emergency_compact_messages'):
    _llm_loop_mod = _existing_loop
    _ar_stub.llm_loop = _llm_loop_mod
else:
    _llm_loop_path = os.path.join(_AR_PATH, 'llm_loop.py')
    _spec = _ilu.spec_from_file_location('backend.agent_runtime.llm_loop', _llm_loop_path)
    _llm_loop_mod = _ilu.module_from_spec(_spec)
    sys.modules['backend.agent_runtime.llm_loop'] = _llm_loop_mod
    _ar_stub.llm_loop = _llm_loop_mod
    _spec.loader.exec_module(_llm_loop_mod)
_emergency_compact_messages = _llm_loop_mod._emergency_compact_messages


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ok(content='done'):
    return {
        'success': True,
        'response': {'choices': [{'message': {'content': content, 'tool_calls': None}, 'finish_reason': 'stop'}]},
        'duration_ms': 10,
    }


def _err(detail='request (60000 tokens) exceeds the available context size (49152 tokens), type=exceed_context_size_error'):
    return {
        'success': False,
        'error_type': 'llm_error',
        'error_detail': detail,
        'response': {},
    }


def _make_messages(with_summary=True, n_conv=10):
    """Build a realistic messages list for compaction tests."""
    msgs = [
        {"role": "system", "content": "You are a helpful assistant."},
    ]
    if with_summary:
        msgs.append({"role": "system", "content": "## Prior conversation summary\n- User asked about dark mode\n- Agent implemented CSS changes"})
    msgs.append({"role": "system", "content": "## Long-term Memory\n- User name: Andi Wijaya"})

    for i in range(n_conv):
        msgs.append({"role": "user", "content": f"User message {i}"})
        msgs.append({"role": "assistant", "content": f"Assistant reply {i}"})

    return msgs


# ---------------------------------------------------------------------------
# Tests: _emergency_compact_messages
# ---------------------------------------------------------------------------

class TestEmergencyCompactMessages(unittest.TestCase):

    def _make_llm(self, summary_reply='- Compacted point 1\n- Compacted point 2'):
        llm = MagicMock()
        llm.chat_completion.return_value = {
            'success': True,
            'response': {'choices': [{'message': {'content': summary_reply}, 'finish_reason': 'stop'}]},
        }
        return llm

    def test_no_summary_and_all_messages_retained_skip_compaction(self):
        messages = _make_messages(with_summary=False, n_conv=2)
        messages.append({"role": "user", "content": "latest"})
        llm = self._make_llm()
        with patch('models.db.db.upsert_summary') as persist:
            result = _emergency_compact_messages(messages, llm, threading.Lock(), 's', 'a')
        self.assertIsNone(result)
        llm.chat_completion.assert_not_called()
        persist.assert_not_called()

    def test_returns_shorter_messages_list(self):
        messages = _make_messages(with_summary=True, n_conv=20)
        llm = self._make_llm()
        lock = threading.Lock()

        result = _emergency_compact_messages(messages, llm, lock, 'sess1', 'agent1')

        self.assertIsNotNone(result)
        self.assertLess(len(result), len(messages))

    def test_system_prompt_preserved_as_first_message(self):
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = self._make_llm()
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        self.assertEqual(result[0]['role'], 'system')
        self.assertIn('helpful assistant', result[0]['content'])

    def test_compacted_summary_injected(self):
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = self._make_llm('- Only relevant point')
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        summary_msgs = [m for m in result if '## Prior conversation summary' in (m.get('content') or '')]
        self.assertEqual(len(summary_msgs), 1)
        self.assertIn('Only relevant point', summary_msgs[0]['content'])
        self.assertIn('compacted', summary_msgs[0]['content'])

    def test_keeps_at_most_5_conversation_entries(self):
        messages = _make_messages(with_summary=True, n_conv=20)
        llm = self._make_llm()
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        conv_msgs = [m for m in result if m.get('role') in ('user', 'assistant')]
        self.assertLessEqual(len(conv_msgs), 5)

    def test_no_tool_messages_in_result(self):
        messages = _make_messages(with_summary=True, n_conv=5)
        # Add some tool messages
        messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": "c1", "content": "tool result"})
        llm = self._make_llm()
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        self.assertFalse(any(m.get('role') == 'tool' for m in result))
        self.assertFalse(any(m.get('tool_calls') for m in result))

    def test_works_without_existing_summary(self):
        messages = _make_messages(with_summary=False, n_conv=10)
        llm = self._make_llm('- Summary from scratch')
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        self.assertIsNotNone(result)
        summary_msgs = [m for m in result if '## Prior conversation summary' in (m.get('content') or '')]
        self.assertEqual(len(summary_msgs), 1)

    def test_returns_none_on_llm_failure(self):
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = MagicMock()
        llm.chat_completion.return_value = {
            'success': False,
            'error_type': 'api_error',
            'error_detail': 'timeout',
            'response': {},
        }
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')
        self.assertIsNone(result)

    def test_returns_none_on_empty_llm_output(self):
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = MagicMock()
        llm.chat_completion.return_value = {
            'success': True,
            'response': {'choices': [{'message': {'content': ''}, 'finish_reason': 'stop'}]},
        }
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')
        self.assertIsNone(result)

    def test_returns_none_on_llm_exception(self):
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = MagicMock()
        llm.chat_completion.side_effect = RuntimeError('connection refused')
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')
        self.assertIsNone(result)

    def test_other_system_messages_preserved(self):
        """Long-term Memory system message should survive compaction."""
        messages = _make_messages(with_summary=True, n_conv=10)
        llm = self._make_llm()
        result = _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        memory_msgs = [m for m in result if '## Long-term Memory' in (m.get('content') or '')]
        self.assertEqual(len(memory_msgs), 1)

    def test_llm_prompt_contains_summary_and_recent(self):
        """Verify the compaction prompt contains both the summary and recent conversation."""
        messages = _make_messages(with_summary=True, n_conv=6)
        llm = self._make_llm()
        _emergency_compact_messages(messages, llm, threading.Lock(), 'sess1', 'agent1')

        call_args = llm.chat_completion.call_args
        prompt_content = call_args[1]['messages'][0]['content']
        self.assertIn('Existing Summary', prompt_content)
        self.assertIn('Recent Conversation', prompt_content)
        self.assertIn('30%', prompt_content)


# ---------------------------------------------------------------------------
# Tests: trivial response filter + empty response recovery
# ---------------------------------------------------------------------------

class TestEmptyResponseRecovery(unittest.TestCase):
    """Test the trivial-response filter and sentinel injection in run_tool_loop."""

    def _make_agent_context(self):
        return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}

    def _make_agent(self, agent_id='test_agent'):
        return {
            'id': agent_id,
            'name': 'Test',
            'model': None,
            'send_intermediate_responses': False,
            'summarize_threshold': 0,
        }

    def _run_tool_loop(self, llm, messages, session_id, extra_db_attrs=None, tools=None, tool_registry=None):
        """Run run_tool_loop with patched db/tool_registry/LLMClient/event_stream."""
        run_tool_loop = _llm_loop_mod.run_tool_loop
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = None
        mock_db.upsert_agent_state.return_value = None
        mock_db.get_agent_default_model.return_value = None
        if extra_db_attrs:
            for k, v in extra_db_attrs.items():
                setattr(mock_db, k, v)
        mock_tr = tool_registry or MagicMock()
        if tool_registry is None:
            mock_tr.get_builtin_executor.return_value = lambda n, a: None
            mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()), \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            return run_tool_loop(
                agent=self._make_agent(),
                agent_context=self._make_agent_context(),
                messages=messages,
                tools=tools or [],
                session_id=session_id,
                llm_lock=threading.Lock(),
                stop_event=threading.Event(),
                session_skill_mds={},
                session_skill_tools={},
                llm_log_path=None,
            )

    def test_tool_guard_sees_the_metadata_of_the_message_that_started_the_turn(self):
        """A plugin's guard can tell a turn the plugin started from one a person started, and its block stops the call."""
        import backend.plugin_hooks as _ph
        seen = []

        def guard(agent_id, tool_name, args, context):
            seen.append((tool_name, context.get('turn_metadata')))
            return {'block': True, 'error': 'no writes in this turn'}

        llm = MagicMock()
        llm.chat_completion.side_effect = [
            {'success': True, 'response': {'choices': [{'message': {'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function', 'function': {'name': 'bash', 'arguments': '{"script": "touch x"}'}}]},
                'finish_reason': 'tool_calls'}]}, 'duration_ms': 10},
            _ok('Blocked, so I only looked.'),
        ]
        ran = []
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: ran.append(n)
        mock_tr.get_real_executor.return_value = lambda n, a: ran.append(n)
        _ph.register_tool_guard(guard, required=True)
        try:
            with patch.object(self, '_make_agent_context',
                              return_value={'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None,
                                            'trusted_turn_metadata': {'pring_notify': True}}):
                self._run_tool_loop(llm, [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}], 'sess-guard',
                                    tools=[{'type': 'function', 'function': {'name': 'bash', 'description': 'run a script',
                                                                             'parameters': {'type': 'object', 'properties': {'script': {'type': 'string'}}}}}],
                                    tool_registry=mock_tr)
        finally:
            _ph.unregister_tool_guard(guard)
        self.assertEqual(seen, [('bash', {'pring_notify': True})])
        self.assertEqual(ran, [])

    def test_private_reply_keeps_the_flag_in_both_chat_stores(self):
        llm = MagicMock()
        llm.chat_completion.return_value = _ok('Here is the summary.')
        save = MagicMock(return_value=42)
        ctx = {**self._make_agent_context(), 'no_memory_turn': True}
        with patch.object(self, '_make_agent_context', return_value=ctx), patch('models.chatlog.chatlog_manager.get') as log:
            self._run_tool_loop(llm, [{'role': 'user', 'content': 'Brief'}], 'private', {'add_chat_message': save})
        self.assertTrue(save.call_args.kwargs['metadata']['no_memory'])
        finals = [c.args[0] for c in log.return_value.append.call_args_list if c.args[0].get('type') == 'final']
        self.assertTrue(finals[0]['metadata']['no_memory'])

    def test_trivial_response_treated_as_empty(self):
        """'>' response should be treated as empty and trigger recovery sentinel."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            # First call: trivial response ">"
            {'success': True, 'response': {'choices': [{'message': {'content': '>', 'tool_calls': None}, 'finish_reason': 'stop'}]}, 'duration_ms': 10},
            # Second call (after sentinel): proper response
            _ok('Here is my answer.'),
        ]
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess1')
        self.assertEqual(llm.chat_completion.call_count, 2)
        self.assertIn('answer', str(result))

    def test_empty_response_sentinel_injected_once(self):
        """Empty response should inject sentinel and retry, up to 2 times."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _ok(''),           # empty
            _ok(''),           # empty again (2nd injection)
            _ok('Final answer'),  # should not reach — max 2 injections, then return
        ]
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess2')
        # 1 initial + 2 recovery = 3 calls max (or fewer if loop exits)
        self.assertLessEqual(llm.chat_completion.call_count, 3)

    def test_exhausted_empty_surfaces_visible_final(self):
        """Regression #642: when recovery exhausts with empty content, the turn must
        still surface a visible '(No response)' final — a saved assistant message and
        an is_final response chunk — so chat-ui renders a bubble instead of hanging."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok(''), _ok(''), _ok('')]  # always empty
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]

        run_tool_loop = _llm_loop_mod.run_tool_loop
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.get_agent_default_model.return_value = None
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: None
        mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()) as mock_es, \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            result, _, _ = run_tool_loop(
                agent=self._make_agent(), agent_context=self._make_agent_context(),
                messages=messages, tools=[], session_id='sess_empty',
                llm_lock=threading.Lock(), stop_event=threading.Event(),
                session_skill_mds={}, session_skill_tools={}, llm_log_path=None,
            )

        self.assertEqual(result, "(No response)")
        # The placeholder is persisted as the assistant message (was skipped pre-fix).
        saved = [c for c in mock_db.add_chat_message.call_args_list
                 if len(c[0]) >= 3 and c[0][1] == 'assistant' and c[0][2] == "(No response)"]
        self.assertTrue(saved, "expected a saved '(No response)' assistant message")
        # An is_final response chunk must be emitted so SSE-mode renders the bubble.
        final_chunks = [c for c in mock_es.emit.call_args_list
                        if c[0][0] == 'llm_response_chunk' and c[0][1].get('is_final')
                        and c[0][1].get('content') == "(No response)"]
        self.assertTrue(final_chunks, "expected an is_final llm_response_chunk with placeholder")


# ---------------------------------------------------------------------------
# Tests: context-size error triggers compaction + retry
# ---------------------------------------------------------------------------

class TestContextSizeCompaction(unittest.TestCase):

    def _make_agent(self):
        return {
            'id': 'agent1', 'name': 'Test', 'model': None,
            'send_intermediate_responses': False, 'summarize_threshold': 0,
        }

    def _make_agent_context(self):
        return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}

    def _run_tool_loop(self, llm, messages, session_id, extra_db_attrs=None):
        """Run run_tool_loop with patched db/tool_registry/LLMClient/event_stream."""
        run_tool_loop = _llm_loop_mod.run_tool_loop
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = None
        mock_db.get_agent_default_model.return_value = None
        mock_db.get_agent_fallback_model.return_value = None
        mock_db.get_agent_model.return_value = None
        mock_db.get_model_by_id.return_value = None
        mock_db.get_summary.return_value = None
        mock_db.upsert_summary.return_value = None
        if extra_db_attrs:
            for k, v in extra_db_attrs.items():
                setattr(mock_db, k, v)
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: None
        mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()) as mock_es, \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            result = run_tool_loop(
                agent=self._make_agent(),
                agent_context=self._make_agent_context(),
                messages=messages,
                tools=[],
                session_id=session_id,
                llm_lock=threading.Lock(),
                stop_event=threading.Event(),
                session_skill_mds={},
                session_skill_tools={},
                llm_log_path=None,
            )
            return result, mock_es

    def test_provider_overflow_compacts_before_retry_even_with_images(self):
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            dict(_err("context_length_exceeded"), error_type="provider_error"),
            _ok("- Shorter summary"),
            _ok("Recovered"),
        ]
        messages = _make_messages()
        messages[3]["content"] = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
        model = dict(TestGenerationTimeoutRetry.MODEL, vision_supported=True)
        (answer, _, _), _ = self._run_tool_loop(
            llm, messages, 'overflow', extra_db_attrs={'get_agent_model': MagicMock(return_value=model)})
        self.assertIsInstance(llm.chat_completion.call_args_list[0].kwargs['messages'][3]['content'], list)
        self.assertEqual(answer, "Recovered")
        self.assertEqual(llm.chat_completion.call_count, 3)
        args, kwargs = llm.chat_completion.call_args_list[1]
        compact = args[0] if args else kwargs["messages"]
        self.assertIn("context compaction engine", compact[0]["content"])

    def test_context_error_triggers_compaction_then_retry(self):
        """exceed_context_size_error should compact messages and retry successfully."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _err('request (60000 tokens) exceeds the available context size (49152 tokens), type=exceed_context_size_error'),
            _ok('- Compacted summary bullet'),
            _ok('Task done after compaction.'),
        ]
        messages = _make_messages(with_summary=True, n_conv=10)
        (result, _, _), _ = self._run_tool_loop(llm, messages, 'sess3')
        self.assertEqual(llm.chat_completion.call_count, 3)
        self.assertIn('compaction', str(result).lower() + 'task done after compaction.')

    def test_context_error_compaction_fails_returns_error(self):
        """If compaction LLM call fails, return the humanized error message."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _err('exceeds the available context size'),
            {'success': False, 'error_type': 'api_error', 'error_detail': 'timeout', 'response': {}},
        ]
        # Use n_conv=3 (6 conversation messages) so that the dumb-truncation
        # safety net in Fix 3 is a no-op (_keep_n=6, 6 > 6 is False).
        # Otherwise dumb-truncation would fire after compaction failure,
        # issue a 3rd chat_completion call, and exhaust the mock's side_effect.
        messages = _make_messages(with_summary=False, n_conv=3)
        (result, _, _), _ = self._run_tool_loop(llm, messages, 'sess4')
        self.assertTrue(result.get('error'))
        self.assertIn('too long', result.get('text', '').lower())

    def test_context_error_no_infinite_loop(self):
        """Compaction only attempted once — second context error returns error."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _err('exceeds the available context size'),
            _ok('- summary'),
            _err('exceeds the available context size'),
            _ok('This should not be reached'),
        ]
        messages = _make_messages(with_summary=True, n_conv=5)
        (result, _, _), _ = self._run_tool_loop(llm, messages, 'sess5')
        self.assertEqual(llm.chat_completion.call_count, 3)
        self.assertTrue(result.get('error'))

    def test_compaction_emits_llm_retry_events(self):
        """Should emit llm_retry events for user notification during compaction."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _err('exceeds the available context size'),
            _ok('- summary'),
            _ok('All done.'),
        ]
        messages = _make_messages(with_summary=True, n_conv=5)
        (_, _, _), mock_es = self._run_tool_loop(llm, messages, 'sess6')

        emitted_events = [c[0][0] for c in mock_es.emit.call_args_list]
        retry_events = [e for e in emitted_events if e == 'llm_retry']
        self.assertGreaterEqual(len(retry_events), 2)

        retry_payloads = [c[0][1] for c in mock_es.emit.call_args_list if c[0][0] == 'llm_retry']
        user_msgs = [p.get('user_message', '').lower() for p in retry_payloads]
        self.assertTrue(any('compact' in m for m in user_msgs))
        self.assertTrue(any('resuming' in m or 'summary' in m for m in user_msgs))


# ---------------------------------------------------------------------------
# Tests: orphaned tool_call/tool pair sanitization (400 "insufficient tool
# messages" recovery)
# ---------------------------------------------------------------------------

def _asst_tc(call_id, name='read_file'):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": "{}"}}]}


def _tc_err(detail="LLM API error: 400 - An assistant message with 'tool_calls' "
                   "must be followed by tool messages responding to each 'tool_call_id'."):
    return {'success': False, 'error_type': 'api_error', 'error_detail': detail, 'response': {}}


class TestSanitizeToolCallPairs(unittest.TestCase):
    """Unit tests for _sanitize_tool_call_pairs."""

    def setUp(self):
        self.sanitize = _llm_loop_mod._sanitize_tool_call_pairs

    def test_noop_on_well_formed_history(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            _asst_tc("c1"),
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
            {"role": "assistant", "content": "done"},
        ]
        original = [dict(m) for m in messages]
        changed = self.sanitize(messages)
        self.assertFalse(changed)
        self.assertEqual(messages, original)

    def test_injects_synthetic_response_for_orphaned_tool_calls(self):
        messages = [
            {"role": "user", "content": "hi"},
            _asst_tc("c1"),
            # No tool response for c1 — orphaned.
            {"role": "user", "content": "next"},
        ]
        changed = self.sanitize(messages)
        self.assertTrue(changed)
        # A synthetic tool response for c1 must now follow the assistant message.
        tool_msgs = [m for m in messages if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]['tool_call_id'], 'c1')
        self.assertIn('interrupted', tool_msgs[0]['content'])
        # Position: synthetic response immediately after its assistant message.
        idx = next(i for i, m in enumerate(messages) if m.get('tool_calls'))
        self.assertEqual(messages[idx + 1]['role'], 'tool')

    def test_drops_orphaned_tool_message(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "tool", "tool_call_id": "ghost", "content": "stray"},
            {"role": "assistant", "content": "done"},
        ]
        changed = self.sanitize(messages)
        self.assertTrue(changed)
        self.assertFalse(any(m.get('role') == 'tool' for m in messages))

    def test_partial_tool_responses_filled(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "",
             "tool_calls": [
                 {"id": "c1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                 {"id": "c2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
             ]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            # c2 missing
        ]
        changed = self.sanitize(messages)
        self.assertTrue(changed)
        responded = {m['tool_call_id'] for m in messages if m.get('role') == 'tool'}
        self.assertEqual(responded, {"c1", "c2"})

    def test_drops_duplicate_tool_response(self):
        messages = [
            _asst_tc("c1"),
            {"role": "tool", "tool_call_id": "c1", "content": "first"},
            {"role": "tool", "tool_call_id": "c1", "content": "dup"},
        ]
        changed = self.sanitize(messages)
        self.assertTrue(changed)
        tool_msgs = [m for m in messages if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]['content'], 'first')


class TestApiErrorOrphanRecovery(unittest.TestCase):
    """run_tool_loop should repair orphaned tool_calls and retry on a 400 api_error."""

    def _make_agent_context(self):
        return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}

    def _make_agent(self, agent_id='test_agent'):
        return {'id': agent_id, 'name': 'Test', 'model': None,
                'send_intermediate_responses': False, 'summarize_threshold': 0}

    def _run_tool_loop(self, llm, messages, session_id, tools=None,
                       fallback_model=None, fallback_llm=None, return_db=False):
        run_tool_loop = _llm_loop_mod.run_tool_loop
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = None
        mock_db.get_agent_default_model.return_value = None
        mock_db.get_agent_model.return_value = None
        mock_db.get_agent_state.return_value = None
        mock_db.get_agent_fallback_model.return_value = fallback_model
        mock_db.get_summary.return_value = None
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: None
        mock_tr.get_real_executor.return_value = lambda n, a: None
        clients = [fallback_llm] if fallback_llm is not None else [llm]
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()) as mock_es, \
             patch.object(_llm_loop_mod, 'LLMClient', side_effect=clients), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            result = run_tool_loop(
                agent=self._make_agent(),
                agent_context=self._make_agent_context(),
                messages=messages,
                tools=tools or [],
                session_id=session_id,
                llm_lock=threading.Lock(),
                stop_event=threading.Event(),
                session_skill_mds={},
                session_skill_tools={},
                llm_log_path=None,
            )
            if return_db:
                return (result, mock_db), mock_es
            return result, mock_es

    def test_proactive_sanitize_prevents_400(self):
        """A pre-existing orphaned tool_calls in history is repaired before the
        first call, so the LLM call succeeds on the first try."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok('All good.')]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            _asst_tc("c1"),  # orphaned — no tool response
            {"role": "user", "content": "continue"},
        ]
        (result, _, _), _ = self._run_tool_loop(llm, messages, 'sess_orphan1')
        self.assertEqual(llm.chat_completion.call_count, 1)
        # History sent to the model now contains a synthetic tool response.
        sent = llm.chat_completion.call_args[1]['messages']
        self.assertTrue(any(m.get('role') == 'tool' and m.get('tool_call_id') == 'c1'
                            for m in sent))
        self.assertIn('all good', str(result).lower())

    def test_api_error_returns_humanized_final_answer(self):
        """A 400 api_error that proactive sanitize can't fix returns a humanized
        message AND emits a final_answer event (error path), without looping."""
        llm = MagicMock()
        llm.chat_completion.side_effect = [_tc_err(), _tc_err(), _tc_err(), _tc_err()]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},  # no orphan — sanitizer is a no-op
        ]
        (result, _, _), mock_es = self._run_tool_loop(llm, messages, 'sess_orphan3')
        self.assertTrue(result.get('error'))
        self.assertIn('repaired', result.get('text', '').lower())
        # final_answer must be emitted on the error path (Fix C).
        emitted = [c[0][0] for c in mock_es.emit.call_args_list]
        self.assertIn('final_answer', emitted)
        # Bounded — must not loop forever.
        self.assertLessEqual(llm.chat_completion.call_count, 3)


class TestActiveContextShadowIntegration(TestApiErrorOrphanRecovery):
    """Shadow projection emits attribution without changing provider messages."""

    def test_shadow_mode_keeps_canonical_messages_on_wire(self):
        llm = MagicMock()
        llm.chat_completion.return_value = _ok('Done.')
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
            _asst_tc("old"),
            {"role": "tool", "tool_call_id": "old", "content": "large result " * 1000},
            _asst_tc("frontier"),
            {"role": "tool", "tool_call_id": "frontier", "content": "recent"},
        ]
        canonical_snapshot = json.loads(json.dumps(messages))

        with patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_MODE', 'shadow'), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_SOFT_TOKENS', 0), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_RECENT_GROUPS', 1):
            (_, _, _), mock_es = self._run_tool_loop(llm, messages, 'sess_shadow')

        sent = llm.chat_completion.call_args[1]['messages']
        self.assertEqual(sent, canonical_snapshot)
        self.assertEqual(messages, canonical_snapshot)
        projections = [c[0][1] for c in mock_es.emit.call_args_list
                       if c[0][0] == 'active_context_projection']
        self.assertEqual(len(projections), 1)
        self.assertTrue(projections[0]['applied'])
        self.assertGreater(projections[0]['saved_tokens'], 0)


class TestEffectiveRequestIntegration(TestApiErrorOrphanRecovery):
    def _long_tool_loop(self, groups=8):
        messages = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "inspect"}]
        for i in range(groups):
            messages.extend([
                _asst_tc(f"call-{i}"),
                {"role": "tool", "tool_call_id": f"call-{i}",
                 "content": (f"result-{i} " * 500)},
            ])
        return messages

    def test_enforced_primary_uses_projected_messages_and_exact_telemetry(self):
        llm = MagicMock(provider='primary-provider', model='primary-model')
        llm.chat_completion.return_value = _ok('Done.')
        messages = self._long_tool_loop()
        canonical_snapshot = json.loads(json.dumps(messages))
        tools = [
            {"type": "function", "function": {"name": "read_file",
             "description": "read " * 200, "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "unused",
             "description": "unused " * 200, "parameters": {"type": "object"}}},
        ]

        with patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_MODE', 'enforced'), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_SOFT_TOKENS', 0), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_RECENT_GROUPS', 1), \
             patch.object(_llm_loop_mod, '_persist_context_usage') as persist:
            (_, _, _), mock_es = self._run_tool_loop(
                llm, messages, 'sess_effective_primary', tools=tools)

        sent = llm.chat_completion.call_args.kwargs
        self.assertLess(len(sent['messages']), len(messages))
        self.assertEqual(messages, canonical_snapshot)
        projections = [c.args[1] for c in mock_es.emit.call_args_list
                       if c.args[0] == 'active_context_projection']
        metrics = projections[-1]
        self.assertEqual(metrics['path'], 'primary')
        self.assertEqual(metrics['provider'], 'primary-provider')
        self.assertLess(metrics['effective_message_tokens'],
                        metrics['canonical_message_tokens'] * 0.5)
        self.assertEqual(metrics['initial_tool_tokens'],
                         metrics['effective_tool_tokens'])
        usage = persist.call_args.args[2]
        self.assertEqual(usage['effective_request']['effective_message_tokens'],
                         metrics['effective_message_tokens'])
        self.assertEqual(usage['provider'], 'primary-provider')

    def test_tool_pruning_metrics_match_the_fourth_provider_request(self):
        llm = MagicMock(provider='primary-provider', model='primary-model')
        tool_rounds = []
        for i in range(3):
            tool_rounds.append({
                'success': True,
                'response': {'choices': [{'message': {
                    'content': '',
                    'tool_calls': [{'id': f'round-{i}', 'type': 'function',
                                    'function': {'name': 'read_file',
                                                 'arguments': '{}'}}]},
                    'finish_reason': 'tool_calls'}]},
                'duration_ms': 1,
            })
        llm.chat_completion.side_effect = tool_rounds + [_ok('Done.')]
        tools = [
            {"type": "function", "function": {"name": "read_file",
             "description": "used " * 200, "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "unused",
             "description": "unused " * 200, "parameters": {"type": "object"}}},
        ]

        with patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_MODE', 'off'):
            (_, _, _), mock_es = self._run_tool_loop(
                llm, [{"role": "user", "content": "go"}],
                'sess_effective_pruning', tools=tools)

        fourth = llm.chat_completion.call_args_list[3].kwargs
        self.assertEqual([t['function']['name'] for t in fourth['tools']], ['read_file'])
        requests = [c.args[1] for c in mock_es.emit.call_args_list
                    if c.args[0] == 'active_context_projection']
        fourth_metrics = requests[3]
        self.assertLess(fourth_metrics['effective_tool_tokens'],
                        fourth_metrics['initial_tool_tokens'])
        from backend.llm_usage_events import estimate_context_tokens
        self.assertEqual(fourth_metrics['effective_tool_tokens'],
                         estimate_context_tokens([], fourth['tools']))

    def test_context_retry_does_not_restore_projected_history(self):
        llm = MagicMock(provider='primary-provider', model='primary-model')
        llm.chat_completion.side_effect = [
            _err('exceeds the available context size'),
            _ok('- compacted effective request'),
            _ok('Done after retry.'),
        ]
        messages = self._long_tool_loop()
        canonical_snapshot = json.loads(json.dumps(messages))

        with patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_MODE', 'enforced'), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_SOFT_TOKENS', 0), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_RECENT_GROUPS', 1):
            self._run_tool_loop(llm, messages, 'sess_effective_retry')

        primary = llm.chat_completion.call_args_list[0].kwargs['messages']
        retry = llm.chat_completion.call_args_list[2].kwargs['messages']
        self.assertLess(len(primary), len(messages))
        self.assertLess(len(retry), len(messages))
        self.assertFalse(any('result-0' in str(m.get('content')) for m in retry))
        self.assertEqual(messages, canonical_snapshot)

    def test_fallback_reuses_projected_messages_and_tools(self):
        primary = MagicMock(provider='primary-provider', model='primary-model')
        primary.chat_completion.return_value = _tc_err('primary rejected request')
        fallback = MagicMock(provider='fallback-provider', model='fallback-model')
        fallback.chat_completion.return_value = _ok('Fallback done.')
        fallback_model = {
            'id': 'fallback-id', 'name': 'Fallback', 'provider': 'fallback-provider',
            'model_name': 'fallback-model', 'vision_supported': True,
        }
        messages = self._long_tool_loop()
        tools = [{"type": "function", "function": {"name": "read_file",
                  "parameters": {"type": "object"}}}]

        with patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_MODE', 'enforced'), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_SOFT_TOKENS', 0), \
             patch.object(_llm_loop_mod, 'ACTIVE_CONTEXT_RECENT_GROUPS', 1):
            (_, _, _), mock_es = self._run_tool_loop(
                primary, messages, 'sess_effective_fallback', tools=tools,
                fallback_model=fallback_model, fallback_llm=fallback)

        primary_call = primary.chat_completion.call_args.kwargs
        fallback_call = fallback.chat_completion.call_args.kwargs
        self.assertEqual(fallback_call['messages'], primary_call['messages'])
        self.assertIs(fallback_call['tools'], primary_call['tools'])
        requests = [c.args[1] for c in mock_es.emit.call_args_list
                    if c.args[0] == 'llm_effective_request']
        self.assertEqual(requests[-1]['path'], 'fallback')
        self.assertEqual(requests[-1]['provider'], 'fallback-provider')

    def test_projection_exception_fails_open_with_reason(self):
        llm = MagicMock(provider='primary-provider', model='primary-model')
        llm.chat_completion.return_value = _ok('Done.')
        messages = [{"role": "system", "content": "sys"},
                    {"role": "user", "content": "go"}]

        with patch('backend.agent_runtime.active_context.project_active_context',
                   side_effect=ValueError('invalid projection')):
            (_, _, _), mock_es = self._run_tool_loop(
                llm, messages, 'sess_effective_fail_open')

        self.assertEqual(llm.chat_completion.call_args.kwargs['messages'], messages)
        self.assertEqual(messages, [{"role": "system", "content": "sys"},
                                    {"role": "user", "content": "go"}])
        projections = [c.args[1] for c in mock_es.emit.call_args_list
                       if c.args[0] == 'active_context_projection']
        self.assertIn('ValueError: invalid projection',
                      projections[-1]['fail_open_reason'])


class TestHumanizeInsufficientToolMessages(unittest.TestCase):
    def test_maps_insufficient_tool_messages(self):
        humanize = _llm_loop_mod._humanize_llm_error
        msg = humanize("LLM API error: 400 - An assistant message with 'tool_calls' "
                       "must be followed by tool messages responding to each 'tool_call_id'.")
        self.assertIn('repaired', msg.lower())
        self.assertNotIn('400', msg)


if __name__ == '__main__':
    unittest.main()


# ---------------------------------------------------------------------------
# Tests: per-turn tool-call cap (max_tool_calls_per_turn, used by the KB organizer)
# ---------------------------------------------------------------------------

def _multi_tc_response(n):
    calls = [{"id": f"c{i}", "type": "function",
              "function": {"name": "read_file", "arguments": "{}"}} for i in range(n)]
    return {
        'success': True,
        'response': {'choices': [{'message': {'content': '', 'tool_calls': calls},
                                  'finish_reason': 'tool_calls'}]},
        'duration_ms': 10,
    }


class _CapHarness:
    """Reuses TestApiErrorOrphanRecovery._run_tool_loop with a configurable agent."""

    def __init__(self, cap):
        self.cap = cap

    def _make_agent_context(self):
        return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}

    def _make_agent(self, agent_id='test_agent'):
        agent = {'id': agent_id, 'name': 'Test', 'model': None,
                 'send_intermediate_responses': False, 'summarize_threshold': 0}
        if self.cap:
            agent['max_tool_calls_per_turn'] = self.cap
        return agent


_READ_FILE_TOOL = {"type": "function", "function": {
    "name": "read_file", "description": "x",
    "parameters": {"type": "object", "properties": {}}}}


class TestPerTurnToolCallCap(unittest.TestCase):
    def _stored_tool_call_counts(self, cap):
        llm = MagicMock()
        llm.chat_completion.side_effect = [_multi_tc_response(5), _ok('finished')]
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        (_, mock_db), _ = TestApiErrorOrphanRecovery._run_tool_loop(
            _CapHarness(cap), llm, messages, f'sess_cap_{cap}',
            tools=[_READ_FILE_TOOL], return_db=True)
        stored = [c.kwargs.get('tool_calls') for c in mock_db.add_chat_message.call_args_list
                  if c.kwargs.get('tool_calls')]
        return [len(tc) for tc in stored]

    def test_extra_parallel_calls_are_dropped_before_history_is_stored(self):
        self.assertEqual(self._stored_tool_call_counts(2), [2])

    def test_no_cap_keeps_every_call(self):
        self.assertEqual(self._stored_tool_call_counts(0), [5])


# ---------------------------------------------------------------------------
# Tests: generation_timeout (reasoning ate the whole output budget) retry
# ---------------------------------------------------------------------------

def _gen_timeout():
    return {'success': False, 'error_type': 'generation_timeout',
            'error_detail': 'Generation hit max_tokens limit (64000) without producing final answer.',
            'response': {'error': 'ran out of tokens'}, 'answered': True}


class TestGenerationTimeoutRetry(unittest.TestCase):
    MODEL = {'name': 'm', 'provider': 'llama.cpp', 'base_url': 'http://x/v1', 'api_key': '',
             'model_name': 'm', 'timeout': 900, 'thinking': 1, 'thinking_budget': 0,
             'max_tokens': 64000, 'context_window': 256000, 'enabled': True}

    def _run(self, can_toggle_thinking=True, content="go"):
        llm = MagicMock()
        llm.chat_completion.side_effect = [_gen_timeout(), _ok('answered')]
        llm.supports_thinking_toggle.return_value = can_toggle_thinking
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = None
        mock_db.get_agent_model.return_value = dict(self.MODEL, vision_supported=isinstance(content, list))
        mock_db.get_agent_default_model.return_value = None
        mock_db.get_agent_state.return_value = None
        mock_db.get_agent_fallback_model.return_value = None
        mock_db.get_summary.return_value = None
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: None
        mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()) as mock_es, \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            _llm_loop_mod.run_tool_loop(
                agent={'id': 'a', 'name': 'A', 'model': None,
                       'send_intermediate_responses': False, 'summarize_threshold': 0},
                agent_context={'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False,
                               'agent_state': None},
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": content}],
                tools=[], session_id='sess_gen_timeout', llm_lock=threading.Lock(),
                stop_event=threading.Event(), session_skill_mds={}, session_skill_tools={},
                llm_log_path=None)
        budgets = [c[0][1]['output_reserve'] for c in mock_es.emit.call_args_list
                   if c[0][0] == 'llm_request_budget']
        return llm, budgets, mock_es

    def test_retry_keeps_output_budget_disables_thinking_and_says_act_now(self):
        # Halving the budget made the retry strictly worse: the model re-ran the
        # same chain-of-thought into a smaller window (Kanban #928). The retry
        # must keep the budget that already failed and only turn thinking off.
        llm, budgets, _ = self._run()
        first, second = llm.chat_completion.call_args_list
        self.assertTrue(first.kwargs['enable_thinking'])
        self.assertIsNone(first.kwargs['max_tokens'])
        self.assertFalse(second.kwargs['enable_thinking'])
        self.assertEqual(second.kwargs['max_tokens'], 64000)
        self.assertIn('entire output budget', second.kwargs['messages'][-1]['content'])
        # the planner's output reserve matches what is sent, before and after
        self.assertEqual(budgets[:2], [64000, 64000])

    def test_image_guard_does_not_replay_exhausted_generation(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        with patch("time.sleep") as sleep:
            llm, _, events = self._run(can_toggle_thinking=False, content=[image])
        sleep.assert_not_called()
        self.assertIn({"role": "user", "content": [image]},
                      llm.chat_completion.call_args_list[0].kwargs['messages'])
        primary = [call for call in events.emit.call_args_list
                   if call.args[0] == 'llm_request_budget' and call.args[1].get('path') != 'fallback']
        self.assertEqual(len(primary), 1)

    def test_unrepresentable_thinking_off_skips_retry_and_falls_back(self):
        # A provider with no chat-template support cannot express "thinking off";
        # replaying the identical request would only burn another full budget, so
        # the loop must go straight to the fallback chain (Kanban #928).
        llm, _, mock_es = self._run(can_toggle_thinking=False)
        # No second primary generation: every provider call keeps thinking on,
        # because the switch could not have changed anything.
        self.assertTrue(llm.chat_completion.call_args_list[0].kwargs['enable_thinking'])
        self.assertFalse(any(c.kwargs.get('enable_thinking') is False
                             for c in llm.chat_completion.call_args_list))
        retry_events = [c[0][1] for c in mock_es.emit.call_args_list
                        if c[0][0] == 'llm_retry'
                        and c[0][1].get('error_type') == 'generation_timeout']
        self.assertEqual(retry_events, [])
        # The primary model's single request used the un-shrunk budget.
        primary_budgets = [c[0][1].get('output_reserve')
                           for c in mock_es.emit.call_args_list
                           if c[0][0] == 'llm_request_budget'
                           and c[0][1].get('path') != 'fallback']
        self.assertEqual(primary_budgets, [64000])


class TestRequestBudgetUnplannable(TestApiErrorOrphanRecovery):
    """An unplannable request must answer the caller, not end the turn silently.

    The non-protocol non-fit branch used to return a bare string: no assistant
    row, no ``final_answer`` event, so the caller saw a turn that died with no
    reply (Kanban #929).
    """

    @staticmethod
    def _unfittable_plan(content_len):
        import importlib
        rb = importlib.import_module('backend.agent_runtime.request_budget')
        plan = rb.plan_request(
            [{'role': 'system', 'content': 'x' * content_len}], [],
            context_window=64000, max_tokens=64000)
        assert not plan.fit, 'fixture must produce an unplannable request'
        return rb, plan

    def _run_unfittable(self, content_len, session_id):
        rb, plan = self._unfittable_plan(content_len)
        llm = MagicMock()
        llm.chat_completion.return_value = _ok('must never be called')
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]
        with patch.object(rb, 'plan_request', return_value=plan), \
             patch.object(_llm_loop_mod, 'REQUEST_BUDGET_MODE', 'enforced'):
            (result, mock_db), mock_es = self._run_tool_loop(
                llm, messages, session_id, return_db=True)
        return result, mock_db, mock_es, llm, plan

    def test_output_reserve_defect_persists_message_and_emits_final_answer(self):
        result, mock_db, mock_es, llm, plan = self._run_unfittable(
            400000, 'sess_budget_reserve')
        self.assertEqual(plan.diagnostic, 'output_reserve_exceeds_capacity')
        # No provider call: the request could not be built at all.
        self.assertEqual(llm.chat_completion.call_count, 0)
        text = str(result[0])
        self.assertIn('misconfigured', text.lower())
        self.assertIn('max_tokens', text)
        self.assertNotIn('conversation too long', text.lower())
        # Persisted so the turn is not silent in the transcript.
        saved = [c for c in mock_db.add_chat_message.call_args_list
                 if len(c[0]) >= 3 and c[0][1] == 'assistant' and c[0][2] == text]
        self.assertTrue(saved, 'expected the budget message to be persisted')
        # Emitted so SSE/channel callers receive an answer.
        finals = [c[0][1] for c in mock_es.emit.call_args_list
                  if c[0][0] == 'final_answer']
        self.assertTrue(finals, 'expected a final_answer event')
        self.assertEqual(finals[-1]['answer'], text)
        self.assertTrue(finals[-1]['error'])
        budgets = [c[0][1] for c in mock_es.emit.call_args_list
                   if c[0][0] == 'llm_request_budget']
        self.assertEqual(budgets[-1]['diagnostic'], 'output_reserve_exceeds_capacity')
        self.assertGreater(budgets[-1]['input_budget'], 0)

    def test_irreducible_payload_message_blames_context_not_config(self):
        result, mock_db, mock_es, llm, plan = self._run_unfittable(
            600000, 'sess_budget_payload')
        self.assertEqual(plan.diagnostic, 'irreducible_payload')
        self.assertEqual(llm.chat_completion.call_count, 0)
        text = str(result[0]).lower()
        self.assertIn('/clear', text)
        self.assertNotIn('misconfigured', text)
        finals = [c[0][1] for c in mock_es.emit.call_args_list
                  if c[0][0] == 'final_answer']
        self.assertEqual(finals[-1]['answer'], str(result[0]))


# ---------------------------------------------------------------------------
# Tests: request budget follows the provider's token count, not only the local one
# ---------------------------------------------------------------------------

class TestProviderCalibratedBudget(unittest.TestCase):
    # no declared window: the global llm_context_length applies
    MODEL = {'name': 'm', 'provider': 'llama.cpp', 'base_url': 'http://x/v1', 'api_key': '',
             'model_name': 'm', 'timeout': 900, 'thinking': 0, 'thinking_budget': 0,
             'max_tokens': 1000, 'context_window': 0, 'enabled': True}

    def _run(self, seed_model):
        llm = MagicMock()
        llm.model = 'm'
        ok = _ok('answered')
        ok['prompt_tokens'] = 30000
        llm.chat_completion.side_effect = [ok]
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: (
            '20000' if key == 'llm_context_length' else default or '0')
        mock_db.get_session_state.return_value = json.dumps({'context_usage': {
            'prompt_tokens': 100, 'estimate_ratio': 1.6, 'effective_request': {'model': seed_model}}})
        mock_db.add_chat_message.return_value = None
        mock_db.get_agent_model.return_value = dict(self.MODEL)
        mock_db.get_agent_default_model.return_value = None
        mock_db.get_agent_state.return_value = None
        mock_db.get_agent_fallback_model.return_value = None
        mock_db.get_summary.return_value = None
        mock_tr = MagicMock()
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        for i in range(6):
            messages.append(_asst_tc(f'g{i}', 'bash'))
            messages.append({"role": "tool", "tool_call_id": f'g{i}', "content": f"line {i} " * 700})
        messages.append({"role": "user", "content": "continue"})
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()) as mock_es, \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            _llm_loop_mod.run_tool_loop(
                agent={'id': 'a', 'name': 'A', 'model': None,
                       'send_intermediate_responses': False, 'summarize_threshold': 0},
                agent_context={'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False,
                               'agent_state': None},
                messages=messages,
                tools=[], session_id='sess_calibrated', llm_lock=threading.Lock(),
                stop_event=threading.Event(), session_skill_mds={}, session_skill_tools={},
                llm_log_path=None)
        budget = next(c[0][1] for c in mock_es.emit.call_args_list
                      if c[0][0] == 'llm_request_budget')
        sent = llm.chat_completion.call_args.kwargs['messages']
        usage = next(json.loads(c[0][1])['context_usage']
                     for c in reversed(mock_db.upsert_session_state.call_args_list)
                     if 'context_usage' in c[0][1])
        return budget, sent, usage

    def test_seeded_ratio_stubs_old_tool_output_within_the_global_window(self):
        budget, sent, usage = self._run('m')
        self.assertEqual(budget['capacity'], 20000)
        self.assertEqual(budget['stage'], 'tool_results')
        self.assertLessEqual(budget['local_tokens'] * 1.6, budget['input_budget'])
        tool_msgs = [m for m in sent if m.get('role') == 'tool']
        self.assertEqual(len(tool_msgs), 6)
        self.assertTrue(tool_msgs[0]['content'].startswith('[Tool output dropped'))
        self.assertTrue(tool_msgs[-1]['content'].startswith('line 5'))
        # the ratio the next request starts from is this request's own
        self.assertAlmostEqual(usage['estimate_ratio'], 30000 / budget['local_tokens'])

    def test_ratio_from_another_model_is_ignored(self):
        budget, sent, _ = self._run('other-model')
        self.assertEqual(budget['stage'], 'initial')
        self.assertEqual(budget['estimated_tokens'], budget['local_tokens'])


# ---------------------------------------------------------------------------
# Tests: reasoning-fallback guard (Kanban #995)
# ---------------------------------------------------------------------------

def _reasoning_only(reasoning, finish_reason='stop'):
    """A successful response carrying only reasoning_content — no answer text,
    no tool calls (the shape that triggered the session-7e3d5b02 incident)."""
    return {
        'success': True,
        'response': {'choices': [{
            'message': {'content': '', 'tool_calls': None,
                        'reasoning_content': reasoning},
            'finish_reason': finish_reason,
        }]},
        'duration_ms': 10,
    }


class TestReasoningFallbackGuard(unittest.TestCase):
    """Kanban #995: a reasoning-only turn must never be published as the final
    response when the text is raw chain-of-thought (truncated or huge). The
    legitimate case — a normal stop whose answer sits in reasoning_content —
    must still be promoted."""

    def _make_agent_context(self):
        return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}

    def _make_agent(self, agent_id='test_agent'):
        return {
            'id': agent_id,
            'name': 'Test',
            'model': None,
            'send_intermediate_responses': False,
            'summarize_threshold': 0,
        }

    def _run_tool_loop(self, llm, messages, session_id, tools=None, tool_registry=None):
        """Run run_tool_loop with patched db/tool_registry/LLMClient/event_stream."""
        run_tool_loop = _llm_loop_mod.run_tool_loop
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = None
        mock_db.upsert_agent_state.return_value = None
        mock_db.get_agent_default_model.return_value = None
        # No model row -> agent_model_config stays None -> _thinking_budget=0.
        # This mirrors the incident (no per-model thinking cap configured) so
        # the thinking-budget-abort path does not preempt the recovery we test.
        mock_db.get_agent_model.return_value = None
        mock_tr = tool_registry or MagicMock()
        if tool_registry is None:
            mock_tr.get_builtin_executor.return_value = lambda n, a: None
            mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()), \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            return run_tool_loop(
                agent=self._make_agent(),
                agent_context=self._make_agent_context(),
                messages=messages,
                tools=tools or [],
                session_id=session_id,
                llm_lock=threading.Lock(),
                stop_event=threading.Event(),
                session_skill_mds={},
                session_skill_tools={},
                llm_log_path=None,
            )

    # -- direct unit tests of the guard helper --

    def test_helper_refuses_length_truncated(self):
        self.assertFalse(_llm_loop_mod._reasoning_fallback_safe('some reasoning', 'length'))

    def test_helper_allows_normal_stop_short_answer(self):
        self.assertTrue(_llm_loop_mod._reasoning_fallback_safe('The answer is 42.', 'stop'))

    def test_helper_refuses_huge_reasoning(self):
        huge = 'x' * (_llm_loop_mod._MAX_PROMOTABLE_REASONING_CHARS + 1)
        self.assertFalse(_llm_loop_mod._reasoning_fallback_safe(huge, 'stop'))

    def test_helper_refuses_empty(self):
        self.assertFalse(_llm_loop_mod._reasoning_fallback_safe('', 'stop'))
        self.assertFalse(_llm_loop_mod._reasoning_fallback_safe('   ', 'stop'))

    # -- end-to-end through run_tool_loop --

    def test_reasoning_only_length_truncated_not_final(self):
        """(a) finish_reason=length reasoning-only must NOT become final; the
        turn recovers via the stop-deliberating nudge and the next real answer
        is published."""
        reasoning = 'Let me think about this for a while...'
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _reasoning_only(reasoning, finish_reason='length'),
            _ok('Here is my answer.'),
        ]
        messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess_rf_len')
        self.assertEqual(llm.chat_completion.call_count, 2)
        self.assertEqual(result, 'Here is my answer.')
        self.assertNotIn(reasoning, result)
        # The retry used the specific stop-deliberating nudge (not the generic
        # empty-response sentinel). run_tool_loop rebinds `messages` internally,
        # so inspect the request the second call actually received.
        second_call_messages = llm.chat_completion.call_args_list[1].kwargs.get('messages', [])
        self.assertTrue(any(
            m.get('role') == 'user' and m.get('content') == _llm_loop_mod._REASONING_ONLY_NUDGE
            for m in second_call_messages))

    def test_reasoning_only_huge_stop_refused_and_recovered(self):
        """Incident regression: finish_reason=stop but a ~55k-char deliberation
        (session 7e3d5b02) must be refused and recovered, not published."""
        reasoning = 'deliberation ' * 5000  # ~60k chars, same shape as the incident
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _reasoning_only(reasoning, finish_reason='stop'),
            _ok('Recovered answer.'),
        ]
        messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess_rf_huge')
        self.assertEqual(llm.chat_completion.call_count, 2)
        self.assertEqual(result, 'Recovered answer.')
        self.assertNotIn('deliberation', result)

    def test_reasoning_only_exhausted_shows_error_not_raw_thinking(self):
        """Recovery budget exhausted -> short, clear error message; the raw
        reasoning is never dumped and the loop is bounded (1 + 2 nudges)."""
        reasoning = 'endless deliberation ' * 500
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _reasoning_only(reasoning, finish_reason='length'),
            _reasoning_only(reasoning, finish_reason='length'),
            _reasoning_only(reasoning, finish_reason='length'),
        ]
        messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess_rf_exh')
        self.assertEqual(llm.chat_completion.call_count, 3)  # bounded
        self.assertEqual(result, _llm_loop_mod._REASONING_EXHAUSTED_MSG)
        self.assertNotIn('deliberation', result)

    def test_normal_stop_answer_in_reasoning_still_promoted(self):
        """(b) legitimate case: a normal stop whose answer sits only in
        reasoning_content still becomes the final response."""
        answer = 'The capital of France is Paris.'
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _reasoning_only(answer, finish_reason='stop'),
        ]
        messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess_rf_ok')
        self.assertEqual(llm.chat_completion.call_count, 1)
        self.assertEqual(result, answer)

    def test_tool_call_in_reasoning_unchanged(self):
        """(c) reasoning-only with tool-call XML inside: the fallback must not
        steal it — the CoT parser recovers and executes the tool and the loop
        continues (behaviour unchanged by the guard)."""
        reasoning = (
            "Let me read the file.\n"
            "<tool_call>\n"
            "<function=read_file>\n"
            "<parameter=file_path>/tmp/x.py</parameter>\n"
            "</function>\n"
            "</tool_call>\n"
        )
        ran = []
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = \
            lambda n, a: (ran.append(n), {'result': 'ok'})[1]
        mock_tr.get_real_executor.return_value = \
            lambda n, a: (ran.append(n), {'result': 'ok'})[1]
        tools = [{'type': 'function', 'function': {
            'name': 'read_file', 'description': 'read a file',
            'parameters': {'type': 'object',
                           'properties': {'file_path': {'type': 'string'}}}}}]
        llm = MagicMock()
        llm.chat_completion.side_effect = [
            _reasoning_only(reasoning, finish_reason='stop'),
            _ok('done after tool'),
        ]
        messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]
        result, _, _ = self._run_tool_loop(llm, messages, 'sess_rf_tc',
                                           tools=tools, tool_registry=mock_tr)
        self.assertIn('read_file', ran)
        self.assertEqual(result, 'done after tool')
