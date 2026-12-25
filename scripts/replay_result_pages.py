"""Aggregate local outputs. No network, prompts or result text in the report."""
import argparse
from collections import Counter
import json
import random
import re
from pathlib import Path
import sys

import tiktoken

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.normalizer import normalize_llm_text
from backend.token_compressor.base64_filter import strip_base64_blobs
from backend.token_compressor.compressor_registry import get_registry
from backend.token_compressor.extract_command import extract_command
from scripts.benchmark_result_pages import before, CAP


def replay(root, candidate):
    enc = tiktoken.get_encoding('cl100k_base')
    reg = get_registry()
    stats = Counter()
    rng = random.Random(1030)
    if candidate:
        from backend.result_pages import ResultPages, can_page, render_output
    for path in sorted(root.glob('*/sessions/*.jsonl')):
        calls = {}
        pages = None
        for line in path.open(encoding='utf8'):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            kind = row.get('type')
            if kind == 'turn_begin':
                calls.clear()
                pages = None
            if kind == 'tool_call':
                calls[row.get('id')] = row.get('params')
            if kind != 'tool_output' or not isinstance(row.get('content'), str):
                continue
            name = row.get('function') or ''
            raw = row['content']
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
            code = value.get('exit_code', 0) if isinstance(value, dict) else 0
            hint = extract_command(name, calls.get(row.get('tool_call_id')) or {})
            filtered = strip_base64_blobs(reg.compress(hint, code, raw))
            old = before(filtered)
            new = old
            if candidate:
                if pages is None:
                    pages = ResultPages(CAP)
                prev = len(pages)
                new = render_output(filtered, name, pages if can_page(value) else None, CAP,
                                    filtered_text=filtered != raw)
                if len(pages) > prev:
                    # Random runtime handles have variable token counts. Only
                    # normalize their spelling for repeatable offline estimates.
                    new = re.sub(r'"ref":"[a-f0-9]{16}"', f'"ref":"{rng.getrandbits(64):016x}"', new, count=1)
                    stats['references'] += 1
                    if not prev:
                        stats['turns_with_reader'] += 1
                    if len(filtered) > CAP:
                        stats['avoided_cuts'] += 1
                elif new != old:
                    stats['lossless_tables'] += 1
                    if len(filtered) > CAP:
                        stats['avoided_cuts'] += 1
            stats['results'] += 1
            stats['legacy_cuts'] += len(filtered) > CAP
            stats['before'] += len(enc.encode_ordinary(normalize_llm_text(old)))
            stats['after'] += len(enc.encode_ordinary(normalize_llm_text(new)))
    return stats


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', action='store_true')
    parser.add_argument('--root', type=Path, default=ROOT / 'agents')
    args = parser.parse_args()
    print(json.dumps(replay(args.root, args.candidate), indent=2))
