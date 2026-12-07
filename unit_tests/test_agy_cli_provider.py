"""Google Antigravity access through the official `agy` CLI."""

import json
import os
import shlex
import subprocess
from unittest.mock import patch

from backend.provider import agy_cli

TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Weather",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]


def _stream(result, *steps):
    events = [{"event": "step_update", "step_update": s} for s in steps]
    events.append({"event": "result", "result": {"status": "SUCCESS", **result}})
    return "\n".join(json.dumps(e) for e in events)


def _run(stdout, model="gemini-4-hydrogen", returncode=0, **kwargs):
    seen = {}

    def fake_run(cmd, **run_kwargs):
        agent = cmd[cmd.index("--agent") + 1]
        path = os.path.join(run_kwargs["cwd"], ".agents", "agents", f"{agent}.md")
        with open(path, encoding="utf-8") as handle:
            seen.update(cmd=cmd, agent=handle.read(), input=run_kwargs["input"])
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    messages = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]
    with patch.object(agy_cli, "agy_binary", return_value="/usr/bin/agy"), \
         patch.object(agy_cli, "_forget_conversation"), \
         patch("backend.provider.agy_cli.subprocess.run", side_effect=fake_run):
        result = agy_cli.send_request(model, messages, **kwargs)
    return result, seen


def test_plain_completion_locks_down_native_tools_and_maps_usage():
    result, seen = _run(_stream({"response": "Hello!\n", "usage": {
        "input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 5}}))
    cmd = seen["cmd"]
    assert result["response"]["choices"][0]["message"]["content"] == "Hello!"
    assert result["response"]["usage"] == {
        "prompt_tokens": 140, "completion_tokens": 5, "total_tokens": 145,
        "prompt_tokens_details": {"cached_tokens": 40}}
    assert "--dangerously-skip-permissions" not in cmd
    deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
    assert {"command(*)", "write_file(*)"} <= set(deny)
    assert cmd[cmd.index("--agent") + 1].startswith("evonic-llm-")
    assert "tools: []\n" in seen["agent"] and "Be brief." in seen["agent"]
    assert "[user]\nhi" in json.loads(seen["input"])["message"]["content"]
    assert "--json-schema" not in cmd


def test_effort_follows_thinking_and_respects_suffixed_models():
    ok = _stream({"response": "ok"})
    _, seen = _run(ok, thinking=True, thinking_budget=10**6)
    assert seen["cmd"][seen["cmd"].index("--effort") + 1] == "xhigh"
    _, seen = _run(ok, model="gemini-4-hydrogen-low")
    assert "--effort" not in seen["cmd"]


def test_tool_calls_are_emulated_and_filtered_to_known_tools():
    result, seen = _run(_stream({"response": "", "structured_output": {
        "text": "Checking.", "tool_calls": [
            {"name": "get_weather", "arguments_json": "{\"city\": \"Tokyo\"}"},
            {"name": "get_weather", "arguments_json": "not json"},
            {"name": "rm_rf", "arguments_json": "{}"}]}}), tools=TOOLS)
    calls = result["response"]["choices"][0]["message"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["get_weather"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Tokyo"}
    assert "--json-schema" in seen["cmd"] and "tools: [finish]\n" in seen["agent"]


def test_failed_native_attempt_is_run_through_evonic():
    attempt = {"step_type": "tool", "state": "ERROR", "tool_info": {
        "name": "get_weather", "parameters": {"city": "Tokyo"},
        "error": {"message": "unknown tool: \"get_weather\""}}}
    result, _ = _run(_stream({"structured_output": {"text": "No such tool."}}, attempt),
                     tools=TOOLS)
    message = result["response"]["choices"][0]["message"]
    assert message["content"] == ""
    assert message["tool_calls"][0]["function"]["name"] == "get_weather"


def test_answer_written_before_the_forced_finish_is_kept():
    steps = [
        {"step_type": "user_input", "step_index": 0},
        {"step_type": "agent_response", "step_index": 1, "text_delta": "A photo of "},
        {"step_type": "agent_response", "step_index": 1, "text_delta": "a dinner.\n"},
        {"step_type": "user_input", "step_index": 2},
    ]
    result, _ = _run(_stream({"structured_output": {"text": "Understood."}}, *steps),
                     tools=TOOLS)
    assert result["response"]["choices"][0]["message"]["content"] == "A photo of a dinner."


PICTURE = [{"role": "user", "content": [
    {"type": "text", "text": "what is this?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}]}]


def _run_picture(*steps):
    seen = {}

    def fake_run(cmd, **run_kwargs):
        cwd = run_kwargs["cwd"]
        agent = cmd[cmd.index("--agent") + 1]
        with open(os.path.join(cwd, ".agents", "agents", f"{agent}.md")) as handle:
            seen["agent"] = handle.read()
        with open(os.path.join(cwd, ".agents", "hooks.json")) as handle:
            seen["hook"] = json.load(handle)["evonic-gate"]["PreToolUse"][0]["hooks"][0]["command"]
        folder = os.path.join(os.path.realpath(cwd), "images")
        picture = os.path.join(folder, "picture-1.png")
        with open(picture, "rb") as handle:
            seen["bytes"] = handle.read()
        gate = {}
        for name, path in (("read_file", picture), ("read_file", "/etc/hosts"),
                           ("read_file", folder + "/../gate.py"), ("manage_task", picture),
                           ("finish", "")):
            out = real_run(shlex.split(seen["hook"]), capture_output=True, text=True,
                           input=json.dumps({"toolCall": {"name": name, "args": {"Path": path}}}))
            gate[name, path.replace(folder, "")] = json.loads(out.stdout)["decision"]
        seen.update(cmd=cmd, gate=gate, input=run_kwargs["input"])
        events = [dict(s, state="DONE", tool_info={"name": "read_file", "parameters": {
            "Path": s["path"] or picture}}) for s in steps]
        return subprocess.CompletedProcess(
            cmd, 0, stdout=_stream({"response": "A dinner."}, *events), stderr="")

    real_run = subprocess.run
    with patch.object(agy_cli, "agy_binary", return_value="/usr/bin/agy"), \
         patch.object(agy_cli, "_forget_conversation"), \
         patch.object(agy_cli, "_protected_roots", return_value=["/etc"]), \
         patch("backend.provider.agy_cli.subprocess.run", side_effect=fake_run):
        return agy_cli.send_request("gemini-4-hydrogen", PICTURE), seen


def test_pictures_are_viewable_and_nothing_else_is():
    result, seen = _run_picture({"path": ""})
    assert result["success"] and seen["bytes"] == b"hello"
    assert "tools: [view_file]\n" in seen["agent"]
    assert "with read_file " in json.loads(seen["input"])["message"]["content"]
    deny = json.loads(seen["cmd"][seen["cmd"].index("--settings") + 1])["permissions"]["deny"]
    assert "read_file(/etc)" in deny and "read_file(*)" not in deny
    assert seen["gate"] == {
        ("read_file", "/picture-1.png"): "allow", ("read_file", "/etc/hosts"): "deny",
        ("read_file", "/../gate.py"): "deny", ("manage_task", "/picture-1.png"): "deny",
        ("finish", ""): "allow"}


def test_reply_is_discarded_when_a_read_escapes():
    result, _ = _run_picture({"path": "/etc/hosts"})
    assert not result["success"] and "discarded" in result["error"]


def test_errors_are_classified():
    for detail, expected in (("You are not logged in", "auth_error"),
                             ("Quota exceeded", "rate_limit_error")):
        result, _ = _run(_stream({"status": "ERROR", "error": detail}), returncode=1)
        assert not result["success"] and result["error_type"] == expected


def test_model_list_folds_effort_suffixes():
    listing = ("Fetching available models...\n"
               "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
               "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n")
    with patch.object(agy_cli, "agy_binary", return_value="/usr/bin/agy"), \
         patch.object(agy_cli, "_run_query",
                      return_value=subprocess.CompletedProcess([], 0, stdout=listing)):
        assert agy_cli.list_models() == [
            {"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"}]
