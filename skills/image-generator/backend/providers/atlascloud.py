"""Fixed-host Atlas Cloud image-generation provider.

Uses Atlas Cloud's asynchronous image API: ``POST /api/v1/model/generateImage``
returns a prediction id which is polled at ``GET /api/v1/model/prediction/{id}``
until it completes with ``data.outputs`` holding image URLs.  The API host,
paths and authentication header are adapter-controlled; agents may only pick a
model from the administrator's allowlist, and a WIDTHxHEIGHT size is sent as
``WIDTH*HEIGHT``.
"""
from __future__ import annotations

import re
import time
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlparse

from .base import (
    ImageArtifact,
    ImageGenerationError,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageProvider,
    ProviderCapabilities,
    ProviderConfigField,
    SafeErrorCode,
)
from .network import BoundedHttpClient, SafeEndpoint, bounded_timeout

_ATLASCLOUD_API_BASE_URL = "https://api.atlascloud.ai"
_DEFAULT_MODEL = "z-image/turbo"
_POLL_INTERVAL_SECONDS = 1.5
_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SIZES = (
    "512x512", "768x768", "1024x1024",
    "1024x576", "1344x768", "1920x1080",
    "576x1024", "768x1344", "1080x1920",
    "1024x768", "1152x864", "1248x832",
    "768x1024", "864x1152", "832x1248",
)
_MIME_BY_EXTENSION = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
_EXTENSION_BY_MIME = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def _model_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    return tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


class AtlasCloudProvider(ImageProvider):
    """Generate images through Atlas Cloud with an administrator-approved model."""

    id = "atlascloud"
    display_name = "Atlas Cloud image generation"
    capabilities = ProviderCapabilities(
        supported_sizes=_SIZES,
        max_images_per_request=1,
        supported_output_formats=("png",),
    )
    config_fields: Sequence[ProviderConfigField] = (
        ProviderConfigField(
            "atlascloud_api_key", "Atlas Cloud API Key", required=True, secret=True,
            description=(
                "Atlas Cloud API key. It is write-only and never returned to agents. "
                "Get one at https://console.atlascloud.ai/api-keys?utm_source=github&utm_medium=link&utm_campaign=evonic"
            ),
        ),
        ProviderConfigField(
            "atlascloud_model", "Atlas Cloud Model", default=_DEFAULT_MODEL,
            description="Image model used when the agent does not pick one, e.g. z-image/turbo.",
        ),
        ProviderConfigField(
            "atlascloud_allowed_models", "Other Allowed Atlas Cloud Models",
            description="Comma-separated model IDs an agent may request besides the default.",
        ),
        ProviderConfigField(
            "atlascloud_timeout_seconds", "Atlas Cloud Timeout (seconds)", type="number", default=90,
            description="Bounded request and generation-wait timeout from 1 through 120 seconds.",
        ),
    )

    @staticmethod
    def _credential(config: Mapping[str, Any]) -> str:
        value = config.get("atlascloud_api_key")
        if not isinstance(value, str) or not value.strip():
            raise ImageGenerationError(SafeErrorCode.PROVIDER_CONFIGURATION, "Atlas Cloud requires an administrator-configured credential.")
        return value.strip()

    @staticmethod
    def _model(request: ImageGenerationRequest, config: Mapping[str, Any]) -> str:
        default = config.get("atlascloud_model")
        default = default.strip() if isinstance(default, str) and default.strip() else _DEFAULT_MODEL
        if not request.model:
            return default
        if request.model == default or request.model in _model_list(config.get("atlascloud_allowed_models")):
            return request.model
        raise ImageGenerationError(SafeErrorCode.INVALID_REQUEST, "The selected Atlas Cloud model is not approved.")

    def _client(self, config: Mapping[str, Any]) -> BoundedHttpClient:
        return BoundedHttpClient(SafeEndpoint(
            base_url=_ATLASCLOUD_API_BASE_URL,
            timeout_seconds=bounded_timeout(config.get("atlascloud_timeout_seconds", 90)),
        ))

    @staticmethod
    def _headers(credential: str) -> Mapping[str, str]:
        # Atlas Cloud's gateway rejects the default urllib User-Agent.
        return {"Authorization": f"Bearer {credential}", "User-Agent": "evonic-image-generator"}

    def test_connection(self, config: Mapping[str, Any]) -> None:
        """Verify the key against the authenticated model list (no image is generated)."""
        self._client(config).json("GET", "/v1/models", headers=self._headers(self._credential(config)))

    @staticmethod
    def _prediction(response: Mapping[str, Any]) -> Mapping[str, Any]:
        data = response.get("data")
        if not isinstance(data, Mapping):
            raise ImageGenerationError(SafeErrorCode.GENERATION_FAILED, "The provider returned an invalid image response.")
        return data

    @staticmethod
    def _artifacts(prediction: Mapping[str, Any]) -> tuple[ImageArtifact, ...]:
        outputs = prediction.get("outputs")
        artifacts: list[ImageArtifact] = []
        for item in outputs if isinstance(outputs, list) else ():
            if not isinstance(item, str) or not item.startswith("https://"):
                continue
            extension = urlparse(item).path.rsplit(".", 1)[-1].lower()
            mime_type = _MIME_BY_EXTENSION.get(extension, "image/png")
            artifacts.append(ImageArtifact(
                mime_type=mime_type,
                filename=f"atlascloud-{len(artifacts) + 1}.{_EXTENSION_BY_MIME[mime_type]}",
                url=item,
            ))
        if not artifacts:
            raise ImageGenerationError(SafeErrorCode.ARTIFACT_INVALID, "The provider returned no image artifacts.")
        return tuple(artifacts)

    def _wait(self, client: BoundedHttpClient, headers: Mapping[str, str], prediction: Mapping[str, Any], timeout: int) -> Mapping[str, Any]:
        """Poll the prediction until it finishes, within the configured deadline."""
        prediction_id = prediction.get("id")
        deadline = time.monotonic() + timeout
        while True:
            status = prediction.get("status")
            if status in {"completed", "succeeded"}:
                return prediction
            if status in {"failed", "cancelled", "canceled"}:
                raise ImageGenerationError(SafeErrorCode.GENERATION_FAILED, "The provider did not complete image generation.")
            if not isinstance(prediction_id, str) or not _ID_PATTERN.match(prediction_id):
                raise ImageGenerationError(SafeErrorCode.GENERATION_FAILED, "The provider returned an invalid image response.")
            if time.monotonic() >= deadline:
                raise ImageGenerationError(
                    SafeErrorCode.PROVIDER_UNAVAILABLE,
                    "The provider did not complete image generation within the configured timeout.",
                )
            time.sleep(_POLL_INTERVAL_SECONDS)
            prediction = self._prediction(client.json("GET", f"/api/v1/model/prediction/{quote(prediction_id)}", headers=headers))

    def generate(self, request: ImageGenerationRequest, config: Mapping[str, Any]) -> ImageGenerationResult:
        credential = self._credential(config)
        model = self._model(request, config)
        timeout = bounded_timeout(config.get("atlascloud_timeout_seconds", 90))
        client = self._client(config)
        headers = self._headers(credential)
        payload = {"model": model, "prompt": request.prompt, "size": request.size.replace("x", "*")}
        submitted = self._prediction(client.json("POST", "/api/v1/model/generateImage", payload, headers=headers))
        finished = self._wait(client, headers, submitted, timeout)
        artifacts = self._artifacts(finished)[: request.count]
        return ImageGenerationResult(provider_id=self.id, artifacts=artifacts, model=model)
