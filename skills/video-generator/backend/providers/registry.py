"""Registry of approved Video Generator providers."""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional

from .base import (
    MAX_REFERENCE_IMAGES,
    SafeErrorCode,
    VideoGenerationError,
    VideoGenerationRequest,
    VideoGenerationResult,
    VideoProvider,
)


class VideoProviderRegistry:
    """In-memory registry that resolves and validates approved providers."""

    def __init__(self) -> None:
        self._providers: Dict[str, VideoProvider] = {}

    def register(self, provider: VideoProvider) -> None:
        provider_id = getattr(provider, "id", "")
        if not provider_id or not isinstance(provider_id, str):
            raise ValueError("Video providers require a non-empty string id.")
        if provider_id in self._providers:
            raise ValueError(f"Video provider '{provider_id}' is already registered.")
        self._providers[provider_id] = provider

    def get(self, provider_id: str) -> VideoProvider:
        provider = self._providers.get(provider_id)
        if provider is None:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_NOT_FOUND,
                "The selected video provider is not available.",
            )
        return provider

    def list(self) -> Iterable[VideoProvider]:
        """Return providers in stable identifier order for settings consumers."""
        return tuple(self._providers[key] for key in sorted(self._providers))

    def resolve(
        self, provider_id: Optional[str], default_provider_id: Optional[str]
    ) -> VideoProvider:
        """Resolve explicit provider first, otherwise use the configured default."""
        selected = provider_id or default_provider_id
        if not selected:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "No video provider is selected. Configure a default provider or select one explicitly.",
            )
        return self.get(selected)

    def generate(
        self,
        request: VideoGenerationRequest,
        config: Mapping[str, Any],
        provider_id: Optional[str] = None,
        default_provider_id: Optional[str] = None,
    ) -> VideoGenerationResult:
        """Generate via one registered provider and validate normalized output."""
        provider = self.resolve(provider_id, default_provider_id)
        self._validate_request(request, provider)
        result = provider.generate(request, config)
        if result.provider_id != provider.id:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned a mismatched provider identifier.",
            )
        result.validate()
        return result

    @staticmethod
    def _validate_request(
        request: VideoGenerationRequest, provider: VideoProvider
    ) -> None:
        capabilities = provider.capabilities
        if not isinstance(request.prompt, str) or not request.prompt.strip():
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST, "A video prompt is required."
            )
        if request.count < 1 or request.count > capabilities.max_videos_per_request:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Requested video count is not supported by the selected provider.",
            )
        if (
            request.size
            and capabilities.supported_sizes
            and not capabilities.allows_custom_sizes
            and request.size not in capabilities.supported_sizes
        ):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Requested video size is not supported by the selected provider.",
            )
        if (
            request.output_format
            and request.output_format not in capabilities.supported_output_formats
        ):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Requested output format is not supported by the selected provider.",
            )
        if (
            request.model
            and capabilities.supported_models
            and request.model not in capabilities.supported_models
        ):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Requested model is not supported by the selected provider.",
            )
        if request.negative_prompt and not capabilities.supports_negative_prompt:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The selected provider does not support negative prompts.",
            )
        if request.seed is not None and not capabilities.supports_seed:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The selected provider does not support seeds.",
            )
        if request.fps is not None and not capabilities.supports_fps:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The selected provider does not support frame rates.",
            )
        if request.frame_count is not None and not capabilities.supports_frame_count:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The selected provider does not support frame counts.",
            )
        if request.duration_seconds is not None and not capabilities.supports_duration:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The selected provider does not support duration.",
            )
        if request.reference_images:
            if not capabilities.supports_reference_images:
                raise VideoGenerationError(
                    SafeErrorCode.INVALID_REQUEST,
                    "The selected provider does not support reference images.",
                )
            if len(request.reference_images) > MAX_REFERENCE_IMAGES:
                raise VideoGenerationError(
                    SafeErrorCode.INVALID_REQUEST,
                    "Too many reference images were supplied.",
                )
            for image in request.reference_images:
                image.validate()


# Built-in providers remain disabled until an administrator turns on their
# ``<id>_enabled`` toggle.  This is the same availability model as the
# Image Generator skill.
from .comfyui import ComfyUiVideoProvider
from .mock import DeterministicMockVideoProvider

provider_registry = VideoProviderRegistry()
provider_registry.register(ComfyUiVideoProvider())
provider_registry.register(DeterministicMockVideoProvider())
