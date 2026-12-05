"""Integration coverage for the Video Generator skill tool backends."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT_DIR / "skills" / "video-generator"
BACKEND_DIR = SKILL_DIR / "backend"


def _load_tool_module(tool_name: str):
    """Load a skill tool under a unique package so its relative imports work."""
    package_name = "test_video_generator_backend"
    for name in tuple(sys.modules):
        if name == package_name or name.startswith(f"{package_name}."):
            del sys.modules[name]

    spec = importlib.util.spec_from_file_location(
        package_name,
        BACKEND_DIR / "__init__.py",
        submodule_search_locations=[str(BACKEND_DIR)],
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = package
    assert spec.loader is not None
    spec.loader.exec_module(package)
    return __import__(f"{package_name}.tools.{tool_name}", fromlist=["execute"])


@pytest.fixture
def video_tool(monkeypatch, tmp_path):
    tool = _load_tool_module("generate_video")
    import backend.tools.save_artifact as save_artifact

    # Exercise real byte persistence while isolating the test artifact root.
    monkeypatch.setattr(save_artifact, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "mock",
            "mock_enabled": True,
            "max_videos_per_request": 2,
        },
    )
    return tool


def test_generate_video_persists_a_validated_compact_artifact(video_tool, tmp_path):
    result = video_tool.execute(
        {"id": "video-tool-agent-one"},
        {
            "prompt": "A paper boat drifting down a rainy street",
            "size": "256x256",
            "frame_count": 4,
            "seed": 42,
            "output_format": "gif",
            "model": "deterministic-mock-v1",
        },
    )

    assert result["status"] == "success"
    assert result["provider"] == "mock"
    assert result["model"] == "deterministic-mock-v1"
    assert set(result) == {"status", "provider", "model", "artifacts"}
    assert len(result["artifacts"]) == 1
    artifact = result["artifacts"][0]
    assert set(artifact) == {"filename", "mime_type", "size"}
    assert re.fullmatch(
        r"generated-video-1-\d{19}-mock-[a-f0-9]+\.gif", artifact["filename"]
    )
    assert artifact["mime_type"] == "image/gif"
    assert artifact["size"] > 0

    persisted = (
        tmp_path
        / "shared"
        / "agents"
        / "video-tool-agent-one"
        / "artifacts"
        / artifact["filename"]
    )
    assert persisted.read_bytes().startswith((b"GIF87a", b"GIF89a"))


def test_generate_video_uses_no_implicit_provider_fallback(video_tool, monkeypatch):
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "",
            "mock_enabled": True,
            "max_videos_per_request": 1,
        },
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-two"}, {"prompt": "A flower"}
    )

    assert result == {
        "status": "error",
        "error": {
            "code": "provider_configuration",
            "message": "No video provider is selected. Configure a default provider or select one explicitly.",
        },
    }


def test_generate_video_requires_an_enabled_provider(video_tool, monkeypatch):
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "mock",
            "mock_enabled": False,
            "max_videos_per_request": 1,
        },
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-three"}, {"prompt": "A flower"}
    )

    assert result["error"]["code"] == "provider_disabled"


def test_generate_video_rejects_an_invalid_size(video_tool):
    result = video_tool.execute(
        {"id": "video-tool-agent-four"},
        {"prompt": "A flower", "size": "wide"},
    )

    assert result["error"]["code"] == "invalid_request"


def test_video_validation_rejects_a_mime_container_mismatch(video_tool):
    artifact = video_tool.VideoArtifact(
        mime_type="video/mp4",
        filename="not-a-video.mp4",
        data=b"\x89PNG\r\n\x1a\nnot-a-video",
    )

    with pytest.raises(video_tool.VideoGenerationError) as error:
        video_tool._validate_video_bytes(artifact, 1024)

    assert error.value.code is video_tool.SafeErrorCode.ARTIFACT_INVALID


def test_list_providers_returns_only_enabled_providers(monkeypatch):
    tool = _load_tool_module("list_providers")
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {"mock_enabled": True, "default_provider": "mock"},
    )

    result = tool.execute({"id": "video-tool-agent-five"}, {})

    assert result["status"] == "success"
    assert result["count"] == 1
    provider = result["providers"][0]
    assert provider["id"] == "mock"
    assert provider["is_default"] is True
    assert provider["configured"] is True
    assert provider["capabilities"]["supports_frame_count"] is True
    assert provider["capabilities"]["allows_custom_sizes"] is True


def test_list_providers_reports_a_missing_comfyui_template(monkeypatch, tmp_path):
    tool = _load_tool_module("list_providers")
    package = sys.modules["skill_video_generator_providers"]
    monkeypatch.setattr(
        package.ComfyUiVideoProvider,
        "_workflow_directory",
        staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "comfyui_enabled": True,
            "default_provider": "comfyui",
            "comfyui_endpoint": "http://127.0.0.1:8188",
            "comfyui_workflow_template": "Anim-H3",
        },
    )

    result = tool.execute({"id": "video-tool-agent-six"}, {})

    assert result["status"] == "success"
    assert result["count"] == 1
    provider = result["providers"][0]
    assert provider["id"] == "comfyui"
    assert provider["configured"] is False
    assert "ComfyUI Workflow Template" in provider["missing_config"]


# -- reference image confinement -----------------------------------------

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _write_png(path: Path, data: bytes = PNG_BYTES) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_reference_images_reject_paths_outside_the_agent_roots(video_tool, tmp_path):
    outside = _write_png(tmp_path / "elsewhere" / "scene.png")

    result = video_tool.execute(
        {"id": "video-tool-agent-ref"},
        {"prompt": "A scene", "reference_images": [str(outside)]},
    )

    assert result["status"] == "error"
    assert result["error"]["code"] == "permission_denied"


def test_reference_images_reject_another_agents_attachments(video_tool, tmp_path):
    other = _write_png(
        tmp_path / "data" / "attachments" / "someone-else" / "scene.png"
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-ref"},
        {"prompt": "A scene", "reference_images": [str(other)]},
    )

    assert result["status"] == "error"
    assert result["error"]["code"] == "permission_denied"


def test_reference_images_from_agent_attachments_reach_the_provider_check(
    video_tool, tmp_path
):
    attachment = _write_png(
        tmp_path / "data" / "attachments" / "video-tool-agent-ref" / "scene.png"
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-ref"},
        {"prompt": "A scene", "reference_images": [str(attachment)]},
    )

    # The path is accepted, so the rejection now comes from the mock provider
    # not advertising reference-image support.
    assert result["status"] == "error"
    assert result["error"]["code"] == "invalid_request"
    assert "does not support reference images" in result["error"]["message"]


def test_reference_images_reject_content_that_does_not_match_the_extension(
    video_tool, tmp_path
):
    spoofed = _write_png(
        tmp_path / "data" / "attachments" / "video-tool-agent-ref" / "scene.png",
        data=b"\xff\xd8\xff\xe0" + b"\x00" * 32,
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-ref"},
        {"prompt": "A scene", "reference_images": [str(spoofed)]},
    )

    assert result["status"] == "error"
    assert result["error"]["code"] == "invalid_request"
    assert "does not match its file type" in result["error"]["message"]


def test_reference_images_are_limited_to_nine_paths(video_tool):
    result = video_tool.execute(
        {"id": "video-tool-agent-ref"},
        {"prompt": "A scene", "reference_images": ["a.png"] * 10},
    )

    assert result["status"] == "error"
    assert result["error"]["code"] == "invalid_request"
    assert "At most 9 reference images" in result["error"]["message"]


def test_reference_images_accept_a_repository_relative_path(video_tool, tmp_path):
    _write_png(
        tmp_path / "data" / "attachments" / "video-tool-agent-rel" / "scene.png"
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-rel"},
        {
            "prompt": "A scene",
            "reference_images": [
                "data/attachments/video-tool-agent-rel/scene.png"
            ],
        },
    )

    assert result["status"] == "error"
    # Confinement passed; the mock provider simply cannot use the image.
    assert result["error"]["code"] == "invalid_request"
    assert "does not support reference images" in result["error"]["message"]


def test_generate_video_passes_negative_prompt_to_the_provider(video_tool):
    base_args = {
        "prompt": "A paper boat drifting down a rainy street",
        "size": "256x256",
        "frame_count": 4,
        "seed": 42,
        "output_format": "gif",
        "model": "deterministic-mock-v1",
    }

    without_negative = video_tool.execute(
        {"id": "video-tool-agent-negative-a"}, dict(base_args)
    )
    with_negative = video_tool.execute(
        {"id": "video-tool-agent-negative-b"},
        {**base_args, "negative_prompt": "blurry, low quality"},
    )

    assert without_negative["status"] == "success"
    assert with_negative["status"] == "success"
    assert (
        without_negative["artifacts"][0]["filename"]
        != with_negative["artifacts"][0]["filename"]
    )


def test_reference_images_accept_a_bare_attachment_filename(video_tool, tmp_path):
    _write_png(
        tmp_path
        / "data"
        / "attachments"
        / "video-tool-agent-name"
        / "session-1"
        / "scene.png"
    )

    result = video_tool.execute(
        {"id": "video-tool-agent-name"},
        {"prompt": "A scene", "reference_images": ["scene.png"]},
    )

    assert result["status"] == "error"
    assert result["error"]["code"] == "invalid_request"
    assert "does not support reference images" in result["error"]["message"]
