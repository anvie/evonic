"""Request-payload options and reachability markers for LLMClient.

Covers the opt-in ``chat_template_kwargs`` escape hatch (used by the model ping
to ask self-hosted thinking models to skip chain-of-thought), the opt-in
``reasoning_effort`` passthrough for OpenAI-compatible providers, and the
``answered`` marker set when a reasoning block consumed the whole budget.
"""

from unittest.mock import patch

from backend.llm_client import LLMClient


def _client(**overrides):
    client = LLMClient.__new__(LLMClient)
    client.api_format = "openai"
    client.base_url = "http://llm.example/v1"
    client.model = "groot"
    client.provider = "llama.cpp"
    client._cached_model_name = "groot"
    client.max_tokens = 32
    client.temperature = None
    client.thinking = False
    client.thinking_budget = 0
    client.reasoning_effort = None
    client.timeout = 30
    setattr(client, "api_key", "")
    client.max_retries = 0
    client._allow_fallback = False
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def _response(body):
    return type("Response", (), {
        "status_code": 200,
        "text": "",
        "headers": {"Content-Type": "application/json"},
        "json": lambda self: body,
    })()


def _openai_body(content="pong", finish_reason="stop", reasoning=""):
    message = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-test",
        "model": "groot",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }


def test_chat_template_kwargs_are_merged_into_openai_payload():
    client = _client(chat_template_kwargs={"enable_thinking": False})
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is True, result
    assert post.call_args.kwargs["json"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_chat_template_kwargs_are_absent_unless_opted_in():
    client = _client()
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert "chat_template_kwargs" not in post.call_args.kwargs["json"]


def test_call_time_thinking_off_reaches_the_llama_cpp_payload():
    # No static model_config entry: the call-time enable_thinking=False must
    # still reach the wire, otherwise "thinking off" is a lie (Kanban #928).
    client = _client()
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is True, result
    assert post.call_args.kwargs["json"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_thinking_off_preserves_static_chat_template_keys():
    client = _client(chat_template_kwargs={"custom_flag": True, "enable_thinking": True})
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is True, result
    assert post.call_args.kwargs["json"]["chat_template_kwargs"] == {
        "custom_flag": True, "enable_thinking": False}


def test_thinking_on_keeps_omitting_chat_template_kwargs():
    client = _client()
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=True)

    assert result["success"] is True, result
    assert "chat_template_kwargs" not in post.call_args.kwargs["json"]


def test_thinking_off_never_reaches_the_anthropic_protocol():
    client = _client(api_format="anthropic",
                     base_url="http://anthropic.example/v1",
                     _model_api_key_override=True)
    body = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "pong"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    with patch("backend.llm_client.requests.post", return_value=_response(body)) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is True, result
    assert post.call_args.args[0].endswith("/v1/messages")
    assert "chat_template_kwargs" not in post.call_args.kwargs["json"]


def test_thinking_off_never_reaches_the_ollama_protocol():
    client = _client(api_format="ollama", adapter_key="ollama.chat.v1",
                     base_url="http://ollama.example:11434/api")
    body = {"message": {"role": "assistant", "content": "pong"},
            "done": True, "prompt_eval_count": 3, "eval_count": 1}
    with patch("backend.llm_client.requests.post", return_value=_response(body)) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is True, result
    assert post.call_args.args[0].endswith("/api/chat")
    assert "chat_template_kwargs" not in post.call_args.kwargs["json"]


def test_supports_thinking_toggle_is_only_true_for_self_hosted_openai_servers():
    assert _client().supports_thinking_toggle() is True   # llama.cpp
    assert _client(provider="llamacpp").supports_thinking_toggle() is True
    assert _client(provider="vllm").supports_thinking_toggle() is True
    assert _client(provider="openai", provider_type="remote",
                   base_url="https://api.openai.com/v1").supports_thinking_toggle() is False
    assert _client(api_format="anthropic",
                   base_url="http://anthropic.example/v1").supports_thinking_toggle() is False
    assert _client(api_format="ollama", adapter_key="ollama.chat.v1",
                   base_url="http://ollama.example:11434/api").supports_thinking_toggle() is False


def test_chat_template_kwargs_never_reach_the_ollama_protocol():
    client = _client(api_format="ollama", adapter_key="ollama.chat.v1",
                     base_url="http://ollama.example:11434/v1",
                     chat_template_kwargs={"enable_thinking": False})
    body = {"message": {"role": "assistant", "content": "pong"},
            "done": True, "prompt_eval_count": 3, "eval_count": 1}
    with patch("backend.llm_client.requests.post", return_value=_response(body)) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert "chat_template_kwargs" not in post.call_args.kwargs["json"]


def test_reasoning_only_completion_is_marked_answered_but_not_successful():
    client = _client()
    body = _openai_body(content="", finish_reason="length",
                        reasoning="Thinking Process: the user asked for pong")
    with patch("backend.llm_client.requests.post", return_value=_response(body)), \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], max_tokens=32, enable_thinking=False)

    assert result["success"] is False
    assert result["error_type"] == "generation_timeout"
    assert result["answered"] is True


def test_reasoning_effort_is_forwarded_to_openai_payload():
    client = _client(reasoning_effort="max")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert post.call_args.kwargs["json"]["reasoning_effort"] == "max"


def test_reasoning_effort_is_absent_when_unset():
    client = _client()
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert "reasoning_effort" not in post.call_args.kwargs["json"]


def test_blank_reasoning_effort_is_treated_as_unset():
    # Settings > Models sends "" for "Provider default"; it must not reach the
    # provider as an empty string.
    client = _client(reasoning_effort="")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert "reasoning_effort" not in post.call_args.kwargs["json"]


def test_reasoning_effort_never_reaches_the_anthropic_protocol():
    client = _client(api_format="anthropic",
                     base_url="http://anthropic.example/v1",
                     reasoning_effort="max",
                     _model_api_key_override=True)
    body = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "pong"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    with patch("backend.llm_client.requests.post", return_value=_response(body)) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert post.call_args.args[0].endswith("/v1/messages")
    assert "reasoning_effort" not in post.call_args.kwargs["json"]


def test_reasoning_effort_never_reaches_the_ollama_protocol():
    client = _client(api_format="ollama",
                     adapter_key="ollama.chat.v1",
                     base_url="http://ollama.example:11434/api",
                     reasoning_effort="max")
    body = {"message": {"role": "assistant", "content": "pong"},
            "done": True, "prompt_eval_count": 3, "eval_count": 1}
    with patch("backend.llm_client.requests.post", return_value=_response(body)) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}], max_tokens=32)

    assert result["success"] is True, result
    assert post.call_args.args[0].endswith("/api/chat")
    assert "reasoning_effort" not in post.call_args.kwargs["json"]


def _read_timeout_used(**overrides):
    client = _client(**overrides)
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        client.chat_completion([{"role": "user", "content": "ping"}])
    return post.call_args.kwargs["timeout"]


def test_read_timeout_defaults_when_model_has_none():
    assert _read_timeout_used(timeout=None) == (10, 900)


def test_explicit_model_timeout_wins():
    assert _read_timeout_used(timeout=30) == (10, 30)


def test_anthropic_usage_includes_reads_and_writes_once():
    body = {"type": "message", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 20, "cache_read_input_tokens": 1200,
                      "cache_creation_input_tokens": 200, "output_tokens": 8}}
    client = _client(api_format="anthropic", _model_api_key_override=True)
    with patch("backend.llm_client.requests.post", return_value=_response(body)), \
         patch("backend.llm_client.log_api_call"), \
         patch("backend.llm_usage_events.record_llm_usage") as record:
        result = client.chat_completion([{"role": "user", "content": "ping"}])
    assert result["prompt_tokens"] == 1420
    assert result["total_tokens"] == 1428
    assert record.call_args.kwargs["cached_tokens"] == 1200
    assert record.call_args.kwargs["cache_creation_tokens"] == 200


def test_cache_read_zero_missing_and_deepseek_fallback():
    for usage, expected in [({}, None), ({"prompt_cache_hit_tokens": 3}, 3),
                            ({"prompt_cache_hit_tokens": 3,
                              "prompt_tokens_details": {"cached_tokens": 0}}, 0)]:
        body = _openai_body()
        body["usage"].update(usage)
        with patch("backend.llm_client.requests.post", return_value=_response(body)), \
             patch("backend.llm_client.log_api_call"), \
             patch("backend.llm_usage_events.record_llm_usage") as record:
            _client().chat_completion([{"role": "user", "content": "ping"}])
        assert record.call_args.kwargs["cached_tokens"] == (expected or 0)
        assert record.call_args.kwargs["cache_read_available"] == (expected is not None)


def test_reasoning_effort_is_dropped_when_the_call_turns_thinking_off():
    # The describe_image shape: a vLLM-served Qwen model whose row carries a
    # reasoning_effort, called with enable_thinking=False. Sending both options
    # is rejected with HTTP 400 conflicting_template_option ("reasoning effort
    # conflicts with enable_thinking"), so the effort hint is dropped and the
    # explicit "thinking off" switch is what reaches the provider.
    client = _client(provider="vllm", reasoning_effort="high")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], enable_thinking=False)

    assert result["success"] is True, result
    sent = post.call_args.kwargs["json"]
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in sent


def test_reasoning_effort_is_dropped_when_static_template_turns_thinking_off():
    # Same conflict with no call-time flag: the model's static
    # chat_template_kwargs already say enable_thinking=false.
    client = _client(provider="vllm",
                     chat_template_kwargs={"enable_thinking": False},
                     reasoning_effort="max")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}])

    assert result["success"] is True, result
    sent = post.call_args.kwargs["json"]
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in sent


def test_thinking_off_drop_keeps_other_static_template_keys():
    # The effort hint is dropped, nothing else about the payload changes.
    client = _client(provider="llama.cpp",
                     chat_template_kwargs={"custom_flag": True, "enable_thinking": True},
                     reasoning_effort="low")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], enable_thinking=False)

    assert result["success"] is True, result
    sent = post.call_args.kwargs["json"]
    assert sent["chat_template_kwargs"] == {
        "custom_flag": True, "enable_thinking": False}
    assert "reasoning_effort" not in sent


def test_reasoning_effort_is_still_forwarded_when_thinking_stays_on():
    client = _client(provider="vllm", reasoning_effort="high")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion(
            [{"role": "user", "content": "ping"}], enable_thinking=True)

    assert result["success"] is True, result
    sent = post.call_args.kwargs["json"]
    assert sent["reasoning_effort"] == "high"
    assert "chat_template_kwargs" not in sent


def test_static_enable_thinking_true_keeps_both_options():
    # No false positive: thinking stays on, so the provider receives both the
    # template switch and the effort hint.
    client = _client(provider="vllm",
                     chat_template_kwargs={"enable_thinking": True},
                     reasoning_effort="high")
    with patch("backend.llm_client.requests.post", return_value=_response(_openai_body())) as post, \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}])

    assert result["success"] is True, result
    sent = post.call_args.kwargs["json"]
    assert sent["chat_template_kwargs"] == {"enable_thinking": True}
    assert sent["reasoning_effort"] == "high"
