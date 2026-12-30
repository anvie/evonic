"""Request-shape failures are not outages (Kanban #933).

A 400/422 whose body says the request itself is malformed — Google's
"Function call is missing a thought_signature in functionCall parts" is the
incident that started this — must be reported as ``request_shape_error``, not
as the retryable ``api_error``. Callers use that distinction to retry the
primary next turn instead of persisting a fallback that hides the defect.
"""

import json
from unittest.mock import patch

from backend.llm_client import LLMClient, is_request_shape_error


THOUGHT_SIGNATURE_BODY = json.dumps({
    "error": {
        "code": 400,
        "message": (
            "Function call is missing a thought_signature in functionCall parts. "
            "This is required for tools to work correctly, and missing "
            "thought_signature can cause certain function calls to fail."
        ),
        "status": "INVALID_ARGUMENT",
    }
})


def _client(**overrides):
    """Build a client without touching the DB or a provider."""
    client = LLMClient.__new__(LLMClient)
    client.api_format = "openai"
    client.adapter_key = None
    client.base_url = "http://llm.example/v1"
    client.model = "primary-model"
    client.provider = "test-provider"
    client._cached_model_name = "primary-model"
    client.max_tokens = 32
    client.temperature = None
    client.thinking = False
    client.thinking_budget = 0
    client.reasoning_effort = None
    client.chat_template_kwargs = None
    client.timeout = 5
    client.session_id = None
    setattr(client, "api_key", "")
    client.max_retries = 0
    client._allow_fallback = False
    client._settings_cache = {}
    client._settings_cache_time = 0
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def _response(status_code, body):
    return type("Response", (), {
        "status_code": status_code,
        "text": body,
        "headers": {"Content-Type": "application/json"},
        "json": lambda self: json.loads(body) if body else {},
        "close": lambda self: None,
    })()


def _call(client):
    with patch("backend.llm_client.requests.post",
               return_value=_response(400, THOUGHT_SIGNATURE_BODY)), \
         patch("backend.llm_client.log_api_call"):
        return client.chat_completion([{"role": "user", "content": "ping"}])


# ── is_request_shape_error ───────────────────────────────────────────────────

def test_thought_signature_400_is_a_request_shape_error():
    assert is_request_shape_error(400, THOUGHT_SIGNATURE_BODY) is True


def test_invalid_request_error_400_is_a_request_shape_error():
    assert is_request_shape_error(
        400, '{"error": {"type": "invalid_request_error", "message": "bad role"}}')


def test_422_schema_rejection_is_a_request_shape_error():
    assert is_request_shape_error(422, "schema validation failed: unknown field")


def test_transient_5xx_is_not_a_request_shape_error():
    assert is_request_shape_error(503, "server error") is False


def test_auth_400_is_not_a_request_shape_error():
    # Some gateways return 400 for bad credentials; that is not a shape problem.
    assert is_request_shape_error(400, "invalid api key provided") is False


def test_rate_limit_429_is_not_a_request_shape_error():
    assert is_request_shape_error(429, "thought_signature mentioned by a proxy") is False


# ── client classification ────────────────────────────────────────────────────

def test_client_reports_request_shape_error_for_missing_thought_signature():
    result = _call(_client())

    assert result["success"] is False
    assert result["error_type"] == "request_shape_error", result
    assert "thought_signature" in result["error_detail"]


def test_client_keeps_api_error_for_a_generic_400():
    client = _client()
    with patch("backend.llm_client.requests.post",
               return_value=_response(400, "upstream rejected the call")), \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}])

    assert result["error_type"] == "api_error", result


def test_client_keeps_api_error_for_a_5xx():
    client = _client()
    with patch("backend.llm_client.requests.post",
               return_value=_response(500, "internal error")), \
         patch("backend.llm_client.log_api_call"):
        result = client.chat_completion([{"role": "user", "content": "ping"}])

    assert result["error_type"] == "api_error", result


def test_client_returns_a_user_message_that_names_the_problem():
    result = _call(_client())

    assert "malformed" in result["response"]["error"].lower()


# ── User-facing text ────────────────────────────────────────────────────────

def test_structural_humanization_explains_the_shape_problem():
    from backend.agent_runtime.llm_response_parser import _humanize_llm_error

    message = _humanize_llm_error(
        "LLM API error: 400 - Function call is missing a thought_signature",
        error_type="request_shape_error")

    assert "malformed" in message.lower()
    assert "try again" not in message.lower()
    assert "temporary outage" in message.lower()


def test_context_overflow_avoids_transport_retries():
    for status, body in [
        (500, 'x' * 300 + ' exceed_context_size_error'),
        (200, json.dumps({'error': {'code': 500, 'message': 'context_length_exceeded'}})),
    ]:
        with patch("backend.llm_client.requests.post", return_value=_response(status, body)) as post, \
             patch("backend.llm_client.log_api_call"), patch("backend.llm_client.time.sleep") as sleep:
            result = _client(max_retries=2).chat_completion([{"role": "user", "content": "ping"}])
        post.assert_called_once()
        sleep.assert_not_called()
        assert not result["success"]
        if status == 500:
            assert result["error_type"] == "context_length_error"


def test_transient_error_mentioning_context_still_retries():
    with patch("backend.llm_client.requests.post", return_value=_response(
            503, "service unavailable while checking context length")) as post, \
         patch("backend.llm_client.log_api_call"), patch("backend.llm_client.time.sleep"):
        result = _client(max_retries=1).chat_completion([{"role": "user", "content": "ping"}])
    assert post.call_count == 2
    assert result["error_type"] == "api_error"


def test_overflow_after_truncated_detail_preserves_shape_policy():
    body = json.dumps({"error": {"type": "invalid_request_error", "message": "x" * 300,
                                 "code": "context_length_exceeded"}})
    with patch("backend.llm_client.requests.post", return_value=_response(400, body)), \
         patch("backend.llm_client.log_api_call"):
        result = _client().chat_completion([{"role": "user", "content": "ping"}])
    assert result["error_type"] == "request_shape_error"
    assert "context_length_exceeded" not in result["error_detail"]
    assert result["context_overflow"] is True
