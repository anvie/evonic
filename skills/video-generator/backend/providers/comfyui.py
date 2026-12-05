"""Approved local ComfyUI video provider.

ComfyUI exposes a queue-based API rather than a fixed text-to-video schema, so
this adapter intentionally accepts **no** agent input beyond the provider-neutral
prompt, negative prompt, seed, size, fps and frame fields.  The graph it submits
is an administrator-approved workflow template that lives on the Evonic host; the
adapter only fills in those neutral values where the template exposes them.

Security posture:

* The endpoint is validated by :func:`configured_endpoint` with ``local=True``,
  which permits a private/HTTP administrator endpoint before any request is sent.
* Every outbound call goes through :class:`BoundedHttpClient`, so responses are
  size-capped, redirects are refused, and paths cannot escape the approved base
  URL.
* Credentials are read from administrator-only configuration and are never
  logged or echoed in error messages.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import re
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode

from .base import (
    ProviderConfigField,
    ReferenceImage,
    SafeErrorCode,
    VideoArtifact,
    VideoGenerationError,
    VideoGenerationRequest,
    VideoGenerationResult,
    VideoProvider,
    VideoProviderCapabilities,
)
from .network import BoundedHttpClient, configured_endpoint

# Each HTTP round-trip is deliberately short; the administrator-configured
# ``comfyui_timeout_seconds`` instead bounds the overall asynchronous job, which
# lets a slow video render exceed the shared per-request timeout without ever
# holding a single socket open that long.
_REQUEST_TIMEOUT_SECONDS = 120
_DEFAULT_JOB_TIMEOUT_SECONDS = 900
_MAX_JOB_TIMEOUT_SECONDS = 3_600
_DEFAULT_POLL_INTERVAL_SECONDS = 3.0
_MIN_POLL_INTERVAL_SECONDS = 1.0
_MAX_POLL_INTERVAL_SECONDS = 15.0
_MAX_FRAME_COUNT = 10_000
_MAX_DEFAULT_OUTPUT_MEGABYTES = 200
_MAX_OUTPUT_MEGABYTES = 512

_DEFAULT_WORKFLOW_TEMPLATE = "Anim-H3"
_WORKFLOW_DIRECTORY = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "workflows"
)
# Workflow template names are administrator-supplied, so restrict them to a safe
# filename shape before they are resolved to a path on disk.  Administrators
# commonly name templates with spaces, so internal spaces are allowed; path
# separators, parent-directory segments, and leading dots are not.
_TEMPLATE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_EXTENSION_BY_MIME = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_MIME_BY_EXTENSION = {extension: mime for mime, extension in _EXTENSION_BY_MIME.items()}
_VIDEO_EXTENSIONS = frozenset(_MIME_BY_EXTENSION)

# Still images may be uploaded into ComfyUI's ``input`` directory so a workflow
# node such as ``LoadImage`` can consume them as reference conditioning.
_REFERENCE_EXTENSION_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
# ComfyUI caps the image upload response at a small JSON document; the bound
# here only guards against a misbehaving or hostile server.
_MAX_UPLOAD_RESPONSE_BYTES = 1024 * 1024
# Reference slot keys exposed by the MiniMax H3 reference-to-video node, e.g.
# ``ref_images.ref_image_0``.
_REFERENCE_SLOT = re.compile(r"^ref_images\.ref_image_(\d+)$")

# Node seeds are typically 64-bit; keeping requests well inside that range keeps
# the workflow JSON round-trippable through ComfyUI's JSON API.
_MAX_SEED = 2 ** 53

# ComfyUI history output nodes put produced files under one of these keys.
# ``gifs`` is used by VideoHelperSuite's VHS_VideoCombine, while newer core
# video nodes (SaveVideo/SaveAnimatedWEBP) commonly reuse ``images``.
_OUTPUT_KEYS = ("videos", "video", "gifs", "images")

# Frame-count and frame-rate input names used across common ComfyUI video nodes.
_FRAME_INPUT_KEYS = (
    "length",
    "frame_count",
    "num_frames",
    "video_frames",
    "frame_num",
    "frames",
    "video_length",
    "num_video_frames",
)
_FPS_INPUT_KEYS = (
    "frame_rate",
    "fps",
    "frame_rate_value",
    "fps_value",
    "frame_rate_float",
)
_SEED_INPUT_KEYS = ("seed", "noise_seed")


class ComfyUiVideoProvider(VideoProvider):
    """Local ComfyUI provider driven by an approved video workflow template."""

    id = "comfyui"
    display_name = "ComfyUI"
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
            "1920x1080",
            "1080x1920",
        ),
        max_videos_per_request=2,
        supported_output_formats=("mp4", "webm", "mov", "mkv", "gif", "webp"),
        supports_negative_prompt=True,
        supports_seed=True,
        supports_fps=True,
        supports_frame_count=True,
        supports_duration=True,
        supports_reference_images=True,
        allows_custom_sizes=True,
    )
    config_fields: Sequence[ProviderConfigField] = (
        ProviderConfigField(
            name="comfyui_endpoint",
            label="ComfyUI Endpoint",
            required=True,
            description="Base URL for the approved local ComfyUI API.",
        ),
        ProviderConfigField(
            name="comfyui_workflow_template",
            label="ComfyUI Workflow Template",
            required=True,
            default=_DEFAULT_WORKFLOW_TEMPLATE,
            description="Name of the administrator-approved video workflow template (a JSON file under this provider's workflows directory).",
        ),
        ProviderConfigField(
            name="comfyui_timeout_seconds",
            label="ComfyUI Job Timeout (seconds)",
            type="number",
            default=_DEFAULT_JOB_TIMEOUT_SECONDS,
            description="Maximum time to wait for a ComfyUI video job to finish, from 1 through 3600 seconds.",
        ),
        ProviderConfigField(
            name="comfyui_polling_interval_seconds",
            label="ComfyUI Polling Interval (seconds)",
            type="number",
            default=_DEFAULT_POLL_INTERVAL_SECONDS,
            description="Interval used to check asynchronous ComfyUI jobs, from 1 through 15 seconds.",
        ),
        ProviderConfigField(
            name="comfyui_api_key",
            label="ComfyUI API Key",
            type="secret",
            secret=True,
            description="Optional credential for ComfyUI deployments that require API authentication.",
        ),
    )

    # -- configuration --------------------------------------------------

    def _client(self, config: Mapping[str, Any]) -> BoundedHttpClient:
        """Build the bounded client from administrator-only configuration."""
        settings = dict(config)
        # ``configured_endpoint`` reads ``<prefix>_timeout_seconds`` as the
        # per-request timeout; present a bounded value so the administrator can
        # still configure a long job timeout without exceeding the HTTP cap.
        settings["comfyui_timeout_seconds"] = _REQUEST_TIMEOUT_SECONDS
        return BoundedHttpClient(configured_endpoint(settings, "comfyui", local=True))

    @staticmethod
    def _headers(config: Mapping[str, Any]) -> Mapping[str, str]:
        """Return fixed authentication headers, or none when unconfigured."""
        credential = config.get("comfyui_api_key")
        if isinstance(credential, str) and credential.strip():
            return {"Authorization": f"Bearer {credential.strip()}"}
        return {}

    @staticmethod
    def _job_timeout(config: Mapping[str, Any]) -> int:
        try:
            value = int(
                config.get("comfyui_timeout_seconds", _DEFAULT_JOB_TIMEOUT_SECONDS)
            )
        except (TypeError, ValueError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI job timeout must be an integer.",
            ) from exc
        if not 1 <= value <= _MAX_JOB_TIMEOUT_SECONDS:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI job timeout is outside the permitted range.",
            )
        return value

    @staticmethod
    def _poll_interval(config: Mapping[str, Any]) -> float:
        try:
            value = float(
                config.get(
                    "comfyui_polling_interval_seconds",
                    _DEFAULT_POLL_INTERVAL_SECONDS,
                )
            )
        except (TypeError, ValueError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI polling interval must be a number.",
            ) from exc
        if not _MIN_POLL_INTERVAL_SECONDS <= value <= _MAX_POLL_INTERVAL_SECONDS:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI polling interval is outside the permitted range.",
            )
        return value

    @staticmethod
    def _max_output_bytes(config: Mapping[str, Any]) -> int:
        try:
            megabytes = int(
                config.get("max_output_megabytes", _MAX_DEFAULT_OUTPUT_MEGABYTES)
            )
        except (TypeError, ValueError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The maximum output size must be an integer.",
            ) from exc
        if not 1 <= megabytes <= _MAX_OUTPUT_MEGABYTES:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The maximum output size is outside the permitted range.",
            )
        return megabytes * 1024 * 1024

    # -- workflow loading ----------------------------------------------

    @staticmethod
    def _workflow_directory() -> str:
        """Directory holding administrator-approved workflow templates."""
        return _WORKFLOW_DIRECTORY

    @classmethod
    def _load_workflow(cls, config: Mapping[str, Any]) -> Dict[str, Any]:
        """Load and validate the approved workflow template for this deployment."""
        template = config.get("comfyui_workflow_template")
        if template is None:
            template = _DEFAULT_WORKFLOW_TEMPLATE
        if not isinstance(template, str) or not template.strip():
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "No ComfyUI video workflow template is configured.",
            )
        name = template.strip()
        if not _TEMPLATE_NAME.fullmatch(name) or ".." in name:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI workflow template name is invalid.",
            )
        filename = name if name.endswith(".json") else f"{name}.json"

        directory = os.path.realpath(cls._workflow_directory())
        path = os.path.realpath(os.path.join(directory, filename))
        # Defense in depth: the sanitized name must still resolve inside the
        # template directory before anything is read from disk.
        if os.path.dirname(path) != directory:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI workflow template name is invalid.",
            )
        try:
            with open(path, encoding="utf-8") as handle:
                workflow = json.load(handle)
        except FileNotFoundError as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The configured ComfyUI workflow template is not available.",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The configured ComfyUI workflow template could not be read.",
            ) from exc
        if not isinstance(workflow, dict) or not workflow:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The configured ComfyUI workflow template is not a valid workflow.",
            )
        return workflow

    # -- workflow preparation ------------------------------------------

    @classmethod
    def _prepare_workflow(
        cls,
        workflow: Mapping[str, Any],
        request: VideoGenerationRequest,
        seed: int,
        reference_names: Sequence[str] = (),
    ) -> Tuple[Dict[str, Any], List[str]]:
        """Return an isolated workflow copy tuned for a single submission."""
        prepared = copy.deepcopy(dict(workflow))
        warnings: List[str] = []
        cls._apply_known_quirks(prepared)
        warnings.extend(cls._apply_reference_images(prepared, reference_names))

        prompt_inputs, prompt_key = cls._prompt_inputs(prepared)
        prompt_inputs[prompt_key] = request.prompt

        if request.negative_prompt:
            negative_target = cls._negative_prompt_inputs(prepared)
            if negative_target is None:
                warnings.append(
                    "The workflow has no discoverable negative prompt input; "
                    "the requested negative prompt was not applied."
                )
            else:
                negative_inputs, negative_key = negative_target
                if negative_inputs is prompt_inputs:
                    warnings.append(
                        "The workflow routes the negative prompt to the same "
                        "input as the positive prompt; the requested negative "
                        "prompt was not applied."
                    )
                else:
                    negative_inputs[negative_key] = request.negative_prompt

        seed_inputs, seed_key = cls._seed_inputs(
            prepared, required=request.seed is not None
        )
        if seed_inputs is not None:
            seed_inputs[seed_key] = seed

        if request.size:
            latent_inputs = cls._latent_inputs(prepared)
            if latent_inputs is not None:
                width, height = cls._dimensions(request.size)
                latent_inputs["width"] = width
                latent_inputs["height"] = height
            else:
                warnings.append(
                    "The workflow has no discoverable width/height input; its own dimensions were used."
                )

        fps_inputs = cls._fps_inputs(prepared)
        fps_value = request.fps
        if request.fps is not None and fps_inputs is not None:
            fps_inputs[next(iter(cls._fps_keys(fps_inputs)))] = float(request.fps)
        elif request.fps is not None:
            warnings.append(
                "The workflow has no discoverable frame-rate input; the requested fps was not applied."
            )

        frame_count = cls._requested_frame_count(prepared, request, fps_value)
        if frame_count is not None:
            frame_inputs = cls._frame_inputs(prepared)
            duration_inputs = cls._duration_inputs(prepared)
            if frame_inputs is not None:
                frame_inputs[cls._frame_key(frame_inputs)] = int(frame_count)
            elif duration_inputs is not None:
                duration_seconds = cls._requested_duration_seconds(
                    prepared, request, frame_count, fps_value
                )
                if duration_seconds is None:
                    warnings.append(
                        "The workflow exposes only a duration input and no frame rate; "
                        "the requested length was not applied."
                    )
                else:
                    duration_inputs["value"] = float(duration_seconds)
            else:
                warnings.append(
                    "The workflow has no discoverable frame-count or duration input; "
                    "the requested length was not applied."
                )
        return prepared, warnings

    @staticmethod
    def _dimensions(size: str) -> Tuple[int, int]:
        width, _, height = str(size).partition("x")
        try:
            parsed = int(width), int(height)
        except ValueError as exc:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The ComfyUI workflow requires a valid video size.",
            ) from exc
        if parsed[0] < 16 or parsed[1] < 16:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Video dimensions must be at least 16 pixels.",
            )
        return parsed

    @staticmethod
    def _apply_known_quirks(workflow: Dict[str, Any]) -> None:
        """Repair documented ComfyUI quirks before submission.

        Each fix is a no-op unless the exact broken shape is present, so
        unrelated templates are left untouched.
        """
        # SaveImageExtended (common in community workflows) raises
        # ``KeyError: 'workflow'`` when it records metadata through the API, so
        # disable metadata saving on every instance of that node class.
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if (
                isinstance(inputs, dict)
                and "saveimageextended" in class_type
                and "save_metadata" in inputs
            ):
                inputs["save_metadata"] = False

    # -- reference images ------------------------------------------------

    @staticmethod
    def _next_node_id(workflow: Mapping[str, Any]) -> int:
        """Return an unused numeric node id for a node added at runtime."""
        numeric = [int(key) for key in workflow if str(key).isdigit()]
        return (max(numeric) if numeric else 0) + 1

    @classmethod
    def _upload_reference_image(
        cls,
        client: BoundedHttpClient,
        headers: Mapping[str, str],
        image: ReferenceImage,
        index: int,
    ) -> str:
        """Upload one still into ComfyUI's input store and return its usable name.

        ComfyUI workflow nodes can only read files from its own ``input``
        directory, so a reference image has to be uploaded before it can be
        wired into a ``LoadImage`` node.  The stored name is derived from a
        content hash, which keeps repeated runs from filling the directory and
        stops an agent-supplied filename from influencing the server path.
        """
        image.validate()
        extension = _REFERENCE_EXTENSION_BY_MIME.get(image.mime_type.lower())
        if not extension:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Reference images must be PNG, JPEG, or WebP.",
            )
        digest = hashlib.sha256(image.data).hexdigest()[:16]
        filename = f"evonic-ref-{index + 1}-{digest}{extension}"
        boundary = f"----evonic{uuid.uuid4().hex}"
        body = b"".join(
            (
                f"--{boundary}\r\n".encode("ascii"),
                (
                    'Content-Disposition: form-data; name="image"; '
                    f'filename="{filename}"\r\n'
                ).encode("ascii"),
                f"Content-Type: {image.mime_type.lower()}\r\n\r\n".encode("ascii"),
                image.data,
                b"\r\n",
                f"--{boundary}\r\n".encode("ascii"),
                b'Content-Disposition: form-data; name="type"\r\n\r\ninput\r\n',
                f"--{boundary}\r\n".encode("ascii"),
                b'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n',
                f"--{boundary}--\r\n".encode("ascii"),
            )
        )
        request_headers = {
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        request_headers.update(dict(headers))
        raw, _ = client.request(
            "POST",
            "/upload/image",
            body=body,
            headers=request_headers,
            max_bytes=_MAX_UPLOAD_RESPONSE_BYTES,
        )
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.GENERATION_FAILED,
                "ComfyUI returned an invalid response to the image upload.",
            ) from exc
        name = payload.get("name") if isinstance(payload, Mapping) else None
        subfolder = payload.get("subfolder") if isinstance(payload, Mapping) else None
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or "\\" in name
            or ".." in name
        ):
            raise VideoGenerationError(
                SafeErrorCode.GENERATION_FAILED,
                "ComfyUI did not accept the reference image upload.",
            )
        if isinstance(subfolder, str) and subfolder.strip():
            return f"{subfolder.strip().strip('/')}/{name}"
        return name

    @staticmethod
    def _load_image_node(workflow: Mapping[str, Any], node_id: Any) -> Optional[Dict[str, Any]]:
        """Return the referenced node when it is a writable ``LoadImage``."""
        target = workflow.get(str(node_id))
        if isinstance(target, Mapping) and str(target.get("class_type")) == "LoadImage":
            return target
        return None

    @classmethod
    def _apply_reference_images(
        cls, workflow: Dict[str, Any], names: Sequence[str]
    ) -> List[str]:
        """Wire uploaded images into the graph's conditioning node.

        Uploaded images are appended *after* the reference slots the template
        already wired, so an administrator-provided character reference keeps
        its ``<Picture 1>`` tag and agent images start at ``<Picture 2>``.
        """
        if not names:
            return []
        warnings: List[str] = []

        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            if "referencetovideo" not in str(node.get("class_type") or "").lower():
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                break
            slots: Dict[int, str] = {}
            for key in list(inputs):
                match = _REFERENCE_SLOT.match(str(key))
                if match:
                    slots[int(match.group(1))] = str(key)
            start = max(slots) + 1 if slots else 0
            reusable = {
                index: str(inputs[key][0])
                for index, key in slots.items()
                if isinstance(inputs.get(key), (list, tuple))
                and inputs[key]
                and cls._load_image_node(workflow, inputs[key][0]) is not None
            }
            next_id = cls._next_node_id(workflow)
            for offset, name in enumerate(names):
                index = start + offset
                node_id = reusable.get(index)
                if node_id is None:
                    node_id = str(next_id)
                    next_id += 1
                    workflow[node_id] = {
                        "class_type": "LoadImage",
                        "inputs": {"image": name},
                        "_meta": {"title": f"<Picture {index + 1}>"},
                    }
                else:
                    workflow[node_id]["inputs"]["image"] = name
                inputs[f"ref_images.ref_image_{index}"] = [node_id, 0]
            return warnings

        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            class_type = str(node.get("class_type") or "").lower()
            if "imagetovideo" not in class_type:
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue
            # ``first_frame`` is optional, so a saved graph may omit the key
            # entirely; the MiniMax H3 node still accepts it.
            if "first_frame" not in inputs and class_type != "minimaxh3imagetovideo":
                continue
            link = inputs.get("first_frame")
            node_id = None
            if isinstance(link, (list, tuple)) and link:
                if cls._load_image_node(workflow, link[0]) is not None:
                    node_id = str(link[0])
            if node_id is None:
                node_id = str(cls._next_node_id(workflow))
                workflow[node_id] = {
                    "class_type": "LoadImage",
                    "inputs": {"image": names[0]},
                    "_meta": {"title": "<Picture 1>"},
                }
            else:
                workflow[node_id]["inputs"]["image"] = names[0]
            inputs["first_frame"] = [node_id, 0]
            if len(names) > 1:
                warnings.append(
                    "This workflow conditions on a single first frame; only the "
                    "first reference image was used."
                )
            return warnings

        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST,
            "The configured ComfyUI workflow cannot accept reference images.",
        )

    @staticmethod
    def _conditioning_text_target(
        workflow: Mapping[str, Any], reference: Any, *, max_hops: int = 5
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """Follow a conditioning link to a node holding a literal text value."""
        if not isinstance(reference, (list, tuple)) or not reference:
            return None
        node_id = str(reference[0])
        seen = set()
        for _ in range(max_hops):
            if node_id in seen:
                return None
            seen.add(node_id)
            node = workflow.get(node_id)
            if not isinstance(node, Mapping):
                return None
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                return None
            if isinstance(inputs.get("text"), str):
                return inputs, "text"
            if isinstance(inputs.get("value"), str):
                return inputs, "value"
            # Some graphs route the literal through a primitive linked from
            # ``text`` or ``value`` rather than holding it directly.
            link = inputs.get("text")
            if not isinstance(link, (list, tuple)):
                link = inputs.get("value")
            if not isinstance(link, (list, tuple)) or not link:
                return None
            node_id = str(link[0])
        return None

    @classmethod
    def _negative_prompt_inputs(
        cls, workflow: Mapping[str, Any]
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """Locate the node that receives a negative prompt, if the graph has one."""
        # Follow the first sampler's negative conditioning edge.
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if "sampler" not in class_type or not isinstance(inputs, Mapping):
                continue
            target = cls._conditioning_text_target(workflow, inputs.get("negative"))
            if target is not None:
                return target
        # Fall back to a text-encoding node explicitly titled "negative".
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if not isinstance(inputs, dict) or not isinstance(inputs.get("text"), str):
                continue
            if (
                "encode" not in class_type
                and "text" not in class_type
                and "prompt" not in class_type
            ):
                continue
            meta = node.get("_meta")
            title = (
                str(meta.get("title") or "").lower()
                if isinstance(meta, Mapping)
                else ""
            )
            if "negative" in title:
                return inputs, "text"
        # Some templates feed the negative prompt through a string primitive.
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if not isinstance(inputs, dict) or "string" not in class_type:
                continue
            if isinstance(inputs.get("value"), str):
                key = "value"
            elif isinstance(inputs.get("text"), str):
                key = "text"
            else:
                continue
            meta = node.get("_meta")
            title = (
                str(meta.get("title") or "").lower()
                if isinstance(meta, Mapping)
                else ""
            )
            if "negative" in title:
                return inputs, key
        return None

    @staticmethod
    def _prompt_inputs(workflow: Mapping[str, Any]) -> Tuple[Dict[str, Any], str]:
        """Locate the node and input key that receive the user prompt."""
        # Follow the first sampler's positive conditioning edge.
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if "sampler" not in class_type or not isinstance(inputs, Mapping):
                continue
            reference = inputs.get("positive")
            if isinstance(reference, (list, tuple)) and reference:
                target = workflow.get(str(reference[0]))
                target_inputs = target.get("inputs") if isinstance(target, Mapping) else None
                if isinstance(target_inputs, dict) and isinstance(
                    target_inputs.get("text"), str
                ):
                    return target_inputs, "text"
        # Fall back to the first text-encoding node carrying a literal prompt.
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if (
                isinstance(inputs, dict)
                and isinstance(inputs.get("text"), str)
                and (
                    "encode" in class_type
                    or "text" in class_type
                    or "prompt" in class_type
                )
            ):
                return inputs, "text"
        # Some templates feed the positive prompt through a string primitive,
        # so the encoder text is a link rather than a literal.
        return ComfyUiVideoProvider._user_prompt_primitive(workflow)

    @staticmethod
    def _user_prompt_primitive(
        workflow: Mapping[str, Any],
    ) -> Tuple[Dict[str, Any], str]:
        """Locate a writable user-prompt string primitive.

        Only a node titled as the user prompt (or an unambiguous single string
        node) is selected, so a system-prompt primitive is never overwritten.
        """
        candidates: List[Tuple[Dict[str, Any], str, str]] = []
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if not isinstance(inputs, dict) or "string" not in class_type:
                continue
            if isinstance(inputs.get("value"), str):
                key = "value"
            elif isinstance(inputs.get("text"), str):
                key = "text"
            else:
                continue
            meta = node.get("_meta")
            title = (
                str(meta.get("title") or "").lower()
                if isinstance(meta, Mapping)
                else ""
            )
            candidates.append((inputs, key, title))
        for inputs, key, title in candidates:
            if "user prompt" in title or "user" in title:
                return inputs, key
        if len(candidates) == 1:
            return candidates[0][0], candidates[0][1]
        raise VideoGenerationError(
            SafeErrorCode.PROVIDER_CONFIGURATION,
            "The configured ComfyUI workflow has no prompt input to fill.",
        )

    @staticmethod
    def _seed_key(inputs: Mapping[str, Any]) -> str:
        for key in _SEED_INPUT_KEYS:
            if key in inputs:
                return key
        return ""

    @classmethod
    def _seed_inputs(
        cls, workflow: Mapping[str, Any], *, required: bool
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """Locate the node and key that receive the deterministic seed."""
        candidates: List[Tuple[Dict[str, Any], str]] = []
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue
            key = cls._seed_key(inputs)
            if not key:
                continue
            class_type = str(node.get("class_type") or "").lower()
            if any(
                marker in class_type
                for marker in ("ksampler", "sampler", "seed", "noise")
            ):
                return inputs, key
            candidates.append((inputs, key))
        if candidates:
            return candidates[0]
        if required:
            raise VideoGenerationError(
                SafeErrorCode.PROVIDER_CONFIGURATION,
                "The configured ComfyUI workflow cannot accept a seed.",
            )
        return None, "seed"

    @staticmethod
    def _latent_inputs(workflow: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Locate a latent/video node exposing ``width``/``height``, if any."""
        candidates = []
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if isinstance(inputs, dict) and "width" in inputs and "height" in inputs:
                candidates.append((class_type, inputs))
        for class_type, inputs in candidates:
            if "latent" in class_type or "empty" in class_type or "video" in class_type:
                return inputs
        return candidates[0][1] if candidates else None

    @staticmethod
    def _fps_keys(inputs: Mapping[str, Any]) -> List[str]:
        return [
            key
            for key in _FPS_INPUT_KEYS
            if key in inputs
            and isinstance(inputs[key], (int, float))
            and not isinstance(inputs[key], bool)
        ]

    @classmethod
    def _fps_inputs(cls, workflow: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Locate a node exposing a numeric frame-rate input, if any."""
        candidates = []
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if isinstance(inputs, dict) and cls._fps_keys(inputs):
                candidates.append((class_type, inputs))
        for class_type, inputs in candidates:
            if any(
                marker in class_type
                for marker in ("video", "combine", "create", "rate", "fps", "sampler")
            ):
                return inputs
        return candidates[0][1] if candidates else None

    @staticmethod
    def _frame_key(inputs: Mapping[str, Any]) -> str:
        for key in _FRAME_INPUT_KEYS:
            if key in inputs:
                return key
        raise VideoGenerationError(
            SafeErrorCode.PROVIDER_CONFIGURATION,
            "The configured ComfyUI workflow cannot accept a frame count.",
        )

    @classmethod
    def _frame_inputs(cls, workflow: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Locate a node exposing an integer frame/length input, if any."""
        candidates = []
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            class_type = str(node.get("class_type") or "").lower()
            if not isinstance(inputs, dict):
                continue
            for key in _FRAME_INPUT_KEYS:
                value = inputs.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    candidates.append((class_type, inputs))
                    break
        for class_type, inputs in candidates:
            if any(
                marker in class_type
                for marker in ("video", "latent", "sampler", "length", "frame")
            ):
                return inputs
        return candidates[0][1] if candidates else None

    @staticmethod
    def _duration_inputs(workflow: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Locate an administrator-titled duration knob expressed in seconds.

        Some video templates (for example MiniMax H3 graphs) drive their frame
        length through a float primitive titled ``Float (Duration)`` rather than
        a literal ``length`` integer.  Only a node whose title explicitly names a
        duration is selected, so unrelated float inputs such as CFG or denoise
        are never overwritten.
        """
        for node in workflow.values():
            if not isinstance(node, Mapping):
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue
            meta = node.get("_meta")
            title = (
                str(meta.get("title") or "").lower()
                if isinstance(meta, Mapping)
                else ""
            )
            if "duration" not in title:
                continue
            value = inputs.get("value")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return inputs
            # A titled duration node may itself be a converter (for example
            # ``PrimitiveFloat``) whose value is linked to a numeric primitive.
            seen = set()
            while isinstance(value, (list, tuple)) and value:
                node_id = str(value[0])
                if node_id in seen:
                    break
                seen.add(node_id)
                target = workflow.get(node_id)
                target_inputs = (
                    target.get("inputs") if isinstance(target, Mapping) else None
                )
                if not isinstance(target_inputs, dict):
                    break
                value = target_inputs.get("value")
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return target_inputs
        return None

    @classmethod
    def _requested_duration_seconds(
        cls,
        workflow: Mapping[str, Any],
        request: VideoGenerationRequest,
        frame_count: int,
        requested_fps: Optional[float],
    ) -> Optional[float]:
        """Translate a requested length into seconds for a duration-only knob."""
        if request.duration_seconds is not None:
            return float(request.duration_seconds)
        fps = requested_fps
        if fps is None:
            fps_inputs = cls._fps_inputs(workflow)
            if fps_inputs is not None:
                keys = cls._fps_keys(fps_inputs)
                if keys:
                    fps = float(fps_inputs[keys[0]])
        if fps is None or float(fps) <= 0:
            return None
        return float(frame_count) / float(fps)

    @classmethod
    def _requested_frame_count(
        cls,
        workflow: Mapping[str, Any],
        request: VideoGenerationRequest,
        requested_fps: Optional[float],
    ) -> Optional[int]:
        if request.frame_count is not None:
            if not 1 <= int(request.frame_count) <= _MAX_FRAME_COUNT:
                raise VideoGenerationError(
                    SafeErrorCode.INVALID_REQUEST,
                    "The requested frame count is outside the permitted range.",
                )
            return int(request.frame_count)
        if request.duration_seconds is None:
            return None
        fps = requested_fps
        if fps is None:
            fps_inputs = cls._fps_inputs(workflow)
            if fps_inputs is not None:
                keys = cls._fps_keys(fps_inputs)
                if keys:
                    fps = float(fps_inputs[keys[0]])
        if fps is None or float(fps) <= 0:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "duration_seconds requires an fps value or a workflow frame rate.",
            )
        frame_count = int(round(float(request.duration_seconds) * float(fps)))
        if frame_count < 1:
            frame_count = 1
        if frame_count > _MAX_FRAME_COUNT:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "The requested duration produces too many frames for this workflow.",
            )
        return frame_count

    @staticmethod
    def _seed_for(requested: Optional[int], index: int) -> int:
        """Return a per-video seed, varying it across a multi-video request."""
        if requested is None:
            return random.randrange(0, _MAX_SEED)
        return (int(requested) + index) % _MAX_SEED

    # -- ComfyUI API ----------------------------------------------------

    def _submit(
        self,
        client: BoundedHttpClient,
        workflow: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> str:
        """Queue the prepared workflow and return its prompt identifier."""
        response = client.json(
            "POST",
            "/prompt",
            {"prompt": dict(workflow), "client_id": str(uuid.uuid4())},
            headers=headers,
        )
        prompt_id = response.get("prompt_id")
        if not isinstance(prompt_id, str) or not prompt_id:
            raise VideoGenerationError(
                SafeErrorCode.GENERATION_FAILED,
                "ComfyUI did not accept the workflow.",
            )
        return prompt_id

    @staticmethod
    def _await_outputs(
        client: BoundedHttpClient,
        prompt_id: str,
        headers: Mapping[str, str],
        timeout_seconds: int,
        interval_seconds: float,
    ) -> Mapping[str, Any]:
        """Poll ``/history`` until the job yields outputs or the deadline passes."""
        deadline = time.monotonic() + timeout_seconds
        path = f"/history/{prompt_id}"
        while True:
            try:
                history = client.json("GET", path, headers=headers)
            except VideoGenerationError as exc:
                # A transient connection blip should not abort a slow render.
                if exc.code is not SafeErrorCode.PROVIDER_UNAVAILABLE:
                    raise
                history = {}
            entry = history.get(prompt_id) if isinstance(history, Mapping) else None
            if isinstance(entry, Mapping):
                status = entry.get("status")
                if (
                    isinstance(status, Mapping)
                    and str(status.get("status_str") or "").lower() == "error"
                ):
                    raise VideoGenerationError(
                        SafeErrorCode.GENERATION_FAILED,
                        "ComfyUI failed to execute the workflow.",
                    )
                if isinstance(entry.get("outputs"), Mapping):
                    return entry
            if time.monotonic() >= deadline:
                raise VideoGenerationError(
                    SafeErrorCode.PROVIDER_UNAVAILABLE,
                    "ComfyUI did not finish the job within the configured timeout.",
                )
            time.sleep(interval_seconds)

    @staticmethod
    def _output_files(entry: Mapping[str, Any]) -> List[Mapping[str, Any]]:
        """Flatten the history entry's produced file descriptors."""
        outputs = entry.get("outputs")
        files: List[Mapping[str, Any]] = []
        if not isinstance(outputs, Mapping):
            return files
        for node_output in outputs.values():
            if not isinstance(node_output, Mapping):
                continue
            for key in _OUTPUT_KEYS:
                produced = node_output.get(key)
                if isinstance(produced, Mapping):
                    produced = [produced]
                if not isinstance(produced, (list, tuple)):
                    continue
                for item in produced:
                    if (
                        isinstance(item, Mapping)
                        and isinstance(item.get("filename"), str)
                        and item["filename"]
                    ):
                        files.append(item)
        return files

    @staticmethod
    def _is_video_file(item: Mapping[str, Any]) -> bool:
        extension = os.path.splitext(str(item.get("filename") or ""))[1].lower()
        return extension in _VIDEO_EXTENSIONS

    @staticmethod
    def _view_path(item: Mapping[str, Any]) -> str:
        query = urlencode(
            {
                "filename": str(item.get("filename") or ""),
                "subfolder": str(item.get("subfolder") or ""),
                "type": str(item.get("type") or "output"),
            }
        )
        return f"/view?{query}"

    @staticmethod
    def _normalize_mime(value: Any) -> str:
        mime_type = str(value or "").split(";")[0].strip().lower()
        if mime_type in _EXTENSION_BY_MIME:
            return mime_type
        return ""

    @classmethod
    def _artifact(
        cls,
        item: Mapping[str, Any],
        data: bytes,
        content_type: str,
        index: int,
    ) -> VideoArtifact:
        extension = os.path.splitext(str(item.get("filename") or ""))[1].lower()
        mime_type = cls._normalize_mime(content_type)
        if not mime_type:
            mime_type = _MIME_BY_EXTENSION.get(extension, "")
        if not mime_type:
            mime_type = cls._normalize_mime(item.get("format"))
        if not mime_type:
            raise VideoGenerationError(
                SafeErrorCode.ARTIFACT_INVALID,
                "ComfyUI returned an unsupported video type.",
            )
        filename = cls._filename(item.get("filename"), _EXTENSION_BY_MIME[mime_type], index)
        return VideoArtifact(mime_type=mime_type, filename=filename, data=data)

    @staticmethod
    def _filename(raw: Any, extension: str, index: int) -> str:
        candidate = os.path.basename(raw) if isinstance(raw, str) else ""
        if not candidate or not _SAFE_FILENAME.fullmatch(candidate):
            return f"comfyui-video-{index + 1}{extension}"
        if not candidate.lower().endswith(extension):
            candidate = f"{os.path.splitext(candidate)[0]}{extension}"
        return candidate

    # -- public API -----------------------------------------------------

    def generate(
        self, request: VideoGenerationRequest, config: Mapping[str, Any]
    ) -> VideoGenerationResult:
        """Submit one job per requested video and fetch the first video output."""
        client = self._client(config)
        workflow = self._load_workflow(config)
        headers = self._headers(config)
        timeout_seconds = self._job_timeout(config)
        interval_seconds = self._poll_interval(config)
        max_bytes = self._max_output_bytes(config)

        # Reference images are uploaded once and reused by every video in the
        # request; the names are content-hashed so repeats are stable.
        reference_names: List[str] = [
            self._upload_reference_image(client, headers, image, index)
            for index, image in enumerate(request.reference_images)
        ]

        artifacts: List[VideoArtifact] = []
        warnings: List[str] = []
        for index in range(request.count):
            seed = self._seed_for(request.seed, index)
            prepared, request_warnings = self._prepare_workflow(
                workflow, request, seed, reference_names
            )
            for warning in request_warnings:
                if warning not in warnings:
                    warnings.append(warning)
            prompt_id = self._submit(client, prepared, headers)
            entry = self._await_outputs(
                client, prompt_id, headers, timeout_seconds, interval_seconds
            )
            files = self._output_files(entry)
            video = next((item for item in files if self._is_video_file(item)), None)
            if video is None:
                raise VideoGenerationError(
                    SafeErrorCode.GENERATION_FAILED,
                    "ComfyUI completed the job without returning a supported video file.",
                )
            data, content_type = client.request(
                "GET", self._view_path(video), headers=headers, max_bytes=max_bytes
            )
            artifacts.append(self._artifact(video, data, content_type, index))
        return VideoGenerationResult(
            provider_id=self.id,
            artifacts=tuple(artifacts),
            model=request.model or None,
            warnings=tuple(warnings),
        )

    @classmethod
    def configuration_issues(cls, config: Mapping[str, Any]) -> List[str]:
        """Return human-readable labels for configuration that is not usable yet.

        The generic provider schema only checks that required fields are
        non-empty.  A workflow template name can be filled in while the actual
        JSON file is still missing, so expose that state to ``list_providers``.
        """
        template = config.get("comfyui_workflow_template") or _DEFAULT_WORKFLOW_TEMPLATE
        if not isinstance(template, str) or not template.strip():
            return ["ComfyUI Workflow Template"]
        name = template.strip()
        if not _TEMPLATE_NAME.fullmatch(name) or ".." in name:
            return ["ComfyUI Workflow Template"]
        filename = name if name.endswith(".json") else f"{name}.json"
        directory = os.path.realpath(cls._workflow_directory())
        path = os.path.realpath(os.path.join(directory, filename))
        if os.path.dirname(path) != directory or not os.path.isfile(path):
            return ["ComfyUI Workflow Template"]
        return []

    def test_connection(self, config: Mapping[str, Any]) -> None:
        """Verify the endpoint answers without generating a video."""
        self._client(config).json(
            "GET", "/system_stats", headers=self._headers(config)
        )
