"""Provider-neutral contracts for video generation.

This module deliberately contains no network or provider SDK code.  Production
providers implement :class:`VideoProvider` and return the normalized types
below, allowing the tool executor to remain provider agnostic.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence


class SafeErrorCode(str, Enum):
    """Stable, non-sensitive categories suitable for agent-facing errors."""

    INVALID_REQUEST = "invalid_request"
    PROVIDER_NOT_FOUND = "provider_not_found"
    PROVIDER_DISABLED = "provider_disabled"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_CONFIGURATION = "provider_configuration"
    PERMISSION_DENIED = "permission_denied"
    CONTENT_REJECTED = "content_rejected"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    CANCELLED = "cancelled"
    GENERATION_FAILED = "generation_failed"
    ARTIFACT_INVALID = "artifact_invalid"


class VideoGenerationError(Exception):
    """Provider failure that exposes a safe category and sanitized message."""

    def __init__(self, code: SafeErrorCode, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> Dict[str, str]:
        return {"code": self.code.value, "message": self.message}


# Reference images condition a generation on agent-supplied artwork (a
# character sheet, a location plate, a style frame).  They are held in memory
# rather than as paths so providers never read arbitrary host files.
MAX_REFERENCE_IMAGES = 9
MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024
SUPPORTED_REFERENCE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


@dataclass(frozen=True)
class ReferenceImage:
    """One validated still image supplied as generation conditioning."""

    filename: str
    mime_type: str
    data: bytes

    def validate(self) -> None:
        if (
            not self.filename
            or "/" in self.filename
            or "\\" in self.filename
            or self.filename.startswith(".")
        ):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image has an unsafe filename.",
            )
        if self.mime_type.lower() not in SUPPORTED_REFERENCE_MIME_TYPES:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Reference images must be PNG, JPEG, or WebP.",
            )
        if not self.data:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST, "A reference image is empty."
            )
        if len(self.data) > MAX_REFERENCE_IMAGE_BYTES:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image exceeds the permitted size.",
            )


@dataclass(frozen=True)
class ProviderConfigField:
    """Declarative schema for provider-specific configuration fields."""

    name: str
    label: str
    type: str = "string"
    required: bool = False
    secret: bool = False
    default: Any = ""
    description: str = ""
    choices: Sequence[str] = ()

    def as_manifest_variable(self) -> Dict[str, Any]:
        """Convert to the existing skill variable schema where possible."""
        variable_type = "secret" if self.secret else self.type
        variable = {
            "name": self.name,
            "label": self.label,
            "type": variable_type,
            "default": self.default,
            "description": self.description,
        }
        if self.choices:
            variable["choices"] = list(self.choices)
        return variable


@dataclass(frozen=True)
class VideoProviderCapabilities:
    """Generation options a provider can support."""

    supported_sizes: Sequence[str]
    max_videos_per_request: int = 1
    supported_output_formats: Sequence[str] = ("mp4",)
    supported_models: Sequence[str] = ()
    supports_negative_prompt: bool = False
    supports_seed: bool = False
    supports_fps: bool = False
    supports_frame_count: bool = False
    supports_duration: bool = False
    supports_reference_images: bool = False
    allows_custom_sizes: bool = False


@dataclass(frozen=True)
class VideoGenerationRequest:
    """A validated, provider-neutral request to create one or more videos."""

    prompt: str
    size: Optional[str] = None
    count: int = 1
    fps: Optional[float] = None
    frame_count: Optional[int] = None
    duration_seconds: Optional[float] = None
    negative_prompt: Optional[str] = None
    seed: Optional[int] = None
    model: Optional[str] = None
    output_format: Optional[str] = None
    # Ordered conditioning stills; a provider that supports them maps index 0 to
    # ``<Picture 1>`` and so on.
    reference_images: Sequence[ReferenceImage] = ()
    provider_options: Mapping[str, Any] = field(default_factory=dict)


# Video-ish containers accepted from a provider.  Animated GIF and animated
# WebP are included because community ComfyUI video nodes can emit them.
_SUPPORTED_MIME_TYPES = frozenset(
    {
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "video/x-matroska",
        "image/gif",
        "image/webp",
    }
)


@dataclass(frozen=True)
class VideoArtifact:
    """Validated video output before Evonic artifact persistence.

    Exactly one of ``data`` or ``url`` must be supplied.  ``data`` is raw video
    bytes; it is intentionally kept separate from any agent-facing artifact ID.
    """

    mime_type: str
    filename: str
    data: Optional[bytes] = None
    url: Optional[str] = None
    revised_prompt: Optional[str] = None

    def validate(self) -> None:
        if self.mime_type.lower() not in _SUPPORTED_MIME_TYPES:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned an unsupported video MIME type.",
            )
        if not self.filename or "/" in self.filename or "\\" in self.filename:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned an unsafe video filename.",
            )
        if (self.data is None) == (self.url is None):
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider must return exactly one video source.",
            )
        if self.data is not None and not self.data:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned an empty video artifact.",
            )
        if self.url is not None and not self.url.startswith("https://"):
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned an unsafe video URL.",
            )


@dataclass(frozen=True)
class VideoGenerationResult:
    """Normalized successful video-generation response."""

    provider_id: str
    artifacts: Sequence[VideoArtifact]
    model: Optional[str] = None
    request_id: Optional[str] = None
    warnings: Sequence[str] = ()

    def validate(self) -> None:
        if not self.artifacts:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "Provider returned no video artifacts.",
            )
        for artifact in self.artifacts:
            artifact.validate()


class VideoProvider(ABC):
    """Contract implemented by each approved video-generation provider."""

    id: str
    display_name: str
    capabilities: VideoProviderCapabilities
    config_fields: Sequence[ProviderConfigField] = ()
    is_local: bool = False

    @abstractmethod
    def generate(
        self,
        request: VideoGenerationRequest,
        config: Mapping[str, Any],
    ) -> VideoGenerationResult:
        """Generate videos or raise :class:`VideoGenerationError`.

        Implementations must never expose credentials, raw provider payloads, or
        internal network details in error messages.
        """
