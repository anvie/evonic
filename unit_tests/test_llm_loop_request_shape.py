"""Primary/fallback flapping on deterministic request-shape errors (Kanban #933).

Incident: agent `airman2` on a Gemini thinking model. Request #1 succeeded with
three tool calls; request #2 was rejected with HTTP 400 "Function call is
missing a thought_signature in functionCall parts". The loop treated that as a
transient primary failure, fell back to DeepSeek and persisted
``active_fallback_model_id``. At the start of the next turn the recovery probe
("Ping", no tools) succeeded on Gemini, the flag was cleared, and the agent
flapped back — failing again on its first tool iteration.

These tests pin the two halves of the fix on the real ``run_tool_loop`` path:
* a tool-shaped probe keeps the fallback when the primary only rejects *tool*
  requests;
* a ``request_shape_error`` is served by the fallback for that turn only and is
  never persisted;
* genuine outages keep today's persist-on-fallback semantics.
"""

import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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


# ── Fixtures ────────────────────────────────────────────────────────────────

PRIMARY_ROW = {
    'id': 'primary-1', 'name': 'Gemini Neon', 'provider': 'google',
    'base_url': 'https://primary.example/v1', 'api_key': 'key-primary',
    'model_name': 'primary-model', 'timeout': 5, 'thinking': 1,
    'thinking_budget': 0, 'max_tokens': 4096, 'context_window': 32768,
    'temperature': None, 'vision_supported': 1, 'api_format': 'openai',
    'enabled': True,
}
FALLBACK_ROW = {
    'id': 'fallback-1', 'name': 'DeepSeek Flash', 'provider': 'deepseek',
    'base_url': 'https://fallback.example/v1', 'api_key': 'key-fallback',
    'model_name': 'fallback-model', 'timeout': 5, 'thinking': 0,
    'thinking_budget': 0, 'max_tokens': 4096, 'context_window': 32768,
    'temperature': None, 'vision_supported': 0, 'api_format': 'openai',
    'enabled': True,
}

SHAPE_ERROR = {
    'success': False,
    'error_type': 'request_shape_error',
    'error_detail': (
        'LLM API error: 400 - Function call is missing a thought_signature in '
        'functionCall parts.'),
    'response': {},
}
API_ERROR = {
    'success': False,
    'error_type': 'api_error',
    'error_detail': 'LLM API error: 503 - upstream unavailable',
    'response': {},
}


def _ok(content):
    return {
        'success': True,
        'response': {'choices': [{'message': {'content': content, 'tool_calls': None},
                                  'finish_reason': 'stop'}]},
        'duration_ms': 10,
    }


def _make_agent(agent_id='shape_agent'):
    return {
        'id': agent_id,
        'name': 'Shape Agent',
        'model': None,
        'send_intermediate_responses': False,
        'summarize_threshold': 0,
    }


def _make_agent_context():
    return {'user_id': 'u1', 'channel_id': 'ch1', 'is_super': False, 'agent_state': None}


class _FakeLLM:
    """Minimal stand-in for LLMClient used by the loop."""

    def __init__(self, name, result):
        self.name = name
        self.model = name
        self.result = result
        self.calls = []
        self.max_retries = None
        self.session_id = None

    def chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return dict(self.result)


def _make_factory(primary_result, fallback_result):
    created = []

    def factory(model_config=None, **kwargs):
        name = (model_config or {}).get('model_name')
        client = _FakeLLM(
            name, primary_result if name == 'primary-model' else fallback_result)
        created.append(client)
        return client

    factory.created = created
    return factory


def _persisted_flags(mock_db):
    """Every ``active_fallback_model_id`` value the loop wrote to agent_state."""
    flags = []
    for call in mock_db.upsert_agent_state.call_args_list:
        payload = call.args[0] if call.args else call.kwargs.get('state')
        try:
            state = json.loads(payload)
        except (TypeError, ValueError):
            state = {}
        flags.append(state.get('active_fallback_model_id'))
    return flags


def _run_tool_loop(llm_factory, messages, session_id, db_attrs=None, tools=None,
                   default_llm=None):
    run_tool_loop = _llm_loop_mod.run_tool_loop
    mock_db = MagicMock()
    mock_db.get_setting.side_effect = lambda key, default=None: default or '0'
    mock_db.add_chat_message.return_value = None
    mock_db.get_agent_default_model.return_value = None
    mock_db.get_agent_fallback_model.return_value = None
    mock_db.get_agent_state.return_value = '{}'
    if db_attrs:
        for key, value in db_attrs.items():
            setattr(mock_db, key, value)
    mock_tr = MagicMock()
    mock_tr.get_builtin_executor.return_value = lambda n, a: None
    mock_tr.get_real_executor.return_value = lambda n, a: None

    import backend.event_stream as _es_mod
    mock_es = MagicMock()
    with patch.object(_llm_loop_mod, 'db', mock_db), \
         patch.object(_llm_loop_mod, 'tool_registry', mock_tr), \
         patch.object(_es_mod, 'event_stream', mock_es), \
         patch.object(_llm_loop_mod, 'LLMClient', llm_factory), \
         patch.object(_llm_loop_mod, 'llm_client', default_llm or MagicMock()), \
         patch.object(_llm_loop_mod, '_new_thinking_stream', return_value=None):
        result, _, _ = run_tool_loop(
            agent=_make_agent(),
            agent_context=_make_agent_context(),
            messages=messages,
            tools=tools or [],
            session_id=session_id,
            llm_lock=threading.Lock(),
            stop_event=threading.Event(),
            session_skill_mds={},
            session_skill_tools={},
            llm_log_path=None,
        )
    return result, mock_db, mock_es


def _messages():
    return [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'go'}]


def _fallback_events(mock_es):
    return [c[0][1] for c in mock_es.emit.call_args_list if c[0][0] == 'llm_fallback']


def _base_db_attrs():
    """Fresh DB doubles for a plain primary -> fallback agent."""
    return {
        'get_agent_model': MagicMock(return_value=PRIMARY_ROW),
        'get_agent_fallback_model': MagicMock(return_value=FALLBACK_ROW),
        'get_default_model': MagicMock(return_value=None),
    }


# ── Probe regression ────────────────────────────────────────────────────────

class TestRecoveryProbeIsToolShaped(unittest.TestCase):

    def test_probe_sends_a_tool_so_a_tool_less_ping_cannot_clear_the_flag(self):
        """Primary answers plain pings but rejects tool requests -> keep fallback."""
        factory = _make_factory(SHAPE_ERROR, _ok('served by fallback'))
        mock_db_attrs = {
            'get_agent_state': MagicMock(
                return_value=json.dumps({'active_fallback_model_id': 'fallback-1'})),
            'get_model_by_id': MagicMock(return_value=FALLBACK_ROW),
            'get_agent_model': MagicMock(return_value=PRIMARY_ROW),
            'get_agent_fallback_model': MagicMock(return_value=FALLBACK_ROW),
            'get_default_model': MagicMock(return_value=None),
        }

        result, mock_db, _ = _run_tool_loop(
            factory, _messages(), 'sess-probe', db_attrs=mock_db_attrs)

        # The probe must be tool-shaped: that is what makes the failure visible.
        probe = factory.created[0]
        self.assertTrue(probe.calls, 'probe was never called')
        probe_tools = probe.calls[0].get('tools')
        self.assertIsInstance(probe_tools, list)
        self.assertEqual(len(probe_tools), 1)
        self.assertEqual(probe_tools[0]['function']['name'], 'probe')
        # One attempt only: a health check must not stall the turn.
        self.assertEqual(probe.max_retries, 0)

        # The flag must survive: the primary still cannot serve tool turns.
        flags = _persisted_flags(mock_db)
        self.assertTrue(
            all(flag == 'fallback-1' for flag in flags),
            f'fallback flag was cleared or overwritten: {flags}')
        self.assertIn('fallback', str(result).lower())


# ── Loop path: no persistence for request-shape errors ─────────────────────

class TestRequestShapeErrorDoesNotPersistFallback(unittest.TestCase):

    def test_fallback_serves_the_turn_and_nothing_is_persisted(self):
        factory = _make_factory(SHAPE_ERROR, _ok('served by fallback'))

        result, mock_db, mock_es = _run_tool_loop(
            factory, _messages(), 'sess-shape',
            db_attrs=_base_db_attrs())

        self.assertEqual(result, 'served by fallback')
        # The fallback really served the turn.
        self.assertTrue(
            any(client.name == 'fallback-model' for client in factory.created))
        # A deterministic shape error must not advertise a dead primary.
        self.assertEqual(
            mock_db.upsert_agent_state.call_args_list, [],
            'agent_state must not be touched for request_shape_error')

        events = _fallback_events(mock_es)
        self.assertTrue(events, 'no user-visible fallback signal emitted')
        message = events[-1].get('user_message', '')
        self.assertIn('request shape', message.lower())
        self.assertIn('fallback model is serving this turn', message.lower())
        self.assertNotIn('Primary model failed', message)
        self.assertEqual(events[-1].get('reason'), 'request_shape_error')

    def test_genuine_outage_still_persists_the_fallback(self):
        """5xx/timeout semantics are untouched: persist the fallback model."""
        factory = _make_factory(API_ERROR, _ok('served by fallback'))

        result, mock_db, mock_es = _run_tool_loop(
            factory, _messages(), 'sess-outage',
            db_attrs=_base_db_attrs())

        self.assertEqual(result, 'served by fallback')
        flags = _persisted_flags(mock_db)
        self.assertEqual(flags, ['fallback-1'])
        events = _fallback_events(mock_es)
        self.assertTrue(events)
        self.assertIn('switching to fallback model', events[-1]['user_message'].lower())


# ── Negative end-to-end with a fake local provider ─────────────────────────

THOUGHT_SIGNATURE_400 = json.dumps({
    'error': {
        'code': 400,
        'message': (
            'Function call is missing a thought_signature in functionCall parts. '
            'This is required for tools to work correctly.'),
        'status': 'INVALID_ARGUMENT',
    }
})

OK_COMPLETION = json.dumps({
    'id': 'chatcmpl-local',
    'model': 'fallback-model',
    'choices': [{
        'index': 0,
        'message': {'role': 'assistant', 'content': 'fallback answer'},
        'finish_reason': 'stop',
    }],
    'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
})


class _FakeProvider:
    """Tiny local HTTP server that always answers with one canned response."""

    def __init__(self, status, body):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                if length:
                    self.rfile.read(length)
                owner.requests.append(self.path)
                payload = body.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f'http://127.0.0.1:{self.port}/v1'

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TestRequestShapeErrorEndToEnd(unittest.TestCase):

    def test_real_client_400_thought_signature_falls_back_for_one_turn(self):
        primary = _FakeProvider(400, THOUGHT_SIGNATURE_400)
        fallback = _FakeProvider(200, OK_COMPLETION)
        try:
            primary_row = dict(PRIMARY_ROW, base_url=primary.base_url)
            fallback_row = dict(FALLBACK_ROW, base_url=fallback.base_url)
            mock_db_attrs = {
                'get_agent_model': MagicMock(return_value=primary_row),
                'get_agent_fallback_model': MagicMock(return_value=fallback_row),
            }
            # The loop builds real LLMClient instances for this test; keep the
            # provider route verbatim so both point at the local servers.
            with patch('models.db.db.resolve_model_config',
                       side_effect=lambda cfg: cfg), \
                 patch('backend.llm_client.LLMClient._get_cached_setting',
                       return_value=0), \
                 patch('backend.llm_client.log_api_call'):
                result, mock_db, mock_es = _run_tool_loop(
                    _llm_loop_mod.LLMClient, _messages(), 'sess-e2e',
                    db_attrs=mock_db_attrs)
        finally:
            primary.close()
            fallback.close()

        self.assertEqual(result, 'fallback answer')
        self.assertTrue(primary.requests, 'primary provider was never called')
        self.assertTrue(fallback.requests, 'fallback provider was never called')
        self.assertEqual(
            mock_db.upsert_agent_state.call_args_list, [],
            'request_shape_error must not persist a fallback model')
        events = _fallback_events(mock_es)
        self.assertTrue(events)
        self.assertEqual(events[-1].get('primary_error'), 'request_shape_error')


if __name__ == '__main__':
    unittest.main()
