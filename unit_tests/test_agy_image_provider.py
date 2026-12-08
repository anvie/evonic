"""Text-to-image through the `agy` CLI."""

import json
import os
import shlex
import subprocess
from unittest.mock import patch

import pytest

from backend.provider import agy_cli, agy_images

CONVERSATION = "11111111-2222-3333-4444-555555555555"
JPEG = b"\xff\xd8\xff\xe0 picture"
REAL_RUN = subprocess.run


class _Inline:
    """Run the cleanup thread at once."""

    def __init__(self, target, daemon=None):
        self.start = target


def _generate(tmp_path, args=None, hook_runs=True, error=None):
    """Fake `agy`: run the installed hook like the CLI would, then report events."""
    seen = {}

    def fake_run(cmd, **kwargs):
        with open(os.path.join(kwargs["cwd"], ".agents", "hooks.json")) as handle:
            hook = json.load(handle)["evonic-gate"]["PreToolUse"][0]["hooks"][0]["command"]
        if hook_runs:
            out = REAL_RUN(shlex.split(hook), capture_output=True, text=True, input=json.dumps(
                {"toolCall": {"name": "generate_image", "args": args or {"Prompt": "x"}}}))
            seen["decision"] = json.loads(out.stdout)["decision"]
        info = {"name": "generate_image"}
        if error or seen.get("decision") == "deny":
            info["error"] = {"message": error or "denied by pre-tool hook"}
        else:
            os.makedirs(tmp_path / CONVERSATION)
            (tmp_path / CONVERSATION / "evonic_1.jpg").write_bytes(JPEG)
        events = [
            {"event": "step_update", "step_update": {
                "state": "ERROR" if "error" in info else "DONE", "tool_info": info}},
            {"event": "result", "result": {"status": "SUCCESS", "conversation_id": CONVERSATION}},
        ]
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(
            cmd, 0, stdout="\n".join(json.dumps(e) for e in events), stderr="")

    with patch.object(agy_cli, "agy_binary", return_value="/usr/bin/agy"), \
         patch.object(agy_cli, "_run_query"), \
         patch.object(agy_cli, "_BRAIN_DIR", str(tmp_path)), \
         patch.object(agy_cli.threading, "Thread", _Inline), \
         patch("backend.provider.agy_images.subprocess.run", side_effect=fake_run):
        return agy_images.generate_image("a red bicycle", "16:9"), seen


def test_returns_the_image_and_removes_the_saved_copy(tmp_path):
    (data, mime_type), seen = _generate(tmp_path)
    assert (data, mime_type) == (JPEG, "image/jpeg")
    assert seen["decision"] == "allow"
    assert "--dangerously-skip-permissions" not in seen["cmd"]
    assert not (tmp_path / CONVERSATION).exists()


def test_reference_images_are_denied(tmp_path):
    with pytest.raises(agy_images.AgyImageError):
        _generate(tmp_path, args={"Prompt": "x", "ImagePaths": ["/etc/photo.png"]})


def test_image_is_discarded_when_the_hook_did_not_run(tmp_path):
    with pytest.raises(agy_images.AgyImageError, match="did not approve"):
        _generate(tmp_path, hook_runs=False)
    assert not (tmp_path / CONVERSATION).exists()


def test_capacity_errors_are_retryable(tmp_path):
    with pytest.raises(agy_images.AgyImageError) as caught:
        _generate(tmp_path, error="HTTP 503: No capacity available")
    assert caught.value.kind == "unavailable"
