import copy

from backend.agent_runtime.active_context import validate_tool_pairs
from backend.agent_runtime.request_budget import _RESULT_STUB, plan_request


def _call(call_id, name="read_file"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _messages():
    return [
        {"role": "system", "content": "safety policy must remain"},
        {"role": "user", "content": "old request " * 300},
        {"role": "assistant", "content": "", "tool_calls": [_call("a"), _call("b")]},
        {"role": "tool", "tool_call_id": "a", "content": "x" * 1000},
        {"role": "tool", "tool_call_id": "b", "content": "x" * 1000},
        {"role": "user", "content": "latest intent must remain"},
    ]


def test_tool_followup_is_budgeted_after_the_batch_and_dropped_before_real_context():
    history = _messages()[:-1]
    original = copy.deepcopy(history)
    params = dict(context_window=64000, max_tokens=512, calibration=1.2)
    baseline = plan_request(history, [], **params)
    checked = plan_request(history, [], tool_followup="Verify requested fields.", **params)
    assert checked.tool_followup_added
    assert checked.messages[:-1] == history
    assert checked.messages[-1] == {"role": "user", "content": "Verify requested fields."}
    assert checked.estimated_tokens > baseline.estimated_tokens
    validate_tool_pairs(checked.messages)
    params["context_window"] -= baseline.input_budget - baseline.estimated_tokens
    tight = plan_request(history, [], tool_followup="Verify requested fields.", **params)
    assert tight == plan_request(history, [], **params)
    assert not tight.tool_followup_added and tight.messages == history == original


def test_tool_followup_skips_new_instructions_and_incomplete_batches():
    for history in (_messages(), _messages()[:-2]):
        assert plan_request(history, [], tool_followup="Verify.") == plan_request(history, [])


def test_budget_reduces_completed_groups_without_mutating_or_orphaning():
    messages = _messages()
    original = copy.deepcopy(messages)
    plan = plan_request(messages, [], context_window=1000, max_tokens=200, safety_margin=100)
    assert plan.fit
    assert plan.estimated_tokens <= plan.input_budget
    assert plan.stage in {"completed_tool_groups", "historical_messages"}
    assert messages == original
    validate_tool_pairs(plan.messages)
    assert any(m.get("content") == "latest intent must remain" for m in plan.messages)
    assert any(m.get("role") == "system" for m in plan.messages)


def test_budget_accounts_for_tool_schema_and_can_disable_tools():
    tools = [{"type": "function", "function": {"name": "huge", "description": "z" * 6000,
             "parameters": {"type": "object", "description": "q" * 6000}}}]
    plan = plan_request([{"role": "system", "content": "safe"}, {"role": "user", "content": "latest"}],
                        tools, context_window=1000, max_tokens=100, safety_margin=100)
    assert plan.fit
    assert plan.stage in {"compact_tool_schemas", "disable_optional_tools"}
    assert plan.estimated_tokens <= plan.input_budget


def test_irreducible_system_payload_returns_diagnostic():
    plan = plan_request([{"role": "system", "content": "x" * 10000}], [],
                        context_window=1000, max_tokens=100, safety_margin=100)
    assert not plan.fit
    assert plan.diagnostic == "irreducible_payload"
    assert plan.fingerprint


def test_fingerprint_is_deterministic_and_capacity_specific():
    messages = [{"role": "system", "content": "safe"}, {"role": "user", "content": "hello 世界 ```json {\"a\": 1}```"}]
    first = plan_request(messages, [], context_window=3000, max_tokens=100)
    second = plan_request(messages, [], context_window=3000, max_tokens=100)
    smaller = plan_request(messages, [], context_window=1000, max_tokens=100)
    assert first.fingerprint == second.fingerprint
    assert first.fingerprint != smaller.fingerprint


# ---------------------------------------------------------------------------
# Output reserve clamping (Kanban #929)
#
# A model row with ``max_tokens >= context_window`` used to collapse
# ``input_budget`` to 0 and reject every request before any provider call while
# the diagnostic claimed ``irreducible_payload``.  The payload was not the
# problem -- the reserve was.
# ---------------------------------------------------------------------------


def test_capacity_equal_to_max_tokens_still_fits_with_room_for_input():
    messages = [{"role": "system", "content": "safe"}, {"role": "user", "content": "latest intent"}]
    plan = plan_request(messages, [], context_window=64000, max_tokens=64000)
    assert plan.fit
    assert plan.input_budget > 0
    assert plan.output_reserve < plan.capacity
    assert plan.output_reserve_clamped
    assert plan.output_reserve_requested == 64000
    assert plan.estimated_tokens <= plan.input_budget


def test_output_reserve_is_clamped_when_it_alone_exceeds_capacity():
    messages = [{"role": "system", "content": "safe"}, {"role": "user", "content": "latest"}]
    plan = plan_request(messages, [], context_window=2000, max_tokens=1800, safety_margin=512)
    # 1800 + 64 + 512 > 2000, so the requested reserve alone makes the request
    # impossible. The plan must keep a positive input budget regardless.
    assert plan.input_budget > 0
    assert plan.output_reserve < 1800
    assert plan.output_reserve_clamped
    assert plan.fit


def test_normal_case_budget_is_unchanged():
    messages = [{"role": "system", "content": "safe"}, {"role": "user", "content": "hi"}]
    plan = plan_request(messages, [], context_window=128000, max_tokens=4096, safety_margin=512)
    # capacity - output - protocol - safety, exactly as before the clamp existed.
    assert plan.input_budget == 128000 - 4096 - 64 - 512
    assert plan.output_reserve == 4096
    assert not plan.output_reserve_clamped


def test_output_reserve_defect_gets_its_own_diagnostic():
    # Payload (about 50k tokens) fits next to a minimal answer reserve in a 64k
    # window: the blocker is the 64000-token output reserve, not the payload.
    plan = plan_request([{"role": "system", "content": "x" * 400000}], [],
                        context_window=64000, max_tokens=64000)
    assert not plan.fit
    assert plan.diagnostic == "output_reserve_exceeds_capacity"
    assert plan.input_budget > 0
    assert plan.output_reserve_clamped


def test_genuinely_huge_payload_keeps_irreducible_diagnostic():
    # Well beyond the whole window even with a minimal answer reserve.
    plan = plan_request([{"role": "system", "content": "x" * 600000}], [],
                        context_window=64000, max_tokens=64000)
    assert not plan.fit
    assert plan.diagnostic == "irreducible_payload"


def test_metrics_stay_json_serializable_and_backward_compatible():
    import json

    plan = plan_request([{"role": "system", "content": "x" * 400000}], [],
                        context_window=64000, max_tokens=64000)
    metrics = plan.metrics()
    # Pre-existing keys must survive (dashboards/events depend on them).
    for key in ("capacity", "input_budget", "estimated_tokens", "output_reserve",
                "thinking_reserve", "protocol_reserve", "multimodal_reserve",
                "safety_margin", "stage", "fit", "diagnostic", "fingerprint",
                "message_count", "tool_count"):
        assert key in metrics
    assert metrics["output_reserve_requested"] == 64000
    assert metrics["output_reserve_clamped"] is True
    assert json.loads(json.dumps(metrics))["diagnostic"] == "output_reserve_exceeds_capacity"


def test_clamped_plan_is_deterministic():
    messages = [{"role": "system", "content": "safe"}, {"role": "user", "content": "hi"}]
    first = plan_request(messages, [], context_window=64000, max_tokens=64000)
    second = plan_request(messages, [], context_window=64000, max_tokens=64000)
    assert first.fingerprint == second.fingerprint
    assert first.metrics() == second.metrics()


def _bash_history(groups, name="bash"):
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "explore"}]
    for i in range(groups):
        messages.append({"role": "assistant", "content": "", "tool_calls": [_call(f"g{i}", name)]})
        messages.append({"role": "tool", "tool_call_id": f"g{i}", "content": f"output {i} " * 400})
    return messages


def _stubbed(plan):
    return [m["tool_call_id"] for m in plan.messages if m.get("content") == _RESULT_STUB]


def test_old_results_of_any_tool_are_stubbed_before_anything_is_removed():
    messages = _bash_history(8)
    original = copy.deepcopy(messages)
    plan = plan_request(messages, [], context_window=8000, max_tokens=500, safety_margin=100)
    assert plan.fit and plan.stage == "tool_results"
    assert plan.estimated_tokens <= plan.input_budget
    assert messages == original
    validate_tool_pairs(plan.messages)
    # every call survives, the newest two groups keep their output
    assert len(plan.messages) == len(messages)
    stubbed = _stubbed(plan)
    assert stubbed and stubbed == [f"g{i}" for i in range(len(stubbed))]
    assert plan.stub_through == stubbed[-1]
    assert plan.messages[-1] == messages[-1] and plan.messages[-3] == messages[-3]


def test_skill_results_are_never_stubbed():
    plan = plan_request(_bash_history(8, "use_skill"), [], context_window=8000, max_tokens=500,
                        safety_margin=100)
    assert not _stubbed(plan)


def test_provider_calibration_reduces_a_payload_the_local_estimate_accepts():
    messages = _bash_history(8)
    kwargs = dict(context_window=12000, max_tokens=500, safety_margin=100)
    local = plan_request(messages, [], **kwargs)
    assert local.stage == "initial" and local.estimated_tokens == local.local_tokens
    plan = plan_request(messages, [], calibration=1.5, **kwargs)
    assert plan.fit and plan.stage == "tool_results"
    assert plan.local_tokens < local.local_tokens
    assert plan.local_tokens * 1.5 <= plan.input_budget
    # a ratio below 1 (cached tokens left out of the usage block) never loosens the budget
    assert plan_request(messages, [], calibration=0.2, **kwargs).estimated_tokens == local.local_tokens


def test_stub_cut_is_repeated_so_the_prefix_stays_cacheable():
    kwargs = dict(context_window=8000, max_tokens=500, safety_margin=100)
    first = plan_request(_bash_history(8), [], **kwargs)
    # the next tool iteration appends one more group
    second = plan_request(_bash_history(9), [], stub_through=first.stub_through, **kwargs)
    assert second.fit and second.stub_through == first.stub_through
    assert _stubbed(second) == _stubbed(first)
    # only the group that left the verbatim tail changed, everything before the cut is identical
    cut = 2 + 2 * len(_stubbed(first))
    assert second.messages[:cut] == first.messages[:cut]
