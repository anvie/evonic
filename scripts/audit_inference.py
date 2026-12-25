"""Aggregate local Evonic trace files without exporting prompts, tool data or IDs."""
import argparse
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import tiktoken

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def replay_tool(content, compact):
    # HTTP traces contain typographic quotes after normalize_llm_text.
    # Reconstruct only for offline comparison, never for runtime delivery.
    from backend.normalizer import normalize_llm_text
    raw = content.replace("“", '"').replace("’", "'")
    normalized = raw != content
    if normalized and normalize_llm_text(raw) != content:
        return content
    new = compact(raw)
    if new == raw:
        return content
    if json.loads(new) != json.loads(raw):
        raise ValueError("Replay changed a tool value")
    return normalize_llm_text(new) if normalized else new


def clock_layouts(value, pattern):
    matches = re.findall(pattern, value)
    marker = "\n\n## Agent State\n"
    if len(matches) != 1 or value.count(marker) != 1:
        return None
    clock = matches[0]
    base, tail = value.replace(clock, "").split(marker)
    if value.index(clock) > value.index(marker):
        return None
    return (base + clock + marker + tail,
            base + marker + tail + clock)


def report_role(message):
    role = message.get("role")
    return role if role in ("system", "developer", "user", "assistant", "tool", "function") else "other"


def audit(root, compact):
    encoding = tiktoken.get_encoding("cl100k_base")

    @lru_cache(maxsize=2048)
    def tokens(value):
        return len(encoding.encode_ordinary(value))

    @lru_cache(maxsize=512)
    def replay(value):
        return replay_tool(value, compact)

    totals = Counter()
    groups = defaultdict(Counter)
    # Deployment aliases and custom agent labels may identify a tenant.
    # Keep independent groups without exporting names or stable identifiers.
    labels = {'model': {}, 'kind': {}}

    sizes = Counter()
    transitions = Counter()
    samples = defaultdict(list)
    for path in sorted(root.glob("*/llm_traces/*.jsonl")):
        totals["files"] += 1
        previous = None
        seen = set()
        with path.open(encoding="utf8") as stream:
            for line in stream:
                totals["records"] += 1
                try:
                    row = json.loads(line)
                except ValueError:
                    previous = None
                    totals["invalid"] += 1
                    continue
                req = row.get("request") or {}
                resp = row.get("response") or {}
                usage = resp.get("usage") or {}
                prompt = usage.get("prompt_tokens") or 0
                duration = row.get("duration_ms") or 0
                messages = req.get("messages")
                if not (prompt > 0 and duration > 0 and messages and row.get("model")
                        and row["model"] != "fallback-model"):
                    previous = None
                    continue
                output = usage.get("completion_tokens") or 0
                cached = (usage.get("prompt_tokens_details") or {}).get(
                    "cached_tokens", usage.get("prompt_cache_hit_tokens"))
                counts = Counter(n=1, prompt=prompt, output=output)
                if isinstance(cached, int) and 0 <= cached <= prompt:
                    counts.update(covered=1, covered_input=prompt, hits=int(cached > 0), cached=cached)
                timing = resp.get("timings") or {}
                if timing.get("prompt_ms") is not None and timing.get("prompt_n") is not None:
                    counts.update(timed=1, prefill_ms=timing["prompt_ms"], prefill_n=timing["prompt_n"])
                totals.update(counts)
                for key, value in (('model', row['model']), ('kind', row['agent_kind'])):
                    mapping = labels[key]
                    index = mapping.setdefault(value, len(mapping) + 1)
                    groups[f"{key} {index}"].update(counts)
                samples["duration_ms"].append(duration)
                samples["prompt"].append(prompt)
                tools = json.dumps(req.get("tools") or [])
                if req.get("tools"):
                    sizes["schemas"] += tokens(tools)
                for msg in messages:
                    content = msg.get("content")
                    if isinstance(content, str):
                        role = report_role(msg)
                        sizes[role] += tokens(content)
                        if role == "tool":
                            new = replay(content)
                            sizes["tool_replay"] += tokens(new)
                            if new != content:
                                totals["changed_occurrences"] += 1
                    if msg.get("tool_calls"):
                        sizes["calls"] += tokens(json.dumps(msg["tool_calls"]))
                    if msg.get("reasoning_content"):
                        sizes["reasoning_history"] += tokens(msg["reasoning_content"])
                turn = (row["agent_id"], row["session_id"], row["turn_index"])
                if not previous or previous[0] != turn:
                    if previous and previous[0][:2] == turn[:2] and previous[4] == row["model"]:
                        old = previous[3][0]
                        first = messages[0]
                        if tools != previous[2]:
                            transitions["across_tools"] += 1
                        elif old == first:
                            transitions["across_same_first"] += 1
                        else:
                            transitions["across_changed_first"] += 1
                            a, b = old.get("content"), first.get("content")
                            if isinstance(a, str) and isinstance(b, str):
                                pattern = r"\n\nCurrent date/time: [^\n]+?\(WIB/UTC\+7\)"
                                if a != b and re.sub(pattern, "", a) == re.sub(pattern, "", b):
                                    transitions["across_clock_only"] += 1
                                    groups["clock_only"].update(counts)
                                    # Approximate the pre-P0 base cutoff using the
                                    # first state heading. Post-merge history lacks
                                    # block metadata, so restrict to unambiguous pairs.
                                    left, right = clock_layouts(a, pattern), clock_layouts(b, pattern)
                                    if left and right:
                                        for name, x, y in zip(("before", "after"), left, right):
                                            prefix = os.path.commonprefix([
                                                encoding.encode_ordinary(x), encoding.encode_ordinary(y)])
                                            samples["clock_prefix_" + name].append(len(prefix))
                                        totals["clock_prefix_pairs"] += 1
                    seen.clear()
                    totals["segments"] += 1
                    samples["first"].append(prompt)
                    initial = prompt
                    groups["first"].update(counts)
                else:
                    _, last, old_tools, old_messages, model = previous
                    samples["delta"].append(prompt - last)
                    samples["later"].append(prompt)
                    samples["growth_from_first"].append(prompt - initial)
                    if model != row["model"]:
                        reason = "model"
                    elif tools != old_tools:
                        reason = "tools"
                    elif messages[:len(old_messages)] == old_messages:
                        reason = "append"
                    else:
                        reason = "shorter"
                        for a, b in zip(old_messages, messages):
                            if a != b:
                                reason = report_role(a)
                                if reason == "system":
                                    content = str(a.get("content"))
                                    for marker in ("## Agent State", "## Skill Context:", "Current date/time:"):
                                        if marker in content:
                                            reason = marker
                                            break
                                break
                    transitions[reason] += 1
                    groups["transition " + reason].update(counts)
                    if reason == "append" and cached == 0:
                        groups["append_zero"].update(counts)

                for choice in resp.get("choices") or []:
                    for call in choice.get("message", {}).get("tool_calls") or []:
                        key = json.dumps(call.get("function"), sort_keys=True)
                        totals["calls"] += 1
                        totals["repeated_calls"] += int(key in seen)
                        seen.add(key)
                previous = turn, prompt, tools, messages, row["model"]
        tokens.cache_clear()
        replay.cache_clear()
    for counts in [totals, *groups.values()]:
        if counts["covered"]:
            counts["uncached"] = counts["covered_input"] - counts["cached"]
            counts["request_hit_rate"] = counts["hits"] / counts["covered"]
            counts["token_hit_rate"] = counts["cached"] / counts["covered_input"]
    sizes["tool_savings"] = sizes["tool"] - sizes["tool_replay"]
    summary = {k: [statistics.median(v), sorted(v)[int(.95 * (len(v)-1))]] for k, v in samples.items()}
    return dict(totals=totals, groups=groups, cl100k=sizes, transitions=transitions, median_p95=summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / "agents")
    parser.add_argument("--baseline", action="store_true", help="Count original payloads only")
    args = parser.parse_args()
    if args.baseline:
        transform = str
    else:
        from backend.tool_payload import compact_tool_json as transform
    print(json.dumps(audit(args.root, transform), indent=2, sort_keys=True))
