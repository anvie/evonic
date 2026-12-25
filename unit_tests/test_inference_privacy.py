import json
from unittest.mock import Mock

import requests

from scripts import audit_inference, benchmark_result_pages


def test_audit_groups_aliases_without_exporting_trace_labels(tmp_path, monkeypatch):
    # Keep this fixture independent of the tokenizer download and cache.
    monkeypatch.setattr(audit_inference.tiktoken, "get_encoding", lambda _: Mock(encode_ordinary=list))
    directory = tmp_path / "private-directory" / "llm_traces"
    directory.mkdir(parents=True)
    rows = []
    for i, model in enumerate(("private-a", "private-a", "private-b")):
        rows.append({
            "agent_id": "private-agent", "agent_kind": "private-kind",
            "session_id": "private-session", "turn_index": 1,
            "duration_ms": 100, "model": model,
            "request": {"messages": [{"role": "private-role", "content": f"private-{i}"}]},
            "response": {"usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        })
    (directory / "sample.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf8")

    report = audit_inference.audit(tmp_path, str)
    assert "private-" not in json.dumps(report)
    assert report["groups"]["model 1"]["prompt"] == 20
    assert report["groups"]["model 2"]["prompt"] == 10
    assert report["groups"]["kind 1"]["n"] == 3
    assert report["transitions"]["other"] == 1


def test_synthetic_report_keeps_elapsed_time_without_timestamp_or_raw_reply(monkeypatch, capsys):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private-key")
    response = Mock()
    response.json.return_value = {
        "model": benchmark_result_pages.MODEL,
        "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                  "prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4},
        "choices": [{"finish_reason": "stop", "message": {"content": "private-reply"}}],
    }
    monkeypatch.setattr(requests, "post", Mock(return_value=response))
    benchmark_result_pages.live(False, [0])
    output = capsys.readouterr().out
    assert "private-" not in output
    row = json.loads(output)
    assert row["duration"] >= 0
    request, = row["requests"]
    assert set(request) == {"seconds", "model", "input", "hit", "miss", "output", "finish"}
    assert request["seconds"] >= 0
    assert request["input"] == request["hit"] + request["miss"] == 10
