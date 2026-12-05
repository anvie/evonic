"""Submission, injection, and safety tests for the ComfyUI video provider.

ComfyUI exposes an administrator-approved *workflow* rather than a fixed
text-to-video schema, so these tests pin down three things:

* the adapter only fills the provider-neutral prompt/seed/size/fps/frame fields
  into the approved graph and never accepts free-form graph input from an agent,
* it submits to ``POST /prompt``, polls ``GET /history/<id>`` and fetches the
  first video output via ``GET /view``, and
* the endpoint stays behind administrator configuration and local-endpoint
  validation.
"""

import importlib.util
import json
import os
import sys

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROVIDERS_DIR = os.path.join(
    ROOT_DIR, "skills", "video-generator", "backend", "providers"
)

# Load the skill's providers under a unique package name. Several skills ship a
# top-level "providers" package, so a plain sys.path import would collide with
# the Image Generator tests when both suites run in one pytest process.
_PACKAGE_NAME = "video_generator_providers_test"
_spec = importlib.util.spec_from_file_location(
    _PACKAGE_NAME,
    os.path.join(PROVIDERS_DIR, "__init__.py"),
    submodule_search_locations=[PROVIDERS_DIR],
)
_providers = importlib.util.module_from_spec(_spec)
sys.modules[_PACKAGE_NAME] = _providers
assert _spec.loader is not None
_spec.loader.exec_module(_providers)

SafeErrorCode = _providers.SafeErrorCode
ReferenceImage = _providers.ReferenceImage
VideoGenerationError = _providers.VideoGenerationError
VideoGenerationRequest = _providers.VideoGenerationRequest
provider_registry = _providers.provider_registry
ComfyUiVideoProvider = _providers.ComfyUiVideoProvider

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 32


def _config(**overrides):
    config = {
        "comfyui_endpoint": "http://127.0.0.1:8188",
        "comfyui_workflow_template": "Anim-H3",
        "comfyui_timeout_seconds": 900,
        "comfyui_polling_interval_seconds": 1,
    }
    config.update(overrides)
    return config


def _workflow():
    """A minimal text-to-video graph with discoverable neutral inputs."""
    return {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "video_model.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template prompt", "clip": ["1", 1]},
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "blurry, static", "clip": ["1", 1]},
        },
        "4": {
            "class_type": "EmptyLatentVideo",
            "inputs": {"width": 832, "height": 480, "length": 81},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
            },
        },
        "6": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["5", 0], "vae": ["1", 2]},
        },
        "7": {
            "class_type": "VHS_VideoCombine",
            "inputs": {
                "images": ["6", 0],
                "frame_rate": 24,
                "save_output": True,
            },
        },
    }


def _history(filename="AnimH3_00001.mp4", key="gifs", status=None):
    entry = {
        "outputs": {
            "7": {
                key: [
                    {
                        "filename": filename,
                        "subfolder": "",
                        "type": "output",
                        "format": "video/h264-mp4",
                    }
                ]
            }
        }
    }
    if status is not None:
        entry["status"] = status
    return {"job-1": entry}


class _Client:
    """Stand-in for BoundedHttpClient that records every request."""

    def __init__(self, history, content_type="video/mp4", data=MP4):
        self.calls = []
        self._history = history
        self._content_type = content_type
        self._data = data

    def json(self, method, path, payload=None, *, headers=None):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "payload": payload,
                "headers": dict(headers or {}),
            }
        )
        if path == "/prompt":
            return {"prompt_id": "job-1"}
        if path.startswith("/history/"):
            return self._history
        raise AssertionError(f"unexpected json path: {path}")

    def request(self, method, path, *, body=None, headers=None, max_bytes=None):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "payload": None,
                "headers": dict(headers or {}),
                "max_bytes": max_bytes,
                "body": body,
            }
        )
        if path == "/upload/image":
            return (
                json.dumps(
                    {"name": "evonic-ref-1-abc123.png", "subfolder": "", "type": "input"}
                ).encode("utf-8"),
                "application/json",
            )
        return self._data, self._content_type


@pytest.fixture
def install_workflow(tmp_path, monkeypatch):
    """Install a workflow template and point the provider at its directory."""

    def _install(workflow, name="Anim-H3"):
        (tmp_path / f"{name}.json").write_text(json.dumps(workflow), encoding="utf-8")
        monkeypatch.setattr(
            ComfyUiVideoProvider,
            "_workflow_directory",
            staticmethod(lambda: str(tmp_path)),
        )

    return _install


def _generate(provider, client, request, config=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(provider, "_client", lambda _config: client)
    return provider.generate(request, config or _config())


def test_comfyui_submits_approved_workflow_and_fetches_video(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(
            prompt="a paper boat in the rain",
            size="512x288",
            seed=7,
            fps=12,
            frame_count=25,
        ),
        monkeypatch=monkeypatch,
    )

    submit = client.calls[0]
    assert submit["method"] == "POST" and submit["path"] == "/prompt"
    submitted = submit["payload"]["prompt"]
    assert isinstance(submit["payload"]["client_id"], str) and submit["payload"]["client_id"]

    # Prompt, seed, dimensions, fps and length land on the approved nodes.
    assert submitted["2"]["inputs"]["text"] == "a paper boat in the rain"
    assert submitted["5"]["inputs"]["seed"] == 7
    assert (
        submitted["4"]["inputs"]["width"],
        submitted["4"]["inputs"]["height"],
    ) == (512, 288)
    assert submitted["4"]["inputs"]["length"] == 25
    assert submitted["7"]["inputs"]["frame_rate"] == 12

    # The first video output is fetched through the same-origin /view path.
    view = client.calls[-1]
    assert view["method"] == "GET"
    assert view["path"].startswith("/view?")
    assert "AnimH3_00001.mp4" in view["path"]

    assert result.provider_id == "comfyui"
    assert len(result.artifacts) == 1
    assert result.artifacts[0].data == MP4
    assert result.artifacts[0].mime_type == "video/mp4"
    assert result.artifacts[0].filename == "AnimH3_00001.mp4"


def test_comfyui_uses_workflow_dimensions_when_size_is_omitted(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a quiet street", seed=3),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    assert submitted["4"]["inputs"]["width"] == 832
    assert submitted["4"]["inputs"]["height"] == 480
    assert not result.warnings


def test_comfyui_derives_frame_count_from_workflow_fps(install_workflow, monkeypatch):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history())

    _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="drifting clouds", duration_seconds=2),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    # The template's frame_rate is 24, so two seconds becomes 48 frames.
    assert submitted["4"]["inputs"]["length"] == 48


def test_comfyui_handles_noise_seed_and_video_length_variants(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    workflow = _workflow()
    workflow["4"] = {
        "class_type": "EmptyHunyuanLatentVideo",
        "inputs": {"width": 1280, "height": 720, "video_length": 121},
    }
    workflow["5"]["class_type"] = "KSamplerAdvanced"
    workflow["5"]["inputs"].pop("seed")
    workflow["5"]["inputs"]["noise_seed"] = 0
    install_workflow(workflow)
    client = _Client(_history())

    _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a slow pan", seed=9, frame_count=33),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    assert submitted["5"]["inputs"]["noise_seed"] == 9
    assert submitted["4"]["inputs"]["video_length"] == 33


def test_comfyui_applies_duration_to_a_titled_duration_knob(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    workflow = _workflow()
    # Mimic MiniMax H3 graphs: the length is linked through a math expression
    # to a float primitive titled as the duration, whose literal lives upstream.
    workflow["4"] = {
        "class_type": "EmptyLatentVideo",
        "inputs": {"width": 832, "height": 480, "length": ["8", 1]},
    }
    workflow["8"] = {
        "class_type": "ComfyMathExpression",
        "inputs": {"expression": "round(a * 24)", "values.a": ["9", 0]},
    }
    workflow["9"] = {
        "class_type": "PrimitiveFloat",
        "_meta": {"title": "Float (Duration)"},
        "inputs": {"value": ["10", 0]},
    }
    workflow["10"] = {
        "class_type": "easy float",
        "_meta": {"title": "Float"},
        "inputs": {"value": 15},
    }
    install_workflow(workflow)
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a five second test", duration_seconds=5),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    assert submitted["10"]["inputs"]["value"] == 5.0
    assert not result.warnings


def test_comfyui_reads_core_savevideo_images_key(install_workflow, monkeypatch):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(
        _history(filename="AnimH3_00001.webm", key="images"),
        content_type="video/webm",
        data=WEBM,
    )

    result = _generate(
        provider, client, VideoGenerationRequest(prompt="a lantern"), monkeypatch=monkeypatch
    )

    assert result.artifacts[0].mime_type == "video/webm"
    assert result.artifacts[0].filename == "AnimH3_00001.webm"


def test_comfyui_rejects_a_job_that_only_returns_png_frames(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history(filename="AnimH3_00001.png", key="images"))

    with pytest.raises(VideoGenerationError) as error:
        _generate(
            provider,
            client,
            VideoGenerationRequest(prompt="a lantern"),
            monkeypatch=monkeypatch,
        )

    assert error.value.code is SafeErrorCode.GENERATION_FAILED


def test_comfyui_does_not_mutate_the_approved_template(install_workflow, monkeypatch):
    provider = ComfyUiVideoProvider()
    template = _workflow()
    install_workflow(template)
    client = _Client(_history())

    _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a comet", seed=11, size="320x180"),
        monkeypatch=monkeypatch,
    )

    assert template["2"]["inputs"]["text"] == "template prompt"
    assert template["5"]["inputs"]["seed"] == 0
    assert template["4"]["inputs"]["width"] == 832


def test_comfyui_missing_workflow_template_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ComfyUiVideoProvider,
        "_workflow_directory",
        staticmethod(lambda: str(tmp_path)),
    )

    with pytest.raises(VideoGenerationError) as error:
        ComfyUiVideoProvider._load_workflow(
            _config(comfyui_workflow_template="Anim-H3")
        )

    assert error.value.code is SafeErrorCode.PROVIDER_CONFIGURATION


def test_comfyui_requires_a_configured_template():
    with pytest.raises(VideoGenerationError) as error:
        ComfyUiVideoProvider._load_workflow(
            _config(comfyui_workflow_template="")
        )

    assert error.value.code is SafeErrorCode.PROVIDER_CONFIGURATION


@pytest.mark.parametrize(
    "name", ["../evil", "a/b", ".hidden", "bad/name", ".."]
)
def test_comfyui_rejects_unsafe_template_names(name):
    with pytest.raises(VideoGenerationError) as error:
        ComfyUiVideoProvider._load_workflow(
            _config(comfyui_workflow_template=name)
        )

    assert error.value.code is SafeErrorCode.PROVIDER_CONFIGURATION


def test_configuration_issues_reports_a_missing_template_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ComfyUiVideoProvider,
        "_workflow_directory",
        staticmethod(lambda: str(tmp_path)),
    )

    assert ComfyUiVideoProvider.configuration_issues(
        _config(comfyui_workflow_template="Anim-H3")
    ) == ["ComfyUI Workflow Template"]

    (tmp_path / "Anim-H3.json").write_text(json.dumps(_workflow()), encoding="utf-8")
    assert ComfyUiVideoProvider.configuration_issues(
        _config(comfyui_workflow_template="Anim-H3")
    ) == []


def test_comfyui_polls_until_the_job_finishes(install_workflow, monkeypatch):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())

    class _PollingClient(_Client):
        def __init__(self):
            super().__init__({})
            self._polls = 0

        def json(self, method, path, payload=None, *, headers=None):
            if path.startswith("/history/"):
                self._polls += 1
                if self._polls < 2:
                    self.calls.append({"method": method, "path": path, "payload": None})
                    return {}
                return _history()
            return super().json(method, path, payload, headers=headers)

    client = _PollingClient()
    result = _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="slow render"),
        monkeypatch=monkeypatch,
    )

    assert client._polls == 2
    assert len(result.artifacts) == 1


def test_comfyui_reports_workflow_execution_errors(install_workflow, monkeypatch):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history(status={"status_str": "error"}))

    with pytest.raises(VideoGenerationError) as error:
        _generate(
            provider,
            client,
            VideoGenerationRequest(prompt="a broken render"),
            monkeypatch=monkeypatch,
        )

    assert error.value.code is SafeErrorCode.GENERATION_FAILED


# -- reference images ----------------------------------------------------

REFERENCE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _reference_workflow():
    """A MiniMax-H3-shaped graph with one template-wired reference slot."""
    return {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "video_model.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template prompt", "clip": ["1", 1]},
        },
        "4": {
            "class_type": "EmptyLatentVideo",
            "inputs": {"width": 832, "height": 480, "length": 81},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "positive": ["2", 0],
                "negative": ["2", 0],
                "latent_image": ["4", 0],
            },
        },
        "6": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["5", 0], "vae": ["1", 2]},
        },
        "7": {
            "class_type": "VHS_VideoCombine",
            "inputs": {"images": ["6", 0], "frame_rate": 24, "save_output": True},
        },
        "10": {
            "class_type": "MiniMaxH3ReferenceToVideo",
            "inputs": {"prompt": ["2", 0], "ref_images.ref_image_0": ["11", 0]},
        },
        "11": {"class_type": "LoadImage", "inputs": {"image": "Aksa Nuwaira.png"}},
    }


def _reference_image(name="scene.png"):
    return ReferenceImage(
        filename=name, mime_type="image/png", data=REFERENCE_PNG
    )


def test_comfyui_uploads_reference_image_and_appends_a_new_picture_slot(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_reference_workflow())
    client = _Client(_history())

    _generate(
        provider,
        client,
        VideoGenerationRequest(
            prompt="<Picture 1> walks through <Picture 2>",
            frame_count=25,
            reference_images=(_reference_image(),),
        ),
        monkeypatch=monkeypatch,
    )

    upload = client.calls[0]
    assert upload["method"] == "POST"
    assert upload["path"] == "/upload/image"
    assert upload["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="image"' in upload["body"]
    assert b'name="type"' in upload["body"]
    assert REFERENCE_PNG in upload["body"]
    # The stored name is hashed, so an agent filename never reaches the server.
    assert b"scene.png" not in upload["body"]

    submitted = client.calls[1]["payload"]["prompt"]
    node = submitted["10"]["inputs"]
    # The administrator-wired character reference keeps slot 0 ...
    assert node["ref_images.ref_image_0"] == ["11", 0]
    assert submitted["11"]["inputs"]["image"] == "Aksa Nuwaira.png"
    # ... and the uploaded scene is appended as the next picture.
    appended_id = node["ref_images.ref_image_1"][0]
    assert submitted[appended_id]["class_type"] == "LoadImage"
    assert submitted[appended_id]["inputs"]["image"] == "evonic-ref-1-abc123.png"


def test_comfyui_rejects_reference_images_when_the_graph_cannot_take_them(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history())

    with pytest.raises(VideoGenerationError) as error:
        _generate(
            provider,
            client,
            VideoGenerationRequest(
                prompt="a poster frame", reference_images=(_reference_image(),)
            ),
            monkeypatch=monkeypatch,
        )

    assert error.value.code is SafeErrorCode.INVALID_REQUEST
    assert "cannot accept reference images" in error.value.message


def test_comfyui_wires_a_first_frame_for_image_to_video(
    install_workflow, monkeypatch
):
    workflow = {
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template", "clip": ["1", 1]},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {"seed": 0, "positive": ["2", 0]},
        },
        "7": {
            "class_type": "VHS_VideoCombine",
            "inputs": {"images": ["6", 0], "frame_rate": 24},
        },
        "8": {
            "class_type": "MiniMaxH3ImageToVideo",
            "inputs": {"prompt": ["2", 0]},
        },
    }
    install_workflow(workflow)
    provider = ComfyUiVideoProvider()
    client = _Client(_history())

    _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="first frame", reference_images=(_reference_image(),)),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[1]["payload"]["prompt"]
    first_frame_id = submitted["8"]["inputs"]["first_frame"][0]
    assert submitted[first_frame_id]["class_type"] == "LoadImage"
    assert submitted[first_frame_id]["inputs"]["image"] == "evonic-ref-1-abc123.png"


def test_registry_rejects_reference_images_for_unsupported_providers():
    mock = provider_registry.get("mock")

    with pytest.raises(VideoGenerationError) as error:
        provider_registry._validate_request(
            VideoGenerationRequest(prompt="a clip", reference_images=(_reference_image(),)),
            mock,
        )

    assert error.value.code is SafeErrorCode.INVALID_REQUEST
    assert "does not support reference images" in error.value.message


def test_comfyui_injects_negative_prompt_into_sampler_negative_edge(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    install_workflow(_workflow())
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(
            prompt="a paper boat in the rain",
            negative_prompt="blurry, low quality, text overlay",
        ),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    assert submitted["2"]["inputs"]["text"] == "a paper boat in the rain"
    assert submitted["3"]["inputs"]["text"] == "blurry, low quality, text overlay"
    assert not result.warnings


def test_comfyui_falls_back_to_a_titled_negative_primitive(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    workflow = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": "video_model.safetensors"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template prompt", "clip": ["1", 1]},
        },
        "4": {
            "class_type": "EmptyLatentVideo",
            "inputs": {"width": 832, "height": 480, "length": 81},
        },
        "5": {
            "class_type": "BasicGuider",
            "inputs": {"conditioning": ["2", 0], "model": ["1", 0]},
        },
        "9": {
            "class_type": "PrimitiveStringMultiline",
            "_meta": {"title": "Negative Prompt"},
            "inputs": {"value": "low quality"},
        },
        "6": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["5", 0], "vae": ["1", 2]},
        },
        "7": {
            "class_type": "VHS_VideoCombine",
            "inputs": {"images": ["6", 0], "frame_rate": 24, "save_output": True},
        },
    }
    install_workflow(workflow)
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a slow pan", negative_prompt="flicker"),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    assert submitted["2"]["inputs"]["text"] == "a slow pan"
    assert submitted["9"]["inputs"]["value"] == "flicker"
    assert not result.warnings


def test_comfyui_warns_when_the_graph_has_no_negative_input(
    install_workflow, monkeypatch
):
    provider = ComfyUiVideoProvider()
    workflow = _workflow()
    workflow["5"]["inputs"].pop("negative")
    install_workflow(workflow)
    client = _Client(_history())

    result = _generate(
        provider,
        client,
        VideoGenerationRequest(prompt="a quiet street", negative_prompt="blurry"),
        monkeypatch=monkeypatch,
    )

    submitted = client.calls[0]["payload"]["prompt"]
    # The unrelated text node is left untouched rather than guessed at.
    assert submitted["3"]["inputs"]["text"] == "blurry, static"
    assert any("no discoverable negative prompt input" in item for item in result.warnings)
    assert workflow["5"]["inputs"].get("negative") is None


def test_comfyui_capabilities_and_registry_accept_negative_prompts():
    provider = ComfyUiVideoProvider()
    assert provider.capabilities.supports_negative_prompt is True

    provider_registry._validate_request(
        VideoGenerationRequest(prompt="a clip", negative_prompt="blurry"),
        provider,
    )
