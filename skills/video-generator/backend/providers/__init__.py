"""Provider contracts and registry for the Video Generator skill."""

from .base import (
    ProviderConfigField,
    SafeErrorCode,
    VideoArtifact,
    VideoGenerationError,
    VideoGenerationRequest,
    VideoGenerationResult,
    VideoProvider,
    VideoProviderCapabilities,
)
from .comfyui import ComfyUiVideoProvider
from .mock import DeterministicMockVideoProvider
from .registry import VideoProviderRegistry, provider_registry

__all__ = [
    "ComfyUiVideoProvider",
    "DeterministicMockVideoProvider",
    "ProviderConfigField",
    "SafeErrorCode",
    "VideoArtifact",
    "VideoGenerationError",
    "VideoGenerationRequest",
    "VideoGenerationResult",
    "VideoProvider",
    "VideoProviderCapabilities",
    "VideoProviderRegistry",
    "provider_registry",
]
