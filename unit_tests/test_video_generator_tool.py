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


# --------------------------------------------------------------- queueing


def _config(monkeypatch, **extra):
    config = {"default_provider": "mock", "mock_enabled": True, "max_videos_per_request": 2, **extra}
    monkeypatch.setattr("backend.skills_manager.skills_manager.get_skill_config", lambda _skill_id: config)


def _slow(video_tool, monkeypatch, seconds, log, fail_on=None):
    """Make every provider request take `seconds`, noting when each starts and ends. Like a real provider (the mock
    makes one video whatever the count) it returns `count` videos. `fail_on`: the number of the request that fails."""
    import time
    from dataclasses import replace

    real = video_tool.provider_registry.generate

    def generate(request, config, provider_id=None):
        log.append(("start", request.count, time.monotonic()))
        try:
            time.sleep(seconds)
            if fail_on is not None and sum(1 for k, _, _ in log if k == "start") == fail_on:
                raise video_tool.VideoGenerationError(video_tool.SafeErrorCode.GENERATION_FAILED, "ComfyUI went away")
            result = real(request, config, provider_id=provider_id)
            first = result.artifacts[0]
            videos = tuple(replace(first, filename=f"{n}-{first.filename}") for n in range(request.count))
            return replace(result, artifacts=videos)
        finally:
            log.append(("end", request.count, time.monotonic()))

    monkeypatch.setattr(video_tool.provider_registry, "generate", generate)


_REQUEST = {"prompt": "A paper boat", "size": "256x256", "frame_count": 2, "output_format": "gif"}


def test_a_count_over_the_request_limit_is_queued_in_batches_not_refused(video_tool, monkeypatch):
    log = []
    _slow(video_tool, monkeypatch, 0, log)
    result = video_tool.execute({"id": "queue-agent-batches"}, {**_REQUEST, "count": 5, "seed": 7})

    assert result["status"] == "success"
    assert len(result["artifacts"]) == 5
    assert result["batches"] == 3
    # the mock provider takes 2 per request: 2 + 2 + 1, one after another
    assert [count for kind, count, _ in log if kind == "start"] == [2, 2, 1]
    assert len({a["filename"] for a in result["artifacts"]}) == 5


def test_the_limit_is_the_smaller_of_the_setting_and_the_provider(video_tool, monkeypatch):
    log = []
    _config(monkeypatch, max_videos_per_request=1)
    _slow(video_tool, monkeypatch, 0, log)
    result = video_tool.execute({"id": "queue-agent-one"}, {**_REQUEST, "count": 3})
    assert result["status"] == "success" and len(result["artifacts"]) == 3
    assert [count for kind, count, _ in log if kind == "start"] == [1, 1, 1]


def test_a_second_generation_waits_for_the_running_one_instead_of_failing(video_tool, monkeypatch):
    import threading

    log = []
    _slow(video_tool, monkeypatch, 0.4, log)
    agent = {"id": "queue-agent-concurrent"}
    results = {}

    def run(name):
        results[name] = video_tool.execute(agent, _REQUEST)

    threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b", "c")]
    for t in threads:
        t.start()
        # arrive in a known order
        import time

        time.sleep(0.05)
    for t in threads:
        t.join(10)

    assert all(r["status"] == "success" for r in results.values()), results
    starts = [t for kind, _, t in log if kind == "start"]
    ends = [t for kind, _, t in log if kind == "end"]
    # max_concurrent_requests is 1: each one starts only after the previous one ended
    assert starts[1] >= ends[0] and starts[2] >= ends[1]


def test_other_agents_do_not_wait_for_each_other(video_tool, monkeypatch):
    import threading
    import time

    log = []
    _slow(video_tool, monkeypatch, 0.4, log)
    started = time.monotonic()
    threads = [threading.Thread(target=video_tool.execute, args=({"id": f"queue-agent-own-{i}"}, _REQUEST)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert time.monotonic() - started < 0.75


def test_a_request_over_the_rate_limit_waits_for_the_window(video_tool, monkeypatch):
    import time

    _config(monkeypatch, requests_per_minute=1, rate_limit_window_seconds=1)
    agent = {"id": "queue-agent-rate"}
    assert video_tool.execute(agent, _REQUEST)["status"] == "success"
    started = time.monotonic()
    second = video_tool.execute(agent, _REQUEST)
    assert second["status"] == "success"
    assert time.monotonic() - started >= 0.8


def test_a_request_is_refused_only_when_the_queue_wait_runs_out(video_tool, monkeypatch):
    import threading
    import time

    log = []
    _config(monkeypatch, queue_wait_seconds=1)
    _slow(video_tool, monkeypatch, 2.0, log)
    agent = {"id": "queue-agent-timeout"}
    first = threading.Thread(target=video_tool.execute, args=(agent, _REQUEST))
    first.start()
    time.sleep(0.1)
    started = time.monotonic()
    refused = video_tool.execute(agent, _REQUEST)
    assert refused["status"] == "error"
    assert refused["error"]["code"] == "rate_limited"
    assert 0.8 <= time.monotonic() - started < 1.8
    first.join(10)


def test_a_quota_smaller_than_the_request_is_refused_at_once(video_tool, monkeypatch):
    _config(monkeypatch, videos_per_day=1)
    refused = video_tool.execute({"id": "queue-agent-quota"}, {**_REQUEST, "count": 2})
    assert refused["status"] == "error"
    assert refused["error"]["code"] == "quota_exceeded"


def test_what_earlier_batches_made_is_kept_when_a_later_one_fails(video_tool, monkeypatch):
    log = []
    _slow(video_tool, monkeypatch, 0, log, fail_on=2)
    result = video_tool.execute({"id": "queue-agent-partial"}, {**_REQUEST, "count": 4})
    assert result["status"] == "success"
    assert len(result["artifacts"]) == 2
    assert "ComfyUI went away" in result["warnings"][0]
    assert "2 video(s) were not made" in result["warnings"][0]


def test_when_the_first_batch_fails_the_call_fails(video_tool, monkeypatch):
    log = []
    _slow(video_tool, monkeypatch, 0, log, fail_on=1)
    result = video_tool.execute({"id": "queue-agent-first-fails"}, {**_REQUEST, "count": 4})
    assert result["status"] == "error"


def test_a_concurrency_setting_above_the_cap_is_held_to_the_cap_not_refused(video_tool, monkeypatch):
    for value in (5, 40, "9"):
        _config(monkeypatch, max_concurrent_requests=value)
        result = video_tool.execute({"id": f"cap-agent-{value}"}, _REQUEST)
        assert result["status"] == "success", (value, result)
    _config(monkeypatch, max_concurrent_requests="many")
    assert video_tool.execute({"id": "cap-agent-bad"}, _REQUEST)["status"] != "success"


def test_every_setting_above_its_cap_is_held_to_the_cap_not_refused(video_tool, monkeypatch):
    _config(
        monkeypatch,
        max_videos_per_request=9,
        requests_per_minute=500,
        videos_per_day=10**9,
        rate_limit_window_seconds=10**6,
        queue_wait_seconds=10**9,
        max_output_megabytes=99999,
        max_concurrent_requests=8,
    )
    _slow(video_tool, monkeypatch, 0, [])
    result = video_tool.execute({"id": "cap-agent-all"}, {**_REQUEST, "count": 3})
    assert result["status"] == "success", result
    assert len(result["artifacts"]) == 3
    # a setting that is not a positive integer is still reported, naming the setting
    for field, value in (("requests_per_minute", 0), ("videos_per_day", "lots"), ("queue_wait_seconds", -5)):
        _config(monkeypatch, **{field: value})
        refused = video_tool.execute({"id": f"cap-agent-bad-{field}"}, _REQUEST)
        assert refused["status"] == "error" and field in refused["error"]["message"]


def test_the_in_flight_counter_returns_to_zero_after_success_failure_and_a_queue_timeout(video_tool, monkeypatch):
    import threading
    import time

    agent = {"id": "counter-agent"}
    key = video_tool._agent_key(agent)
    assert video_tool.execute(agent, _REQUEST)["status"] == "success"
    assert video_tool._ACTIVE_REQUESTS[key] == 0

    log = []
    _slow(video_tool, monkeypatch, 0, log, fail_on=1)
    assert video_tool.execute(agent, _REQUEST)["status"] == "error"
    assert video_tool._ACTIVE_REQUESTS[key] == 0

    # a request that waited in the queue and gave up took no slot, and the one it waited for gives its slot back
    _config(monkeypatch, queue_wait_seconds=1)
    _slow(video_tool, monkeypatch, 1.5, [])
    first = threading.Thread(target=video_tool.execute, args=(agent, _REQUEST))
    first.start()
    time.sleep(0.1)
    assert video_tool.execute(agent, _REQUEST)["error"]["code"] == "rate_limited"
    first.join(10)
    assert video_tool._ACTIVE_REQUESTS[key] == 0
    assert not video_tool._WAITERS[key]
    # and the next request goes straight through
    _slow(video_tool, monkeypatch, 0, [])
    assert video_tool.execute(agent, _REQUEST)["status"] == "success"
