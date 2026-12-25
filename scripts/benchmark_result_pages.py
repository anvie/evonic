"""Synthetic DeepSeek test only. No Evonic tool definitions, logs or user data."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import secrets
from statistics import median
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.normalizer import normalize_llm_text
from backend.tool_payload import compact_tool_json

MODEL = 'deepseek-v4-pro'
CAP = 25000
CASES = [('small', 'stock', 12, 7), ('front', 'returns', 190, 4),
         ('middle', 'sales', 190, 97), ('tail', 'stock', 190, 189),
         ('overflow', 'sales', 460, 448), ('table', 'returns', 84, 51)]


def fake_schema(name, description, fields, required):
    return {'type': 'function', 'function': {
        'name': name, 'description': description,
        'parameters': {'type': 'object', 'properties': {
            k: {'type': v} for k, v in fields.items()}, 'required': required}}}


def fake_tools():
    return [fake_schema('report_' + kind, 'Fetch the ' + kind + ' report for a branch.',
                        {'branch': 'string'}, ['branch']) for kind in ['sales', 'returns', 'stock']] + [
        fake_schema('zone_fee', 'Look up flat fee for a zone.', {'zone': 'string'}, ['zone'])]


def make_case(index):
    label, kind, count, target = CASES[index]
    rng = random.Random(1030 + index)
    rows = [(rng.randrange(11, 93), rng.randrange(102, 985), rng.choice('ABCD')) for _ in range(count)]
    report = '\n'.join(f'R{i:04d} | units {qty} | cents {price} | zone {zone} | audited | batch {i//17:02d}'
                       for i, (qty, price, zone) in enumerate(rows))
    if label == 'table':
        report = [{'item_code': f'R{i:04d}', 'units': q, 'cents': p, 'zone': z,
                   'batch_number': i // 17} for i, (q, p, z) in enumerate(rows)]
    q, p, zone = rows[target]
    net = q * p - 2 * rows[1][1]
    expected = f'{q} {p} {rows[1][1]} {zone} {net} {net + fee(zone)}'
    task = (f'Use the {kind} report of branch K{index}. For R{target:04d}, multiply units by cents, '
            'subtract twice the cents price of R0001, then add the flat fee of the target zone. '
            'Return exactly six space-separated values: target units, target cents, R0001 cents, '
            'target zone, net before fee, final total. If data is missing answer UNKNOWN.')
    return label, 'report_' + kind, report, zone, expected, task


def fee(zone):
    return dict(A=31, B=79, C=29, D=43)[zone]


def envelope(report):
    if isinstance(report, list):
        return json.dumps({'entries': report, 'count': len(report)})
    return json.dumps({'stdout': report, 'stderr': '', 'exit_code': 0})


def before(raw):
    if len(raw) > CAP:
        raw = raw[:CAP] + f'\n...[truncated — {len(raw)-CAP} chars omitted]'
    return compact_tool_json(raw)


def live(candidate, indices, run_number=1):
    """Bounded paid test. No executable tools. Only generated fixtures can reach the API."""
    import requests
    key = os.environ['DEEPSEEK_API_KEY']
    run = secrets.token_hex(5)
    for index in indices:
        label, target, report, zone, expected, task = make_case(index)
        tools = fake_tools()
        if candidate:
            from backend.result_pages import ResultPages
            pages = ResultPages(CAP, reader='slice_report')
        messages = [{'role': 'system', 'content': f'Trial {run}-{index}. Use only the fictional data '
                     'returned by functions. Fetch the right report first. Then look up the relevant fee. '
                     'Use one call at a time. Never infer missing values. Follow the requested format.'},
                    {'role': 'user', 'content': task}]
        metrics = []
        selections = []
        answer = ''
        got_report = got_fee = False
        start = time.monotonic()
        for step in range(5):
            stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
            t = time.monotonic()
            response = requests.post('https://api.deepseek.com/chat/completions',
                headers={'Authorization': 'Bearer ' + key}, timeout=100, allow_redirects=False,
                json={'model': MODEL, 'tools': tools, 'messages': messages,
                      'thinking': {'type': 'enabled'}, 'max_tokens': 2048})
            response.raise_for_status()
            result = response.json()
            usage = result['usage']
            choice = result['choices'][0]
            msg = choice['message']
            metrics.append(dict(utc=stamp, seconds=round(time.monotonic()-t, 3),
                                model=result['model'], input=usage['prompt_tokens'],
                                hit=usage.get('prompt_cache_hit_tokens'), miss=usage.get('prompt_cache_miss_tokens'),
                                output=usage['completion_tokens'], finish=choice['finish_reason']))
            calls = msg.get('tool_calls') or []
            if not calls:
                answer = ' '.join((msg.get('content') or '').split())
                break
            messages.append(msg)
            for call in calls:
                name = call['function']['name']
                try:
                    args = json.loads(call['function']['arguments'])
                except ValueError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                valid = False
                payload = '{"error":"No such record or invalid arguments"}'
                if name == target and args == {'branch': 'K' + str(index)}:
                    valid = not got_report
                    got_report = True
                    raw = envelope(report)
                    payload = before(raw)
                    if candidate:
                        if isinstance(report, list):
                            from backend.result_pages import pack_table
                            payload = pack_table(raw, 'entries') or payload
                        else:
                            payload = pages.project(raw, 'stdout') or payload
                        if pages and len(tools) == 4:
                            tools.append(fake_schema('slice_report', 'Read stored fictional report. '
                                'Use ref and optional exact find or zero-based offset and limit.',
                                {'ref':'string','offset':'integer','limit':'integer','find':'string'}, ['ref']))
                elif name == 'zone_fee' and args.get('zone') in list('ABCD'):
                    valid = got_report and not got_fee and args == {'zone': zone}
                    got_fee |= valid
                    payload = json.dumps({'fee': fee(args['zone'])}, separators=(',', ':'))
                elif candidate and name == 'slice_report':
                    page = pages.read(args)
                    valid = 'error' not in page
                    payload = json.dumps(page, separators=(',', ':'))
                selections.append([name if name in [s['function']['name'] for s in tools] else 'other', valid])
                messages.append({'role': 'tool', 'tool_call_id': call['id'],
                                 'content': normalize_llm_text(payload)})
        print(json.dumps(dict(run=run_number, candidate=candidate, case=label, size=len(report), calls=selections,
                              correct=answer == expected, operands=answer.split()[:4] == expected.split()[:4],
                              net=answer.split()[4:5] == expected.split()[4:5],
                              total=answer.split()[5:6] == expected.split()[5:6],
                              tools_ok=got_report and got_fee and all(c[1] for c in selections),
                              duration=round(time.monotonic()-start, 3), requests=metrics)), flush=True)


def summarize(tasks, rates):
    requests = [r for task in tasks for r in task['requests']]
    if not all(r['hit'] + r['miss'] == r['input'] for r in requests):
        raise ValueError('Unexpected cache accounting')
    totals = {key: sum(r[key] for r in requests) for key in ('hit', 'miss', 'input', 'output')}
    hits = sum(r['hit'] > 0 for r in requests)
    correct = sum(t['correct'] for t in tasks)
    usd = sum(totals[k] * rate for k, rate in zip(('hit', 'miss', 'output'), rates)) / 1e6
    return dict(tasks=len(tasks), requests=len(requests), **totals,
                tokens=totals['input'] + totals['output'], hits=hits,
                request_hit_pct=round(100 * hits / len(requests), 3),
                token_hit_pct=round(100 * totals['hit'] / totals['input'], 3),
                estimated_usd=round(usd, 9), per_success_usd=round(usd / correct, 9) if correct else None,
                total_seconds=round(sum(t['duration'] for t in tasks), 3),
                median_seconds=median(t['duration'] for t in tasks),
                median_request_seconds=median(r['seconds'] for r in requests),
                calls=sum(len(t['calls']) for t in tasks),
                valid_calls=sum(valid for t in tasks for _, valid in t['calls']),
                **{k: sum(t[k] for t in tasks) for k in ('tools_ok', 'operands', 'net', 'total', 'correct')})


def summary(path, rates):
    data = [json.loads(line) for line in path.read_text().splitlines()]
    pairs = {}
    for row in data:
        pair = pairs.setdefault((row['run'], row['case']), {})
        if row['candidate'] in pair:
            raise ValueError('Duplicate task')
        pair[row['candidate']] = row
    if not pairs or not all(len(p) == 2 for p in pairs.values()):
        raise ValueError('Expected matched before and after rows')
    for group, subset in [('all', list(pairs.values())),
                          ('both_correct', [p for p in pairs.values() if all(t['correct'] for t in p.values())])]:
        for candidate in [False, True]:
            if subset:
                print(json.dumps(dict(group=group, candidate=candidate,
                                      **summarize([p[candidate] for p in subset], rates))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--live', action='store_true', help='Up to 30 paid synthetic requests')
    mode.add_argument('--summary', type=Path, nargs='?',
                      const=ROOT / 'benchmarks/result_pages/deepseek_synthetic.jsonl')
    parser.add_argument('--rates', type=float, nargs=3, default=[0.022, 0.66, 1.98],
                        help='USD per million hit, miss, output. Defaults to recorded off-peak Pro rates.')
    parser.add_argument('--candidate', action='store_true')
    parser.add_argument('--run', type=int, default=1, help='Pair number for the summary')
    parser.add_argument('--case', type=int, choices=range(len(CASES)), action='append')
    args = parser.parse_args()
    indices = args.case or range(len(CASES))
    if args.summary:
        summary(args.summary, args.rates)
    elif args.live:
        live(args.candidate, list(dict.fromkeys(indices)), args.run)
    else:
        for i in indices:
            label, _, report, _, _, _ = make_case(i)
            raw = envelope(report)
            payload = before(raw)
            if args.candidate:
                from backend.result_pages import ResultPages, pack_table
                pages = ResultPages(CAP, reader='slice_report')
                view = pack_table(raw, 'entries') if isinstance(report, list) else pages.project(raw, 'stdout')
                payload = view or payload
            print(label, len(raw), len(payload))
