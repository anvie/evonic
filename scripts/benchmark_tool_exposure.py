"""Benchmark schema selection. Offline only. No tool execution or trace upload."""
import argparse
import json
import sys
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import tiktoken

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def fixture():
    names = ("read_file", "write_file", "patch", "str_replace", "bash", "runpy",
             "calculator", "get_current_date", "get_weather", "web_fetch", "send_file",
             "describe_image", "transcribe_audio", "list_artifacts", "save_artifact",
             "read_attachment", "cleanup_attachments", "portal_copy", "copy_status")
    return [{"type": "function", "function": json.loads(
        (ROOT / "tools" / f"{name}.json").read_text())["function"]} for name in names]


def synthetic(candidate):
    """Fixed trajectories, including the cost of an extra discovery round."""
    from backend.tool_exposure import ToolExposure
    enc = tiktoken.get_encoding("cl100k_base")
    tools = fixture()
    result = {}
    for scenario, question, target in (
        ("common", "Read notes.txt", "read_file"),
        ("attachment", "[Attached: id=42 notes.pdf]", "read_attachment"),
        ("portal", "Copy /_portal/demo/file", "portal_copy"),
        ("discovery", "Check background job demo-73", "copy_status"),
    ):
        policy = ToolExposure.create(tools, [{"role": "user", "content": question}]) if candidate else None
        sizes = []
        # Three ordinary calls, then target call, then final answer.
        for name in ("read_file", "calculator", "list_artifacts", target, None):
            offered = policy.view(tools) if policy else tools
            sizes.append(len(enc.encode_ordinary(json.dumps(offered))))
            if name and name not in {t["function"]["name"] for t in offered}:
                assert policy and name in policy.pending and policy.loader in offered
                policy.load()
                expanded = policy.view(tools)
                assert expanded[:len(offered)] == offered
                assert any(t["function"]["name"] == name for t in expanded)
                sizes.append(len(enc.encode_ordinary(json.dumps(expanded))))
        result[scenario] = dict(requests=len(sizes), schema_tokens=sum(sizes))
    return result


def replay(root, candidate):
    enc = tiktoken.get_encoding("cl100k_base")

    @lru_cache(maxsize=128)
    def tokens(text):
        return len(enc.encode_ordinary(text))

    stats = Counter(lost_direct=0, recovery_errors=0, non_append_changes=0,
                    cross_turn_changes=0, cross_turn_transitions=0)
    def key(tool):
        return tool["function"]["name"]

    for path in sorted(root.glob("*/llm_traces/*.jsonl")):
        previous = None
        restored = []
        for line in path.open(encoding="utf8"):
            try:
                row = json.loads(line)
            except ValueError:
                previous = None
                continue
            req = row.get("request") or {}
            response = row.get("response") or {}
            usage = response.get("usage") or {}
            if not ((usage.get("prompt_tokens") or 0) > 0 and (row.get("duration_ms") or 0) > 0
                    and req.get("messages") and row.get("model") not in (None, "", "fallback-model")):
                previous = None
                continue
            tools = req.get("tools") or []
            stats["requests"] += 1
            turn = (row["agent_id"], row["session_id"], row["turn_index"], row["model"])
            same_turn = previous and previous[0] == turn
            next_turn = (previous and previous[0][:2] == turn[:2] and previous[0][3] == turn[3]
                         and isinstance(previous[0][2], int) and turn[2] == previous[0][2] + 1)
            # The trace has no session_skill_tools. Track only names that
            # appeared after use_skill and still exist in this request.
            allowed = [key(t) for t in tools]
            if not (same_turn or next_turn):
                restored = []
            else:
                restored = [n for n in restored if n in allowed]
                if same_turn and previous[3]:
                    restored.extend(n for n in allowed if n not in previous[2])
            if not same_turn:
                policy = None
                if candidate and row.get("agent_kind") == "main":
                    from backend.tool_exposure import ToolExposure
                    policy = ToolExposure.create(tools, req["messages"], required=req.get("tool_choice"),
                                                 restored=restored)
            offered = policy.view(tools) if policy else tools
            if policy:
                # Load on a separate branch, never prime later requests in this replay.
                branch = deepcopy(policy)
                branch.load()
                recovered = [t for t in branch.view(tools) if t is not branch.loader]
                stats["recovery_checks"] += 1
                stats["recovery_errors"] += sorted(recovered, key=key) != sorted(tools, key=key)
            original = json.dumps(tools)
            sent = json.dumps(offered)
            if tools:
                stats["original_tokens"] += tokens(original)
                stats["sent_tokens"] += tokens(sent)
            stats["schemas"] += len(offered)
            stats["changed_requests"] += original != sent
            if same_turn:
                stats["transitions"] += 1
                stats["schema_changes"] += previous[1] != sent
                if previous[1] != "[]" and not sent.startswith(previous[1][:-1]):
                    stats["non_append_changes"] += 1
            elif next_turn:
                stats["cross_turn_transitions"] += 1
                stats["cross_turn_changes"] += previous[1] != sent
            loaded_skill = False
            names = {t["function"]["name"] for t in offered}
            for choice in response.get("choices") or []:
                for call in choice.get("message", {}).get("tool_calls") or []:
                    name = call["function"]["name"]
                    loaded_skill |= name == "use_skill"
                    stats["calls"] += 1
                    if name in names:
                        stats["direct"] += 1
                    elif any(t["function"]["name"] == name for t in tools):
                        stats["lost_direct"] += 1
                    else:
                        stats["absent_original"] += 1
                    if policy:
                        policy.observe(name)
            previous = turn, sent, allowed, loaded_skill
        tokens.cache_clear()
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT / "agents")
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    results = synthetic(args.candidate) if args.synthetic else replay(args.root, args.candidate)
    print(json.dumps(results, indent=2))
