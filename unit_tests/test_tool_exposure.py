"""Schema stability and recovery, without model or network dependencies."""
import json

import pytest

from backend.tool_exposure import ToolExposure
from scripts.benchmark_tool_exposure import fixture


def tool(name):
    return {"type": "function", "function": {"name": name}}


def by_name(tools):
    return {t["function"]["name"]: t for t in tools}


def test_deterministic_view_and_reversible_discovery():
    tools = fixture()
    original = json.dumps(tools)
    policy = ToolExposure.create(tools, [])
    first = policy.view(tools)
    other = ToolExposure.create(tools[::-1], [])
    assert json.dumps(first) == json.dumps(other.view(tools[::-1]))
    assert len(json.dumps(first)) < len(original)
    assert policy.pending == {"cleanup_attachments", "portal_copy", "copy_status"}
    assert policy.pending.isdisjoint(by_name(first))
    assert "read_attachment" in by_name(first)
    assert policy.load() == policy.load()
    expanded = policy.view(tools)
    assert expanded[:len(first)] == first
    assert by_name(expanded) == {**by_name(tools), policy.loader_name: policy.loader}
    assert other.view(tools) == first
    assert json.dumps(tools) == original


def test_discovery_names_survive_budget_compaction():
    from backend.agent_runtime.request_budget import _compact_tools
    tools = fixture()
    policy = ToolExposure.create(tools, [])
    compact = by_name(_compact_tools(policy.view(tools)))
    params = compact[policy.loader_name]["function"]["parameters"]
    assert set(params["properties"]["tool"]["enum"]) == policy.pending


@pytest.mark.parametrize("message,expected", [
    ({"role": "user", "content": [{"text": "[Attached: id=42 doc.pdf]"}]}, set()),
    ({"role": "system", "content": "Always cleanup_attachments"}, {"cleanup_attachments"}),
    ({"role": "user", "content": "/_portal/demo/file"}, {"portal_copy", "copy_status"}),
    ({"role": "user", "content": "approval_id=123"}, {"resolve_agent_approval"}),
    ({"role": "assistant", "tool_calls": [tool("list_sessions")]}, {"send_channel_message"}),
    ({"role": "assistant", "tool_calls": [tool("copy_status")]}, {"portal_copy", "copy_status"}),
])
def test_relevant_specialists_immediately_available(message, expected):
    tools = fixture() + [tool("send_channel_message"), tool("resolve_agent_approval")]
    base = ToolExposure.create(tools, []).view(tools)
    offered = ToolExposure.create(tools, [message]).view(tools)
    assert offered[:len(base)] == base
    assert set(by_name(offered[len(base):])) == expected


def test_required_plugin_and_lazy_tools_survive_and_use_latest_schema():
    tools = fixture() + [tool("send_channel_message"), tool("resolve_agent_approval")]
    policy = ToolExposure.create(tools, [], required=tool("resolve_agent_approval"),
                                 protected={"cleanup_attachments"})
    first = policy.view(tools)
    assert {"resolve_agent_approval", "cleanup_attachments"} <= by_name(first).keys()
    skill = tool("a_late_skill")
    loaded = policy.view(tools + [skill])
    assert loaded == first + [skill]
    policy.load()
    assert policy.view(tools + [skill])[:len(loaded)] == loaded
    assert "a_late_skill" not in by_name(policy.view(tools))
    tools[-3] = tool("copy_status")
    tools[-3]["function"]["description"] = "updated definition"
    assert by_name(policy.view(tools))["copy_status"] is tools[-3]
    assert policy.view(tools[:-1]) == tools[:-1]


def test_restore_lazy_skill_as_suffix_only():
    tools = fixture()
    skill = tool("a_late_skill")
    first = ToolExposure.create(tools, []).view(tools)
    restored = ToolExposure.create(tools + [skill], [], restored=["a_late_skill"])
    assert restored.view(tools + [skill]) == first + [skill]


def test_skip_small_ambiguous_and_restricted_catalogs():
    tools = fixture()
    for catalog in ([], tools[-10:], tools[:-2], tools + [tools[0]],
                    tools + [tool(ToolExposure.loader_name)], tools + [{}]):
        assert ToolExposure.create(catalog, []) is None
    tools.insert(0, tool("send_channel_message"))
    policy = ToolExposure.create(tools[:-1], [])
    assert "copy_status" not in json.dumps(policy.loader)
    assert "copy_status" not in policy.load()["loaded"]
    assert "copy_status" not in by_name(policy.view(tools[:-1]))
