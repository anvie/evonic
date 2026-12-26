"""A turn's thinking cap should not discard a complete, guarded read."""
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest

from unit_tests.test_skill_session_persistence import AGENT_ID, _llm_text, _llm_tool_call, rt


READ = {'type': 'function', 'function': {
    'name': 'read_file', 'parameters': {
        'type': 'object', 'required': ['file_path'],
        'properties': {'file_path': {'type': 'string'}, 'offset': {'type': 'integer'}},
    },
}}
NUDGE = '[thinking budget exceeded]'


def _read(path='fixture.txt', cid='first'):
    response = _llm_tool_call('read_file', {'file_path': path}, cid=cid)
    choice = response['response']['choices'][0]
    choice['finish_reason'] = 'tool_calls'
    choice['message']['reasoning_content'] = 'marker ' * 160
    return response


def _turn(rt, first, *, cap=64, session='alpha', denied=False, enabled=True,
          extra_steps=(), mode='enforced'):
    from backend.agent_runtime import llm_loop as loop
    from backend.event_stream import event_stream

    loop.db.get_agent_model.return_value = {
        'model_name': 'fixture', 'thinking': True, 'thinking_budget': cap,
        'max_tokens': 2048, 'context_window': 64000,
    }
    loop.db.get_agent_state.return_value = None
    loop.db.get_session_state.return_value = None
    rt._mock_llm.model = 'fixture'
    rt._mock_llm.provider = 'test'
    requests = []
    responses = iter([first, *extra_steps, _llm_text('finished')])

    def chat(messages, enable_thinking, **kwargs):
        requests.append((enable_thinking, deepcopy(messages)))
        return next(responses)

    rt._mock_llm.chat_completion.side_effect = chat
    execute = MagicMock(return_value={'result': 'fixture data'})
    rt._mock_tr.get_real_executor.return_value = execute
    ctx = dict(id=AGENT_ID, session_id=session, user_id='fixture',
               assigned_tool_ids=['read_file'], is_super=False)
    event_stream.emit.reset_mock()
    with patch.object(loop, 'LLMClient', return_value=rt._mock_llm), \
         patch.object(loop, 'REUSE_OVER_BUDGET_READS', enabled), \
         patch.object(loop, 'REQUEST_BUDGET_MODE', mode), \
         patch('models.chatlog.chatlog_manager'), \
         patch('backend.plugin_manager.check_tool_guards',
               return_value={'error': 'denied'} if denied else None) as guard:
        answer, _, _ = rt._run_tool_loop(
            {'id': AGENT_ID}, ctx, [{'role': 'user', 'content': 'Read the fixture'}],
            [deepcopy(READ)], session)
    assert answer == 'finished'
    assert len(requests) == 2 + len(extra_steps)
    events = [call.args[1] for call in event_stream.emit.call_args_list
              if call.args[0] == 'thinking_budget_exceeded']
    return requests, events, execute, guard


def test_complete_read_stays_in_history_and_budget_is_turn_local(rt):
    from backend.agent_runtime.llm_loop import _READ_FOLLOWUP
    first = _read()
    requests, events, execute, guard = _turn(rt, first)
    assert [flag for flag, _ in requests] == [True, False]
    assert [e['retry'] for e in events] == [False]
    guard.assert_called_once()
    execute.assert_called_once_with('read_file', {'file_path': 'fixture.txt'})
    history = requests[1][1]
    assert NUDGE not in str(history)
    assistant, result, check = history[-3:]
    assert check == {'role': 'user', 'content': _READ_FOLLOWUP}
    assert history[:-3] == requests[0][1]
    assert assistant['tool_calls'] == first['response']['choices'][0]['message']['tool_calls']
    assert assistant['reasoning_content'] == ('marker ' * 160).strip()
    assert result['role'] == 'tool' and result['tool_call_id'] == 'first'
    assert 'fixture data' in result['content']

    other, events, _, _ = _turn(rt, _read('other.txt'), session='beta', cap=0)
    assert other[0][0] is True
    assert 'fixture.txt' not in str(other)
    assert _READ_FOLLOWUP not in str(other)
    assert not events


def test_followup_is_only_on_next_request_and_never_saved(rt):
    from backend.agent_runtime.llm_loop import _READ_FOLLOWUP, db

    requests, events, execute, _ = _turn(rt, _read(), extra_steps=[_read('next.txt', 'second')])
    assert [e['retry'] for e in events] == [False]
    assert execute.call_count == 2
    assert [_READ_FOLLOWUP in str(messages) for _, messages in requests] == [False, True, False]
    assert _READ_FOLLOWUP not in str(db.add_chat_message.call_args_list)
    assert requests[2][1][-1]['tool_call_id'] == 'second'


def test_failed_followup_keeps_original_user_and_read_for_fallback(rt):
    from backend.agent_runtime.llm_loop import _READ_FOLLOWUP, db

    db.get_agent_fallback_models.return_value = [
        {'id': 'backup', 'model_name': 'backup', 'context_window': 8192, 'max_tokens': 1024}]
    failure = {'success': False, 'error_type': 'request_shape_error'}
    requests, _, execute, _ = _turn(rt, _read(), extra_steps=[failure])
    assert requests[1][1][-1]['content'] == _READ_FOLLOWUP
    assert requests[2][1] == requests[1][1][:-1]
    assert requests[2][1][-1]['role'] == 'tool'
    execute.assert_called_once()


@pytest.mark.parametrize('enabled,mode', [(False, 'enforced'), (True, 'shadow'), (True, 'off')])
def test_disabled_preserves_budget_retry_even_for_complete_reads(rt, enabled, mode):
    requests, events, execute, guard = _turn(rt, _read(), enabled=enabled, mode=mode)
    assert [e['retry'] for e in events] == [True]
    assert NUDGE in requests[1][1][-1]['content']
    execute.assert_not_called()
    guard.assert_not_called()


def test_guard_can_still_block_over_budget_read(rt):
    requests, events, execute, guard = _turn(rt, _read(), denied=True)
    assert [e['retry'] for e in events] == [False]
    guard.assert_called_once()
    execute.assert_not_called()
    assert 'denied' in next(m['content'] for m in requests[1][1] if m['role'] == 'tool')


@pytest.mark.parametrize('kind', ['text', 'truncated', 'malformed', 'refusal', 'missing_finish'])
def test_incomplete_or_unverified_answer_still_retries_once(rt, kind):
    first = _read()
    choice = first['response']['choices'][0]
    msg = choice['message']
    if kind == 'text':
        del msg['tool_calls']
        msg['content'] = 'possibly incomplete'
        choice['finish_reason'] = 'stop'
    elif kind == 'truncated':
        choice['finish_reason'] = 'length'
    elif kind == 'malformed':
        msg['tool_calls'][0]['function']['arguments'] = '{'
    elif kind == 'refusal':
        msg['refusal'] = 'refused'
    else:
        del choice['finish_reason']
    requests, events, execute, guard = _turn(rt, first)
    assert [flag for flag, _ in requests] == [True, False]
    assert [e['retry'] for e in events] == [True]
    assert NUDGE in requests[1][1][-1]['content']
    assert not any(m.get('tool_calls') for m in requests[1][1])
    execute.assert_not_called()
    guard.assert_not_called()


@pytest.mark.parametrize('args', ['[]', '{}', '{"file_path":null}', '{"file_path":""}',
                                  '{"file_path":"a","offset":true}', '{"file_path":"a","x":1}'])
def test_invalid_read_arguments_do_not_suppress_recovery(rt, args):
    from backend.agent_runtime.llm_loop import _can_keep_budget_tool_calls as keep
    choice = _read()['response']['choices'][0]
    choice['message']['tool_calls'][0]['function']['arguments'] = args
    assert not keep(choice, [READ], None)


def test_batch_must_be_entirely_read_only_offered_and_match_required_tool(rt):
    from backend.agent_runtime.llm_loop import _can_keep_budget_tool_calls as keep
    choice = _read()['response']['choices'][0]
    calls = choice['message']['tool_calls']
    calls.extend(_read('other.txt', 'second')['response']['choices'][0]['message']['tool_calls'])
    assert keep(choice, [READ], 'read_file')
    assert not keep(choice, [], None)
    assert not keep(choice, [READ], 'calculator')
    calls[1]['id'] = 'first'
    assert not keep(choice, [READ], None)
    calls[1]['id'] = 'second'
    write = deepcopy(READ)
    write['function']['name'] = calls[1]['function']['name'] = 'write_file'
    assert not keep(choice, [READ, write], None)
