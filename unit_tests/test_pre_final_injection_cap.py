"""
Unit tests for the per-turn cap on pre-final interceptor injections (task #1011).

Background: interceptors may reject the model's candidate final answer and force
another loop iteration. Before the cap, a mis-tuned interceptor could reject the
answer indefinitely (session airman2-3b2f3474: 52 consecutive rejections in one
turn, 358 LLM calls for ~10 seconds of work).

Covered here:
- one always-injecting interceptor is bounded by its per-interceptor allowance
  and the candidate answer is then delivered;
- two always-injecting interceptors each get their own allowance, then the
  aggregate budget stops the loop;
- a fresh interceptor cannot extend the turn past the aggregate budget once
  other interceptors already consumed it;
- the cap emits exactly one system note + one warning per turn;
- ``inject_queue`` still injects as before (no regression);
- interceptor attribution (``with_sources``) keeps the historical return shape
  by default.
"""

import sys
import os
import types
import threading
import unittest
import queue
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# backend.agent_runtime.__init__ instantiates a global AgentRuntime() (starts
# non-daemon queue workers) so importing the package hangs the test process.
# Same strategy as unit_tests/test_llm_loop_recovery.py: pre-stub the package,
# load the three submodules llm_loop.py imports at module level, then load
# llm_loop.py itself.
import importlib.util as _ilu
import backend as _backend_pkg

_AR_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'backend', 'agent_runtime',
)

_SAVED_AR = sys.modules.get('backend.agent_runtime')

if not isinstance(_SAVED_AR, types.ModuleType) or not hasattr(_SAVED_AR, 'AgentRuntime'):
    _ar_stub = types.ModuleType('backend.agent_runtime')
    _ar_stub.__path__ = [_AR_PATH]
    _ar_stub.__package__ = 'backend.agent_runtime'
    sys.modules['backend.agent_runtime'] = _ar_stub
    _backend_pkg.agent_runtime = _ar_stub
    _ar_stub.agent_runtime = MagicMock(name='agent_runtime_singleton')
    _ar_stub.AgentRuntime = MagicMock(name='AgentRuntime')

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

import backend.plugin_hooks as _ph
from backend.agent_runtime.llm_tool_executor import MAX_INJECTIONS_PER_LOOP

_ANSWER = 'The answer is 42.'
_CAP_NOTE = _llm_loop_mod._PRE_FINAL_INJECTION_CAP_NOTE
_MAX_PER_TURN = _llm_loop_mod.MAX_PRE_FINAL_INJECTIONS_PER_TURN
_MAX_PER_SOURCE = _llm_loop_mod.MAX_PRE_FINAL_INJECTIONS_PER_INTERCEPTOR


# ---------------------------------------------------------------------------
# Interceptors under test (module-level so attribution gives a stable id)
# ---------------------------------------------------------------------------

def _always_inject_a(agent_id, content, messages, session_id=None):
    return {'inject': '[REMINDER] interceptor A wants another pass'}


def _always_inject_b(agent_id, content, messages, session_id=None):
    return {'inject': '[REMINDER] interceptor B wants another pass'}


def _batch_inject(agent_id, content, messages, session_id=None):
    """One intercepted answer that injects several messages at once."""
    return {'inject': [
        {'role': 'user', 'content': '[REMINDER] batch message one'},
        {'role': 'user', 'content': '[REMINDER] batch message two'},
    ]}


def _ok(content=_ANSWER):
    return {
        'success': True,
        'response': {'choices': [{'message': {'content': content, 'tool_calls': None},
                                  'finish_reason': 'stop'}]},
        'duration_ms': 10,
    }


class _Base(unittest.TestCase):
    """Runs run_tool_loop against a fake LLM with a magic-mock DB."""

    def setUp(self):
        self._registered = []

    def tearDown(self):
        for fn in self._registered:
            _ph.unregister_message_interceptor(fn)
        self._registered = []

    def _register(self, fn):
        _ph.register_message_interceptor(fn)
        self._registered.append(fn)
        return fn

    def _make_agent(self, agent_id='cap_agent'):
        return {
            'id': agent_id,
            'name': 'Cap Test',
            'model': None,
            'send_intermediate_responses': False,
            'summarize_threshold': 0,
        }

    def _run_tool_loop(self, llm, messages, session_id, inject_queue=None):
        mock_db = MagicMock()
        mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
        mock_db.add_chat_message.return_value = 1
        mock_db.upsert_agent_state.return_value = None
        mock_db.get_agent_default_model.return_value = None
        mock_tr = MagicMock()
        mock_tr.get_builtin_executor.return_value = lambda n, a: None
        mock_tr.get_real_executor.return_value = lambda n, a: None
        import backend.event_stream as _es_mod
        with patch.object(_llm_loop_mod, 'db', mock_db), \
             patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
             patch.object(_es_mod, 'event_stream', MagicMock()), \
             patch.object(_llm_loop_mod, 'LLMClient', return_value=llm), \
             patch.object(_llm_loop_mod, 'llm_client', llm):
            result = _llm_loop_mod.run_tool_loop(
                agent=self._make_agent(),
                agent_context={'user_id': 'u1', 'channel_id': 'ch1',
                               'is_super': False, 'agent_state': None},
                messages=messages,
                tools=[],
                session_id=session_id,
                llm_lock=threading.Lock(),
                stop_event=threading.Event(),
                session_skill_mds={},
                session_skill_tools={},
                llm_log_path=None,
                inject_queue=inject_queue,
            )
        return result, mock_db

    @staticmethod
    def _system_notes(mock_db):
        return [
            c for c in mock_db.add_chat_message.call_args_list
            if c.args and c.args[0] == 'cap-sess' and c.args[1] == 'system'
        ]

    @staticmethod
    def _llm_prompt_text(llm):
        """All message contents the fake LLM was shown across its calls."""
        parts = []
        for call in llm.chat_completion.call_args_list:
            msgs = (call.kwargs or {}).get('messages')
            if msgs is None and call.args:
                msgs = call.args[0]
            for m in msgs or []:
                if m.get('role') == 'user':
                    parts.append(str(m.get('content')))
        return '\n'.join(parts)


class TestPreFinalInjectionCap(_Base):

    def test_always_injecting_interceptor_is_capped_and_answer_delivered(self):
        """One interceptor that always wants changes gets its allowance, then the answer is delivered."""
        self._register(_always_inject_a)
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok() for _ in range(10)]
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]

        with self.assertLogs('backend.agent_runtime.llm_loop', level='WARNING') as logs:
            result, mock_db = self._run_tool_loop(llm, messages, 'cap-sess')

        # Accepted rejections are bounded by the per-interceptor allowance...
        self.assertEqual(llm.chat_completion.call_count, _MAX_PER_SOURCE + 1)
        self.assertLessEqual(_MAX_PER_SOURCE, _MAX_PER_TURN)
        # ...and the answer is delivered instead of being rejected forever.
        self.assertIn(_ANSWER, str(result))
        self.assertTrue(any('Pre-final interceptor cap reached' in line
                            for line in logs.output))
        # Exactly one warning, naming the offending interceptor.
        self.assertEqual(
            sum('Pre-final interceptor cap reached' in line for line in logs.output), 1)
        self.assertIn('_always_inject_a', logs.output[-1])
        # Exactly one timeline system note explaining the delivery.
        self.assertEqual(len(self._system_notes(mock_db)), 1)
        note = self._system_notes(mock_db)[0]
        self.assertEqual(note.args[2], _CAP_NOTE)
        self.assertTrue(note.kwargs['metadata']['pre_final_injection_cap'])

    def test_two_interceptors_each_get_their_allowance_then_cap_applies(self):
        """Both interceptors get their per-id allowance; the shared budget then stops the loop."""
        self._register(_always_inject_a)
        self._register(_always_inject_b)
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok() for _ in range(10)]
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]

        with self.assertLogs('backend.agent_runtime.llm_loop', level='WARNING') as logs:
            result, mock_db = self._run_tool_loop(llm, messages, 'cap-sess')

        # Each accepted answer carries one injection from each interceptor, so
        # the two per-id allowances are consumed on the same two answers.
        self.assertEqual(llm.chat_completion.call_count, _MAX_PER_SOURCE + 1)
        self.assertIn(_ANSWER, str(result))
        warning = next(line for line in logs.output
                       if 'Pre-final interceptor cap reached' in line)
        self.assertIn('_always_inject_a', warning)
        self.assertIn('_always_inject_b', warning)
        # The aggregate counter never exceeds the per-turn budget.
        self.assertLessEqual(_MAX_PER_SOURCE, _MAX_PER_TURN)
        self.assertEqual(len(self._system_notes(mock_db)), 1)

    def test_aggregate_budget_stops_a_fresh_interceptor(self):
        """A new interceptor cannot extend the turn past the aggregate per-turn budget."""
        self._register(_always_inject_a)
        final_seen = {'n': 0}

        def _late_b(agent_id, content, messages, session_id=None):
            # Only eligible for final answers, and only from the 3rd one on, so
            # interceptor A has already consumed the aggregate budget.
            if content != _ANSWER:
                return None
            final_seen['n'] += 1
            if final_seen['n'] < 3:
                return None
            return {'inject': '[REMINDER] late interceptor wants another pass'}

        self._register(_late_b)
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok() for _ in range(10)]
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]

        with self.assertLogs('backend.agent_runtime.llm_loop', level='WARNING') as logs:
            result, mock_db = self._run_tool_loop(llm, messages, 'cap-sess')

        # A rejects answers 1-2 (its allowance), the late interceptor is accepted
        # as the 3rd accepted answer, then the aggregate budget blocks answer 4.
        self.assertEqual(llm.chat_completion.call_count, _MAX_PER_TURN + 1)
        self.assertIn(_ANSWER, str(result))
        self.assertTrue(any('late_b' in line and 'Pre-final interceptor cap reached' in line
                            for line in logs.output))
        self.assertEqual(len(self._system_notes(mock_db)), 1)


    def test_batch_injection_counts_once_per_intercepted_answer(self):
        """Several messages injected for one answer consume one unit of the budget, not one each."""
        self._register(_batch_inject)
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok() for _ in range(10)]
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]

        with self.assertLogs('backend.agent_runtime.llm_loop', level='WARNING') as logs:
            result, mock_db = self._run_tool_loop(llm, messages, 'cap-sess')

        # Two accepted answers (per-interceptor allowance), each carrying two
        # injected messages -> the third answer is delivered.
        self.assertEqual(llm.chat_completion.call_count, _MAX_PER_SOURCE + 1)
        self.assertIn(_ANSWER, str(result))
        prompt = self._llm_prompt_text(llm)
        self.assertIn('[REMINDER] batch message one', prompt)
        self.assertIn('[REMINDER] batch message two', prompt)
        self.assertTrue(any('Pre-final interceptor cap reached' in line
                            for line in logs.output))
        self.assertEqual(len(self._system_notes(mock_db)), 1)


class TestInjectQueueUnaffected(_Base):

    def test_inject_queue_still_injects_every_queued_message(self):
        """The queued-injection path is untouched: every queued item still lands in the transcript."""
        inject_queue = queue.Queue()
        for i in range(MAX_INJECTIONS_PER_LOOP + 2):
            inject_queue.put({'content': f'queued task {i}'})
        llm = MagicMock()
        llm.chat_completion.side_effect = [_ok('Queued work done.')]
        messages = [{'role': 'system', 'content': 'sys'},
                    {'role': 'user', 'content': 'go'}]

        result, mock_db = self._run_tool_loop(llm, messages, 'cap-sess',
                                             inject_queue=inject_queue)

        # Every queued item (more than MAX_INJECTIONS_PER_LOOP) still reaches
        # the model, merged into a single user turn.
        joined = self._llm_prompt_text(llm)
        for i in range(MAX_INJECTIONS_PER_LOOP + 2):
            self.assertIn(f'queued task {i}', joined)
        self.assertIn('Queued work done.', str(result))
        # The new interceptor cap must not touch the queue path.
        self.assertEqual(self._system_notes(mock_db), [])
        self.assertEqual(MAX_INJECTIONS_PER_LOOP, 5)


class TestInterceptorAttribution(unittest.TestCase):
    """``with_sources`` is additive: default shape unchanged, opt-in returns ids."""

    def setUp(self):
        _ph.register_message_interceptor(_always_inject_a)
        _ph.register_message_interceptor(_always_inject_b)

    def tearDown(self):
        _ph.unregister_message_interceptor(_always_inject_a)
        _ph.unregister_message_interceptor(_always_inject_b)

    def test_default_shape_is_a_flat_message_list(self):
        injections = _ph.run_message_interceptors('agent', 'final answer', [])
        self.assertEqual(len(injections), 2)
        for inj in injections:
            self.assertIsInstance(inj, dict)
            self.assertEqual(inj['role'], 'user')

    def test_with_sources_attributes_each_injection(self):
        injections = _ph.run_message_interceptors(
            'agent', 'final answer', [], with_sources=True)
        self.assertEqual(len(injections), 2)
        sources = [src for src, _ in injections]
        self.assertTrue(any(src.endswith('_always_inject_a') for src in sources))
        self.assertTrue(any(src.endswith('_always_inject_b') for src in sources))
        for _src, msg in injections:
            self.assertEqual(msg['role'], 'user')


if __name__ == '__main__':
    unittest.main(verbosity=2)
