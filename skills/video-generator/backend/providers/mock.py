"""Deterministic animated-GIF provider for tests and local development."""

from __future__ import annotations

import hashlib
from io import BytesIO
from typing import Any, Mapping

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


class DeterministicMockVideoProvider(VideoProvider):
    """Offline provider that never calls a network and returns a valid GIF."""

    id = "mock"
    display_name = "Deterministic Mock"
    is_local = True
    capabilities = VideoProviderCapabilities(
        supported_sizes=(
            "256x256",
            "512x512",
            "832x480",
            "480x832",
            "1024x576",
            "576x1024",
            "1280x720",
            "720x1280",
        ),
        max_videos_per_request=2,
        supported_output_formats=("gif",),
        supported_models=("deterministic-mock-v1",),
        supports_negative_prompt=True,
        supports_seed=True,
        supports_fps=True,
        supports_frame_count=True,
        supports_duration=True,
        allows_custom_sizes=True,
    )
    config_fields = (
        ProviderConfigField(
            name="mock_enabled",
            label="Enable deterministic mock provider",
            type="boolean",
            default=False,
            description="Allows the offline deterministic provider for automated tests and local development.",
        ),
    )

    @staticmethod
    def _dimensions(size: str | None) -> tuple[int, int]:
        width, height = 256, 256
        if size:
            left, _, right = str(size).partition("x")
            try:
                width, height = int(left), int(right)
            except (TypeError, ValueError) as exc:
                raise VideoGenerationError(
                    SafeErrorCode.INVALID_REQUEST,
                    "The mock provider requires a valid video size.",
                ) from exc
        # Keep development artifacts small and fast to render/encode, scaling
        # down proportionally so the requested aspect ratio is preserved.
        if width > 512 or height > 512:
            scale = min(512 / width, 512 / height)
            width = max(int(width * scale), 16)
            height = max(int(height * scale), 16)
        width = min(max(width, 16), 512)
        height = min(max(height, 16), 512)
        return width, height

    @staticmethod
    def _frame_count(request: VideoGenerationRequest) -> int:
        if request.frame_count is not None:
            return min(max(int(request.frame_count), 2), 24)
        fps = float(request.fps or 8.0)
        if request.duration_seconds is not None:
            return min(max(int(round(request.duration_seconds * fps)), 2), 24)
        return 8

    def generate(
        self, request: VideoGenerationRequest, config: Mapping[str, Any]
    ) -> VideoGenerationResult:
        try:
            from PIL import Image, ImageDraw
        except Exception as exc:  # pragma: no cover - Pillow is a runtime dep
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The mock provider requires the Pillow library.",
            ) from exc

        width, height = self._dimensions(request.size)
        frame_count = self._frame_count(request)
        fps = min(max(float(request.fps or 8.0), 1.0), 30.0)
        digest = hashlib.sha256(
            (
                f"{request.prompt}|{request.negative_prompt or ''}|"
                f"{width}x{height}|{frame_count}|{request.seed}"
            ).encode("utf-8")
        ).hexdigest()[:12]

        base = (
            int(digest[0:2], 16),
            int(digest[2:4], 16),
            int(digest[4:6], 16),
        )
        accent = (
            int(digest[6:8], 16),
            int(digest[8:10], 16),
            int(digest[10:12], 16),
        )
        block = max(width // 6, 4)
        travel = max(width - block, 1)
        frames = []
        for index in range(frame_count):
            image = Image.new("RGB", (width, height), base)
            draw = ImageDraw.Draw(image)
            x = int(travel * (index / max(frame_count - 1, 1)))
            draw.rectangle(
                [x, height // 3, x + block, height // 3 + block],
                fill=accent,
            )
            frames.append(image)

        buffer = BytesIO()
        frames[0].save(
            buffer,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=max(int(1000 / fps), 20),
            loop=0,
            optimize=False,
        )
        data = buffer.getvalue()
        if not data:
            raise VideoGenerationError(
                SafeErrorCode.GENERATION_FAILED,
                "The mock provider could not encode a video artifact.",
            )

        artifact = VideoArtifact(
            mime_type="image/gif",
            filename=f"mock-{digest}.gif",
            data=data,
            revised_prompt=request.prompt,
        )
        return VideoGenerationResult(
            provider_id=self.id,
            artifacts=(artifact,),
            model="deterministic-mock-v1",
            request_id=hashlib.sha256(request.prompt.encode("utf-8")).hexdigest()[:16],
        )
