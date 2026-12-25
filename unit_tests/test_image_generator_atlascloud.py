"""Contract tests for the fixed-host Atlas Cloud image-generation adapter."""

from __future__ import annotations

import os
import sys

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(ROOT_DIR, "skills", "image-generator", "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from providers import ImageGenerationError, ImageGenerationRequest, SafeErrorCode, provider_registry
from providers import atlascloud
from providers.atlascloud import AtlasCloudProvider

_URL = "https://atlas-media.example.com/out/abc.png"


def _config(**overrides):
    config = {
        "atlascloud_api_key": "test-key",
        "atlascloud_model": "z-image/turbo",
        "atlascloud_allowed_models": "qwen/qwen-image-2.0/text-to-image",
        "atlascloud_timeout_seconds": 90,
    }
    config.update(overrides)
    return config


def _prediction(status="completed", outputs=(_URL,), prediction_id="pred123"):
    return {"code": 200, "data": {"id": prediction_id, "status": status, "outputs": list(outputs) if outputs else None}}


class _Client:
    """Returns the submit response first, then each queued poll response."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def json(self, method, path, payload=None, *, headers=None):
        self.calls.append(dict(method=method, path=path, payload=payload, headers=headers))
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(atlascloud.time, "sleep", lambda _seconds: None)


def test_atlascloud_provider_is_registered_as_a_cloud_provider():
    assert "atlascloud" in [provider.id for provider in provider_registry.list()]
    assert AtlasCloudProvider.is_local is False


def test_atlascloud_submits_then_polls_until_completed(monkeypatch):
    provider = AtlasCloudProvider()
    client = _Client([_prediction("processing", None), _prediction("processing", None), _prediction()])
    monkeypatch.setattr(provider, "_client", lambda _config: client)

    result = provider.generate(ImageGenerationRequest(prompt="A cake shop banner", size="1344x768"), _config())

    assert client.calls[0]["method"] == "POST"
    assert client.calls[0]["path"] == "/api/v1/model/generateImage"
    assert client.calls[0]["payload"] == {"model": "z-image/turbo", "prompt": "A cake shop banner", "size": "1344*768"}
    assert [call["path"] for call in client.calls[1:]] == ["/api/v1/model/prediction/pred123"] * 2
    assert all(call["headers"]["Authorization"] == "Bearer test-key" for call in client.calls)
    assert result.provider_id == "atlascloud"
    assert result.model == "z-image/turbo"
    assert result.artifacts[0].url == _URL
    assert result.artifacts[0].mime_type == "image/png"
    assert result.artifacts[0].filename == "atlascloud-1.png"
    result.validate()


def test_atlascloud_uses_an_allowlisted_model_and_rejects_others(monkeypatch):
    provider = AtlasCloudProvider()
    client = _Client([_prediction()])
    monkeypatch.setattr(provider, "_client", lambda _config: client)

    provider.generate(ImageGenerationRequest(prompt="x", model="qwen/qwen-image-2.0/text-to-image"), _config())
    assert client.calls[0]["payload"]["model"] == "qwen/qwen-image-2.0/text-to-image"

    with pytest.raises(ImageGenerationError) as exc:
        provider.generate(ImageGenerationRequest(prompt="x", model="other/model"), _config())
    assert exc.value.code is SafeErrorCode.INVALID_REQUEST


def test_atlascloud_requires_a_credential():
    with pytest.raises(ImageGenerationError) as exc:
        AtlasCloudProvider().generate(ImageGenerationRequest(prompt="x"), _config(atlascloud_api_key=""))
    assert exc.value.code is SafeErrorCode.PROVIDER_CONFIGURATION


def test_atlascloud_failed_prediction_is_a_safe_error(monkeypatch):
    provider = AtlasCloudProvider()
    monkeypatch.setattr(provider, "_client", lambda _config: _Client([_prediction("processing", None), _prediction("failed", None)]))
    with pytest.raises(ImageGenerationError) as exc:
        provider.generate(ImageGenerationRequest(prompt="x"), _config())
    assert exc.value.code is SafeErrorCode.GENERATION_FAILED


def test_atlascloud_poll_deadline(monkeypatch):
    provider = AtlasCloudProvider()
    monkeypatch.setattr(provider, "_client", lambda _config: _Client([_prediction("processing", None)] * 10))
    ticks = iter(range(0, 1000, 40))
    monkeypatch.setattr(atlascloud.time, "monotonic", lambda: next(ticks))
    with pytest.raises(ImageGenerationError) as exc:
        provider.generate(ImageGenerationRequest(prompt="x"), _config(atlascloud_timeout_seconds=60))
    assert exc.value.code is SafeErrorCode.PROVIDER_UNAVAILABLE


@pytest.mark.parametrize("outputs", [None, [], ["http://insecure.example.com/a.png"], [42]])
def test_atlascloud_rejects_missing_or_unsafe_outputs(monkeypatch, outputs):
    provider = AtlasCloudProvider()
    monkeypatch.setattr(provider, "_client", lambda _config: _Client([_prediction(outputs=outputs)]))
    with pytest.raises(ImageGenerationError) as exc:
        provider.generate(ImageGenerationRequest(prompt="x"), _config())
    assert exc.value.code is SafeErrorCode.ARTIFACT_INVALID


def test_atlascloud_rejects_unsafe_prediction_id(monkeypatch):
    provider = AtlasCloudProvider()
    monkeypatch.setattr(provider, "_client", lambda _config: _Client([_prediction("processing", None, prediction_id="../x")]))
    with pytest.raises(ImageGenerationError):
        provider.generate(ImageGenerationRequest(prompt="x"), _config())


def test_atlascloud_test_connection_uses_authenticated_model_list(monkeypatch):
    provider = AtlasCloudProvider()
    client = _Client([{"data": []}])
    monkeypatch.setattr(provider, "_client", lambda _config: client)
    provider.test_connection(_config())
    assert client.calls[0]["method"] == "GET"
    assert client.calls[0]["path"] == "/v1/models"
    assert client.calls[0]["headers"]["Authorization"] == "Bearer test-key"
