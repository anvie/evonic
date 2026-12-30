"""Only ask the task classifier when its verdict can affect planning."""

from unittest.mock import patch

import pytest

from backend.agent_runtime.runtime import _initial_agent_state


@pytest.mark.parametrize('agent', [
    {'is_subagent': True},
    {'is_subagent': True, 'always_execute': True},
    {'always_execute': True},
])
def test_fixed_mode_skips_classification_and_keeps_state_session_local(agent):
    with patch('backend.task_classifier.classify_task') as classify:
        first = _initial_agent_state(agent, [])
        first.tasks.append({'title': 'first session only'})
        second = _initial_agent_state(agent, [])
    classify.assert_not_called()
    assert second.tasks == []
    assert second.mode == 'execute'
    assert second.auto_trivial == bool(agent.get('is_subagent'))
    assert second.always_execute == (not agent.get('is_subagent'))


@pytest.mark.parametrize('verdict, mode', [('trivial', 'execute'), ('complex', 'plan')])
def test_ordinary_session_classifies_latest_user_text_once(verdict, mode):
    messages = [
        {'role': 'user', 'content': 'older task'},
        {'role': 'user', 'content': [{'type': 'image_url'}, {'type': 'text', 'text': 'new task'}]},
        {'role': 'system', 'content': 'context'},
    ]
    with patch('backend.task_classifier.classify_task', return_value=verdict) as classify:
        state = _initial_agent_state({}, messages)
    classify.assert_called_once_with('new task')
    assert state.mode == mode
    assert state.auto_trivial == (mode == 'execute')
