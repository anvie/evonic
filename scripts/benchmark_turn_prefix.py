"""Cross-turn prefix benchmark. Offline by default. Live mode uses synthetic inputs only."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import tiktoken

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.agent_state import AgentState
from backend.normalizer import normalize_llm_text


def cases(candidate=False):
    for session, code, offset in [('A', 'LIMA', 3), ('B', 'OSLO', 7)]:
        skill = 'Use this catalog for arithmetic. Unit prices in credits.\n' + '\n'.join(
            f'Product P{i:03d}: price {i * 3 + offset}, stock {200 - i}.'
            for i in range(100))
        base = (f'Synthetic test session {session}. Answer with the requested fields only. '
                'Use the current system clock and current mode. Never perform actions.')
        identity = f'## Current User\nSession code {code}.'
        history = []
        for turn, (minute, mode, item) in enumerate([(10, 'plan', 12), (11, 'plan', 63),
                                                       (12, 'execute', 37)]):
            state = AgentState(mode=mode, tasks=[
                {'id': 1, 'text': 'Check inventory', 'status': 'done' if turn == 2 else 'pending'}
            ]).render()
            clock = f'Current date/time: Tuesday, 2026-12-01, 12:{minute}:00 (WIB/UTC+7)'
            user = (f'Buy 3 units of P{item:03d} and 2 units of P004. Subtract 5 credits from the total. '
                    'Return only session code, current mode, task 1 status (pending or done), '
                    'current HH:MM and final total separated by spaces.')
            expected = f'{code} {mode} {"done" if turn == 2 else "pending"} 12:{minute} {9*item+19+5*offset}'
            if candidate:
                from backend.turn_prefix import with_turn_prefix
                parts = with_turn_prefix([{'role': 'system', 'content': v} for v in [base, identity]],
                                         {'pricing': skill}, state, clock)
                blocks = [m['content'] for m in parts]
            else:
                # Pre-P0: base with auto clock, insert state at 1, skill at 2.
                blocks = [base + '\n\n' + clock, state, '## Skill Context: pricing\n\n' + skill, identity]
            system = normalize_llm_text('\n\n'.join(blocks))
            messages = [{'role': 'system', 'content': system}, *history, {'role': 'user', 'content': user}]
            yield session, turn, messages, expected
            # Fixed teacher-forced history keeps later inputs comparable across runs.
            history.extend([messages[-1], {'role': 'assistant', 'content': expected}])


def measure(candidate):
    enc = tiktoken.get_encoding('cl100k_base')
    previous = {}
    results = []
    for session, turn, messages, _ in cases(candidate):
        tokens = enc.encode(messages[0]['content'])
        prefix = len(os.path.commonprefix([previous.get(session, []), tokens]))
        results.append((session, turn, len(tokens), prefix))
        previous[session] = tokens
    return results


def live():
    """Reproduce the bounded paid comparison. Never send project data."""
    import requests
    import secrets

    key = os.environ["DEEPSEEK_API_KEY"]
    # Different run/session/arm namespaces prevent cross-arm hits on identical
    # catalog data. The marker stays fixed throughout each three-turn run.
    run = secrets.token_hex(4)
    for candidate, session in [(False, 'A'), (True, 'B'), (True, 'A'), (False, 'B')]:
        for sid, turn, messages, expected in cases(candidate):
            if sid != session:
                continue
            marker = f"Trial {run}-{'Y' if candidate else 'X'}{session}. "
            messages[0]['content'] = marker + messages[0]['content']
            start = time.monotonic()
            response = requests.post(
                'https://api.deepseek.com/chat/completions',
                headers={'Authorization': 'Bearer ' + key},
                json={'model': 'deepseek-v4-pro', 'messages': messages,
                      'thinking': {'type': 'enabled'}, 'max_tokens': 3072},
                timeout=90, allow_redirects=False)
            response.raise_for_status()
            data = response.json()
            choice = data['choices'][0]
            answer = choice['message'].get('content') or ''
            usage = data['usage']
            print(json.dumps(dict(
                candidate=candidate, session=sid, turn=turn, seconds=round(time.monotonic()-start, 2),
                input=usage['prompt_tokens'], cached=usage.get('prompt_cache_hit_tokens'),
                output=usage['completion_tokens'], finish=choice['finish_reason'],
                correct=answer.strip() == expected,
                foreign_code=('OSLO' if sid == 'A' else 'LIMA') in answer)), flush=True)
            time.sleep(3)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true',
                        help='Send 12 paid synthetic requests using DEEPSEEK_API_KEY')
    if parser.parse_args().live:
        live()
    else:
        print(json.dumps({'before': measure(False), 'after': measure(True)}))
