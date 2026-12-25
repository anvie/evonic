"""Integration coverage for the Image Generator skill tool backend."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT_DIR / "skills" / "image-generator"
BACKEND_DIR = SKILL_DIR / "backend"


def _load_tool_module():
    """Load the skill tool under a unique package so its relative imports work."""
    package_name = "test_image_generator_backend"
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
    return __import__(f"{package_name}.tools.generate_image", fromlist=["execute"])


@pytest.fixture
def image_tool(monkeypatch, tmp_path):
    tool = _load_tool_module()
    import backend.tools.save_artifact as save_artifact

    # Exercise real byte persistence while isolating the test artifact root.
    monkeypatch.setattr(save_artifact, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "mock",
            "mock_enabled": True,
            "max_images_per_request": 2,
        },
    )
    return tool


def test_generate_image_persists_validated_compact_artifact(image_tool, tmp_path):
    result = image_tool.execute(
        {"id": "image-tool-test-agent"},
        {
            "prompt": "A mountain at sunrise",
            "size": "512x512",
            "count": 1,
            "negative_prompt": "fog",
            "seed": 42,
            "output_format": "png",
            "model": "deterministic-mock-v1",
        },
    )

    assert result["status"] == "success"
    assert result["provider"] == "mock"
    assert result["model"] == "deterministic-mock-v1"
    assert set(result) == {"status", "provider", "model", "artifacts"}
    assert len(result["artifacts"]) == 1
    artifact = result["artifacts"][0]
    assert set(artifact) == {"filename", "mime_type", "size", "width", "height"}
    assert re.fullmatch(r"generated-1-\d{19}-mock-[a-f0-9]+\.png", artifact["filename"])
    assert artifact["mime_type"] == "image/png"
    assert (artifact["width"], artifact["height"]) == (1, 1)
    assert artifact["size"] > 0

    persisted = tmp_path / "shared" / "agents" / "image-tool-test-agent" / "artifacts" / artifact["filename"]
    assert persisted.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_generate_image_passes_negative_prompt_to_the_provider(image_tool):
    base_args = {
        "prompt": "A mountain at sunrise",
        "size": "512x512",
        "count": 1,
        "seed": 42,
        "output_format": "png",
        "model": "deterministic-mock-v1",
    }

    without_negative = image_tool.execute(
        {"id": "image-tool-agent-negative-a"}, dict(base_args)
    )
    with_negative = image_tool.execute(
        {"id": "image-tool-agent-negative-b"},
        {**base_args, "negative_prompt": "fog, haze"},
    )

    assert without_negative["status"] == "success"
    assert with_negative["status"] == "success"
    assert (
        without_negative["artifacts"][0]["filename"]
        != with_negative["artifacts"][0]["filename"]
    )


def test_generate_image_mock_provider_supports_portrait_size(image_tool):
    result = image_tool.execute(
        {"id": "image-tool-test-agent"},
        {
            "prompt": "A tall lighthouse at night",
            "size": "768x1344",
            "count": 1,
            "output_format": "png",
            "model": "deterministic-mock-v1",
        },
    )

    assert result["status"] == "success"
    assert result["provider"] == "mock"
    assert len(result["artifacts"]) == 1
    assert re.fullmatch(r"generated-1-\d{19}-mock-[a-f0-9]+\.png", result["artifacts"][0]["filename"])
    assert result["artifacts"][0]["mime_type"] == "image/png"


def test_generate_image_persists_repeated_provider_filenames(image_tool, tmp_path):
    request = {
        "prompt": "A repeating abstract pattern",
        "size": "768x1344",
        "output_format": "png",
        "model": "deterministic-mock-v1",
    }

    first = image_tool.execute({"id": "image-tool-test-agent"}, request)
    second = image_tool.execute({"id": "image-tool-test-agent"}, request)

    assert first["status"] == second["status"] == "success"
    first_filename = first["artifacts"][0]["filename"]
    second_filename = second["artifacts"][0]["filename"]
    assert first_filename != second_filename
    assert re.fullmatch(r"generated-1-\d{19}-mock-[a-f0-9]+\.png", first_filename)
    assert re.fullmatch(r"generated-1-\d{19}-mock-[a-f0-9]+\.png", second_filename)

    artifact_dir = tmp_path / "shared" / "agents" / "image-tool-test-agent" / "artifacts"
    assert (artifact_dir / first_filename).is_file()
    assert (artifact_dir / second_filename).is_file()


def test_generate_image_uses_no_implicit_provider_fallback(image_tool, monkeypatch):
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "",
            "mock_enabled": True,
            "max_images_per_request": 1,
        },
    )

    result = image_tool.execute({"id": "image-tool-test-agent"}, {"prompt": "A flower"})

    assert result == {
        "status": "error",
        "error": {
            "code": "provider_configuration",
            "message": "No image provider is selected. Configure a default provider or select one explicitly.",
        },
    }


def test_generate_image_enforces_provider_enablement_and_capabilities(image_tool, monkeypatch):
    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "mock",
            "mock_enabled": False,
            "max_images_per_request": 1,
        },
    )
    denied = image_tool.execute({"id": "image-tool-test-agent"}, {"prompt": "A flower"})
    assert denied["error"]["code"] == "provider_disabled"

    monkeypatch.setattr(
        "backend.skills_manager.skills_manager.get_skill_config",
        lambda _skill_id: {
            "default_provider": "mock",
            "mock_enabled": True,
            "max_images_per_request": 1,
        },
    )
    invalid_size = image_tool.execute(
        {"id": "image-tool-test-agent"}, {"prompt": "A flower", "size": "640x480"}
    )
    assert invalid_size["error"]["code"] == "invalid_request"
    assert "size" in invalid_size["error"]["message"].lower()


@pytest.fixture
def banner_photos(tmp_path, monkeypatch):
    from PIL import Image
    photos = {}
    for num, color in [(101, 'red'), (102, 'blue')]:
        path = tmp_path / f'{num}.jpg'
        Image.new('RGB', (64, 96), color).save(path)
        photos[num] = dict(agent_id='banner', session_id='group', file_path=str(path), mime_type='image/jpeg')
    monkeypatch.setattr('models.db.db.get_attachment', photos.get)
    return photos


def test_original_photo_banner(image_tool, banner_photos, tmp_path, monkeypatch):
    from PIL import Image, ImageOps
    monkeypatch.setattr(image_tool.provider_registry, 'generate', lambda *a, **k: pytest.fail('external call'))
    args = dict(original_attachment_id=102, prompt='Selamat Hari Sains',
                organization='DEMO', size='1080x1350')
    result = image_tool.execute(dict(id='banner', session_id='group'), args)
    assert result['provider'] == 'local-layout'
    artifact = result['artifacts'][0]
    file = tmp_path / 'shared' / 'agents' / 'banner' / 'artifacts' / artifact['filename']
    with Image.open(file) as output, Image.open(banner_photos[102]['file_path']) as photo:
        assert output.size == (1080, 1350)
        region = output.crop(artifact['photo_box'])
        expected = ImageOps.contain(photo.convert('RGBA'), region.size, method=Image.Resampling.LANCZOS)
        assert region.tobytes() == expected.convert('RGB').tobytes()
        colors = output.crop((0, 100, 1080, 606)).getcolors(100000)
        assert {color for n, color in colors} >= {(255, 255, 240), (241, 202, 121)}


@pytest.mark.parametrize('problem', ['session', 'agent', 'corrupt', 'mime', 'oversize', 'invalid_id', 'missing'])
def test_reject_invalid_photo(image_tool, banner_photos, problem):
    row = banner_photos[102]
    if problem == 'session':
        row['session_id'] = 'other'
    if problem == 'agent':
        row['agent_id'] = 'other'
    if problem == 'corrupt':
        Path(row['file_path']).write_bytes(b'not jpeg')
    if problem == 'mime':
        row['mime_type'] = 'image/png'
    if problem == 'oversize':
        Path(row['file_path']).write_bytes(b'x' * 5242881)
    photo = {'invalid_id': True, 'missing': 9}.get(problem, 102)
    result = image_tool.execute(dict(id='banner', session_id='group'),
                                dict(original_attachment_id=photo, prompt='Greeting', organization='Org'))
    assert result['error']['code'] == 'invalid_request'


def test_no_silent_reference_fallback(image_tool, banner_photos):
    result = image_tool.execute(dict(id='banner', session_id='group'),
                                dict(reference_image_ids=[102], prompt='Draw'))
    assert result['error']['code'] == 'invalid_request'


@pytest.mark.parametrize('model', ['gemini-2.5-flash-image', 'gemini-3.1-flash-image'])
def test_gemini_reference_payload(image_tool, banner_photos, monkeypatch, model):
    import base64
    monkeypatch.setattr('backend.skills_manager.skills_manager.get_skill_config',
                        lambda _: dict(default_provider='google-gemini', google_gemini_enabled=True,
                                       google_gemini_api_key='fake'))
    provider = image_tool.provider_registry.get('google-gemini')
    sent = []
    class Client:
        def json(self, method, path, payload=None, **kwargs):
            parts = payload['contents'][0]['parts']
            sent.extend(parts)
            return {'candidates': [{'content': {'parts': parts[1:2]}}]}
    monkeypatch.setattr(provider, '_client', lambda _: Client())
    result = image_tool.execute(dict(id='banner', session_id='group'),
                                dict(reference_image_ids=[102, 101], prompt='Draw', model=model))
    assert result['status'] == 'success', result
    assert sent[0] == {'text': 'Draw'}
    for part, num in zip(sent[1:], (102, 101), strict=True):
        assert part['inlineData']['mimeType'] == 'image/jpeg'
        assert base64.b64decode(part['inlineData']['data']) == Path(banner_photos[num]['file_path']).read_bytes()


def test_banner_delivery_through_self_artifacts(image_tool, banner_photos, tmp_path, monkeypatch):
    from backend.agent_runtime import agent_runtime
    from backend.agent_runtime.turn_completion import TurnCompletion
    from backend.tools import send_file
    from PIL import Image

    monkeypatch.setattr('backend.tools.lib.simulation_scope._SHARED_AGENTS_DIR',
                        str(tmp_path / 'shared' / 'agents'))
    sent = []

    def deliver(session, path, caption, mime):
        with Image.open(path) as banner:
            banner.load()
            sent.append((session, banner.format, banner.size))
        return True

    monkeypatch.setattr(agent_runtime, 'send_file_as_bot', deliver)
    agent = dict(id='banner', session_id='group', sandbox_enabled=True)
    guard = TurnCompletion([dict(role='user', content='Buat banner selamat dari DEMO pakai foto ini '
                                                      '[Attached: photo.jpg (image/jpeg) id=102]')])
    args = dict(original_attachment_id=102, prompt='Selamat Hari Sains',
                organization='DEMO', size='1080x1350')
    assert not guard.block('generate_image', args)
    result = image_tool.execute(agent, args)
    guard.observe('generate_image', args, result)
    assert guard.artifact, result
    delivery = dict(file_path=guard.artifact)
    assert not guard.block('send_file', delivery)
    receipt = send_file.execute(agent, delivery)
    guard.observe('send_file', delivery, receipt)
    assert guard.sent, receipt
    assert guard.block('send_file', delivery)
    assert sent == [('group', 'PNG', (1080, 1350))]
