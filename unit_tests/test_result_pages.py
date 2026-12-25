"""Retrieval must not re-execute tools or cross a turn/session boundary."""
import json
from unittest.mock import MagicMock, patch

import pytest

from backend.result_pages import READER, ResultPages, reader_schema, render_output
from backend.tool_payload import compact_tool_json
from unit_tests.test_skill_session_persistence import AGENT_ID, _llm_text, _llm_tool_call, rt

CAP = 25000
TEXT = 'prefix row\n' * 1350 + 'IN_MIDDLE' + ' ending row\n' * 1700
RAW = json.dumps({'stdout': TEXT, 'stderr': '', 'exit_code': 0})


def preview(store, raw=RAW):
    return json.loads(render_output(raw, 'bash', store, store.cap))['stdout']


def test_exact_pagination_and_literal_lookup_with_no_reexecution():
    store = ResultPages(CAP)
    receipt = preview(store)
    ref = receipt['ref']
    assert receipt['head'] == TEXT[:receipt['next_offset']]
    assert receipt['tail'] == TEXT[receipt['tail_offset']:]
    assert 'IN_MIDDLE' not in str(receipt)
    assert 'IN_MIDDLE' in store.read({'ref': ref, 'find': 'IN_MIDDLE'})['result']
    assert store.read({'ref': ref, 'find': '.*'})['found'] is False
    assert store.read({'ref': ref, 'find': 'prefix', 'offset': 20000})['found'] is False
    parts, offset = [], 0
    while offset is not None:
        page = store.read({'ref': ref, 'offset': offset, 'limit': 997})
        assert page['offset'] == offset
        parts.append(page['result'])
        offset = page['next_offset']
    assert ''.join(parts) == TEXT
    assert store.read({'ref': ref, 'offset': len(TEXT)})['next_offset'] is None
    assert 'error' in ResultPages(CAP).read({'ref': ref})


def test_json_escape_expansion_still_returns_matching_unicode_page():
    text = 'abc ' * 1500 + '😀' * 5000 + 'end ' * 1200
    store = ResultPages(4096)
    ref = preview(store, json.dumps({'stdout': text}))['ref']
    page = store.read({'ref': ref, 'find': '😀' * 256, 'limit': 4096})
    assert '😀' * 256 in page['result']
    assert len(json.dumps(page)) <= 4096
    assert page['result'] == text[page['offset']:page['next_offset']]


@pytest.mark.parametrize('args', [{'offset': -1}, {'offset': True}, {'offset': 10**9},
                                  {'limit': 0}, {'limit': 4097}, {'limit': 3.1}, {'limit': None},
                                  {'find': []}, {'find': ''}, {'find': 'x'*257},
                                  {'ref': []}, {'path': '/etc/passwd'}])
def test_invalid_args_fail_closed(args):
    pages = ResultPages(CAP)
    ref = preview(pages)['ref']
    assert 'error' in pages.read({'ref': ref, **args})


def test_no_eviction_of_live_refs_when_full():
    store = ResultPages(CAP, max_bytes=40000)
    ref = preview(store)['ref']
    assert render_output(RAW, 'bash', store, CAP) == render_output(RAW, 'bash', None, CAP)
    assert len(store) == 1 and store.read({'ref': ref})['result'] == TEXT[:1600]


def test_envelope_and_filtered_text_only():
    pages = ResultPages(CAP)
    out = json.loads(render_output(RAW, 'runpy', pages, CAP))
    assert out['stderr'] == '' and out['exit_code'] == 0
    raw = json.dumps({'text': TEXT, 'http_status': 200, 'title': 'example'})
    web = json.loads(render_output(raw, 'web_fetch', pages, CAP))
    assert web['text']['partial'] and web['http_status'] == 200 and web['title'] == 'example'
    filtered = TEXT.replace('IN_MIDDLE', '[FILTERED]')
    view = json.loads(render_output(filtered, 'bash', pages, CAP, filtered_text=True))
    ref = view['result']['ref']
    assert pages.read({'ref': ref, 'find': 'IN_MIDDLE'})['found'] is False


@pytest.mark.parametrize('change', [{'error': 'denied'}, {'exit_code': 2}, {'stderr': 'important'},
                                    {'level': 'requires_approval'}, {'blocked_by': 'guard'},
                                    {'status': 'error'}, {'stdout': '[WARNING] ' + TEXT}])
def test_preserve_diagnostics_and_fallback(change):
    store = ResultPages(CAP)
    raw = json.dumps({'stdout': TEXT[:16000], **change})
    assert render_output(raw, 'bash', store, CAP) == render_output(raw, 'bash', None, CAP)
    assert not store


def test_unknown_and_native_paginated_tools_are_unchanged():
    store = ResultPages(CAP)
    for name in ('read_file', 'read_attachment', 'use_skill', 'plugin_tool', READER):
        assert render_output(RAW, name, store, CAP) == render_output(RAW, name, None, CAP)
    assert not store
    assert render_output(RAW, 'bash', None, CAP).endswith('chars omitted]')


def test_table_projection_preserves_every_value_and_field_order():
    rows = [{'document_name': f'{i}.txt', 'nested_values': [None, '', i, True]} for i in range(70)]
    raw = json.dumps({'matches': rows, 'total_matches': 70})
    table = json.loads(render_output(raw, 'Grep', ResultPages(CAP), CAP))
    data = table['matches']
    assert [dict(zip(data['columns'], row)) for row in data['rows']] == rows
    assert table['total_matches'] == 70
    rows[-1] = dict(reversed(list(rows[-1].items())))
    raw = json.dumps({'matches': rows})
    assert render_output(raw, 'Grep', ResultPages(CAP), CAP) == compact_tool_json(raw)


def test_budget_stub_retains_ref_but_no_content():
    from backend.agent_runtime.request_budget import _stub_old_results
    from unit_tests.test_request_budget import _bash_history
    history = _bash_history(4)
    store = ResultPages(CAP)
    history[3]['content'] = render_output(RAW, 'bash', store, CAP)
    stubbed, _ = _stub_old_results(history, 1)
    stub = json.loads(stubbed[3]['content'])
    assert set(stub) == {'ref', 'read'} and stub['read'] == READER
    assert store.read({'ref': stub['ref']})['result'] == TEXT[:1600]


def run_loop(rt, handler, session='pager-test', *, extra=(), subagent=False):
    tools = [{'type': 'function', 'function': {'name': 'bash'}}] + list(extra)
    rt._mock_llm.chat_completion.side_effect = handler
    ctx = {'id': AGENT_ID, 'user_id': 'test', 'session_id': session,
           'assigned_tool_ids': ['bash'], 'is_subagent': subagent, 'is_super': False}
    return rt._run_tool_loop({'id': AGENT_ID}, ctx,
                             [{'role': 'user', 'content': 'get data'}], tools, session)


def test_loop_guards_redaction_and_schema_stability(rt):
    data = TEXT.replace('IN_MIDDLE', 'IN_MIDDLE password=demo-placeholder\n' + 'A'*1800)
    executor = MagicMock(return_value={'stdout': data, 'exit_code': 0})
    rt._mock_tr.get_real_executor.return_value = executor
    views = []

    def respond(*args, **kwargs):
        views.append(kwargs['tools'])
        if len(views) == 1:
            return _llm_tool_call('bash', {'script': 'mock-report'})
        value = json.loads(kwargs['messages'][-1]['content'])
        if len(views) == 2:
            return _llm_tool_call(READER, {'ref': value['stdout']['ref'], 'find': 'IN_MIDDLE'}, cid='page')
        assert 'IN_MIDDLE' in value['result'] and '[REDACTED]' in value['result']
        assert 'demo-placeholder' not in value['result'] and 'A'*1000 not in value['result']
        return _llm_text()

    with patch('backend.plugin_manager.check_tool_guards', return_value=None) as guard:
        _, trace, _ = run_loop(rt, respond)
    assert [c.args[1] for c in guard.call_args_list] == ['bash', READER]
    assert views[1] == views[0] + [reader_schema()] == views[2]
    assert len(trace[0]['result']['stdout']) > CAP
    executor.assert_called_once()
    run_loop(rt, [_llm_text()], 'other-session')
    assert rt._mock_llm.chat_completion.call_args.kwargs['tools'] == views[0]


@pytest.mark.parametrize('deny', ['guard', 'epoch'])
def test_loop_rechecks_access_before_read(rt, deny):
    executor = MagicMock(return_value={'stdout': TEXT})
    rt._mock_tr.get_real_executor.return_value = executor
    calls = []

    def respond(*args, **kwargs):
        calls.append(kwargs['tools'])
        if len(calls) == 1:
            return _llm_tool_call('bash', {'script': 'mock-report'})
        value = json.loads(kwargs['messages'][-1]['content'])
        if len(calls) == 2:
            if deny == 'epoch':
                rt.bump_context_epoch('pager-test')
            return _llm_tool_call(READER, {'ref': value['stdout']['ref'], 'find': 'IN_MIDDLE'}, cid='p')
        assert 'error' in value and 'IN_MIDDLE' not in str(value)
        return _llm_text()

    def guard(agent_id, name, args, ctx):
        if name == READER and deny == 'guard':
            return {'error': 'denied'}

    with patch('backend.plugin_manager.check_tool_guards', side_effect=guard):
        run_loop(rt, respond)
    assert len(calls) == 3
    executor.assert_called_once()


@pytest.mark.parametrize('mode', ['off', 'collision', 'limited', 'subagent'])
def test_unavailable_reader_never_replaces_full_output(rt, mode):
    rt._mock_tr.get_real_executor.return_value = lambda name, args: {'stdout': TEXT[:14000]}
    extra = [reader_schema()] if mode == 'collision' else []
    with patch('backend.agent_runtime.llm_loop.TOOL_RESULT_PAGING', mode != 'off'), \
            patch('backend.agent_runtime.llm_loop.MAX_TOOL_ITERATIONS', 2 if mode == 'limited' else 20):
        run_loop(rt, [_llm_tool_call('bash', {'script': 'mock-report'}), _llm_text()],
                 extra=extra, subagent=mode == 'subagent')
    sent = rt._mock_llm.chat_completion.call_args.kwargs
    assert json.loads(sent['messages'][-1]['content'])['stdout'] == TEXT[:14000]
    assert sent['tools'].count(reader_schema()) == len(extra)


@pytest.mark.parametrize('prefix', ['\n', '\t', '😀', 'é', '\\', '\\\n'])
def test_blob_filter_preserves_json_escapes_before_data(prefix):
    from backend.token_compressor.base64_filter import strip_base64_blobs
    raw = json.dumps({'stdout': prefix + 'B' * 1200})
    cleaned = json.loads(strip_base64_blobs(raw))['stdout']
    assert cleaned.startswith(prefix + '[BASE64_') and 'B' * 1200 not in cleaned


def test_discovery_after_paging_keeps_reader_and_prefix(rt):
    from scripts.benchmark_tool_exposure import fixture
    other = [t for t in fixture() if t['function']['name'] != 'bash']
    rt._mock_tr.get_real_executor.return_value = lambda name, args: {'stdout': TEXT}
    steps = iter([_llm_tool_call('bash', {'script': 'mock-report'}),
                  _llm_tool_call('load_tool_schemas', {}, cid='expand'),
                  _llm_tool_call('calculator', {'expression': '3+5'}, cid='calculate'),
                  _llm_text()])
    views = []

    def respond(*args, **kwargs):
        views.append(kwargs['tools'])
        return next(steps)

    run_loop(rt, respond, extra=other)
    assert views[1] == views[0] + [reader_schema()]
    assert views[2][:len(views[1])] == views[1]
    assert views[2] == views[3]


def test_reader_survives_legacy_pruning(rt):
    rt._mock_tr.get_real_executor.return_value = lambda name, args: {'stdout': TEXT}
    run_loop(rt, [_llm_tool_call('bash', {'script': f'mock-report {n}'}, cid=f'cmd{n}')
                  for n in range(3)] + [_llm_text()])
    assert reader_schema() in rt._mock_llm.chat_completion.call_args.kwargs['tools']


def test_measurements_include_failed_tasks_and_billed_output():
    from scripts.benchmark_result_pages import summarize
    task = dict(duration=1, calls=[], tools_ok=False, operands=False, net=False,
                correct=False, total=False, requests=[dict(input=15, hit=10, miss=5, output=2, seconds=1)])
    stats = summarize([task, dict(task, correct=True)], [1, 2, 3])
    assert stats['tokens'] == 34 and stats['hits'] == 2
    assert stats['per_success_usd'] == 52 / 1_000_000
