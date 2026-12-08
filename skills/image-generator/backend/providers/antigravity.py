"""Image generation through the signed-in Antigravity (``agy``) CLI.

No API key: images count against the Google account that ``agy`` is signed in
with. How the CLI is locked down lives in ``backend.provider.agy_images``.
"""
from __future__ import annotations

from typing import Any, Mapping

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

# ``agy`` takes an aspect ratio, not pixel dimensions.
_ASPECT_RATIO_BY_SIZE = {
    "512x512": "1:1",
    "768x768": "1:1",
    "1024x1024": "1:1",
    "768x1024": "3:4",
    "768x1344": "9:16",
    "832x1248": "2:3",
    "1024x768": "4:3",
    "1344x768": "16:9",
    "1248x832": "3:2",
}

_ERRORS = {
    "unavailable": (SafeErrorCode.PROVIDER_UNAVAILABLE,
                    "Antigravity image generation has no capacity right now; retry later."),
    "rate_limited": (SafeErrorCode.RATE_LIMITED,
                     "The Antigravity account reached its usage limit; retry later."),
    "rejected": (SafeErrorCode.CONTENT_REJECTED, "The provider rejected the image prompt."),
    "configuration": (SafeErrorCode.PROVIDER_CONFIGURATION,
                      "The Antigravity CLI is not installed or not signed in."),
    "failed": (SafeErrorCode.GENERATION_FAILED, "Antigravity did not produce an image."),
}


class AntigravityProvider(ImageProvider):
    """Generate one image with ``agy``'s ``generate_image`` tool."""

    id = "antigravity"
    display_name = "Antigravity (agy CLI) image generation"
    capabilities = ProviderCapabilities(
        supported_sizes=tuple(_ASPECT_RATIO_BY_SIZE),
        max_images_per_request=1,
        # The CLI decides the real format (usually JPEG).
        supported_output_formats=("png", "jpeg"),
    )
    config_fields = (
        ProviderConfigField(
            "antigravity_timeout_seconds", "Antigravity Timeout (seconds)", type="number",
            default=180, description="Time limit for one generation, from 30 through 600 seconds.",
        ),
    )

    def generate(self, request: ImageGenerationRequest, config: Mapping[str, Any]) -> ImageGenerationResult:
        from backend.provider.agy_images import AgyImageError, generate_image

        if request.model:
            raise ImageGenerationError(SafeErrorCode.INVALID_REQUEST,
                                       "Antigravity does not let the caller choose an image model.")
        try:
            timeout = int(float(config.get("antigravity_timeout_seconds") or 180))
        except (TypeError, ValueError):
            timeout = 180
        try:
            data, mime_type = generate_image(
                request.prompt, _ASPECT_RATIO_BY_SIZE[request.size], min(max(timeout, 30), 600))
        except AgyImageError as exc:
            raise ImageGenerationError(*_ERRORS[exc.kind]) from exc
        extension = ".png" if mime_type == "image/png" else ".jpg"
        artifact = ImageArtifact(mime_type=mime_type, filename=f"antigravity-1{extension}", data=data)
        return ImageGenerationResult(provider_id=self.id, artifacts=(artifact,))
