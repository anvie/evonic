"""Generate and persist validated video artifacts for the Video Generator skill."""

from __future__ import annotations

from collections import defaultdict, deque
from contextlib import contextmanager
import hashlib
import importlib.util
import ipaddress
import os
import re
import socket
import sys
import threading
import time
from dataclasses import replace
from typing import Any, Iterator, Mapping
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

_MAX_PROMPT_LENGTH = 4_000
_MAX_NEGATIVE_PROMPT_LENGTH = 4_000
_MAX_VIDEOS_PER_REQUEST = 4
# One call may ask for more videos than a provider takes in one request (or than the administrator allows per request):
# the rest is queued and made in batches, one after another, so this only caps how many a single call may line up.
_MAX_VIDEOS_PER_CALL = 8
_MAX_CONCURRENT_REQUESTS = 4
_DEFAULT_QUEUE_WAIT_SECONDS = 3600
_MAX_QUEUE_WAIT_SECONDS = 86_400
_MAX_FRAME_COUNT = 10_000
_MAX_OUTPUT_MEGABYTES = 512
_DEFAULT_OUTPUT_MEGABYTES = 200
_MAX_REFERENCE_IMAGES = 9
_MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024
_RATE_LOCK = threading.Lock()
# Requests that cannot start yet wait here, first come first served per agent, until a slot or the rate window frees up.
_RATE_COND = threading.Condition(_RATE_LOCK)
_WAITERS: dict[str, deque] = defaultdict(deque)
_RATE_BUCKETS: dict[str, deque[tuple[float, int]]] = defaultdict(deque)
_ACTIVE_REQUESTS: dict[str, int] = defaultdict(int)
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REFERENCE_MIME_BY_EXTENSION = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_EXTENSION_BY_MIME_TYPE = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


_PROVIDERS_PACKAGE = "skill_video_generator_providers"
_providers = None
_providers_signature = None


def _providers_directory() -> str:
    """Return this skill's providers package directory."""
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "providers"
    )


def _provider_source_signature(directory: str) -> tuple:
    """Fingerprint provider sources so edits are noticed without a restart."""
    entries = []
    for root, _directories, files in os.walk(directory):
        if "__pycache__" in root:
            continue
        for filename in files:
            if not filename.endswith(".py"):
                continue
            path = os.path.join(root, filename)
            try:
                entries.append(
                    (os.path.relpath(path, directory), os.path.getmtime(path))
                )
            except OSError:
                continue
    return tuple(sorted(entries))


def _import_providers():
    """Import the skill's providers package from disk.

    Evonic loads this file under a synthetic package (for example
    ``skill_tools_video_generator.tools.generate_video``).  Loading the
    providers package explicitly from disk keeps this tool self-contained and
    import-safe.
    """
    directory = _providers_directory()
    spec = importlib.util.spec_from_file_location(
        _PROVIDERS_PACKAGE,
        os.path.join(directory, "__init__.py"),
        submodule_search_locations=[directory],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PROVIDERS_PACKAGE] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_PROVIDERS_PACKAGE, None)
        raise
    return module


def _bind_providers(module) -> None:
    """Re-point this module's provider aliases at a freshly imported package."""
    global SafeErrorCode, ReferenceImage, VideoArtifact
    global VideoGenerationError, VideoGenerationRequest, provider_registry
    SafeErrorCode = module.SafeErrorCode
    ReferenceImage = module.ReferenceImage
    VideoArtifact = module.VideoArtifact
    VideoGenerationError = module.VideoGenerationError
    VideoGenerationRequest = module.VideoGenerationRequest
    provider_registry = module.provider_registry


def _refresh_providers():
    """Re-import the providers package when its sources changed on disk.

    Evonic caches a skill's tool module by file modification time, but a tool
    that pins its own provider package in ``sys.modules`` would otherwise keep
    running stale provider code until the server restarts.  Comparing source
    mtimes here makes provider changes take effect on the next call, matching
    how Evonic already reloads tool modules.
    """
    global _providers, _providers_signature
    signature = _provider_source_signature(_providers_directory())
    if _providers is not None and signature == _providers_signature:
        return _providers
    for name in [
        entry
        for entry in sys.modules
        if entry == _PROVIDERS_PACKAGE or entry.startswith(f"{_PROVIDERS_PACKAGE}.")
    ]:
        del sys.modules[name]
    module = _import_providers()
    _bind_providers(module)
    _providers = module
    _providers_signature = signature
    return module


_refresh_providers()


def _error(code: SafeErrorCode, message: str) -> dict:
    return {"status": "error", "error": {"code": code.value, "message": message}}


def _audit_event(
    agent: Mapping[str, Any],
    outcome: str,
    *,
    provider: str | None = None,
    video_count: int = 0,
) -> None:
    """Emit minimal operational telemetry without prompts, credentials, or URLs."""
    import logging

    logging.getLogger(__name__).info(
        "video_generation outcome=%s agent=%s provider=%s videos=%d",
        outcome,
        _agent_key(agent),
        provider or "none",
        video_count,
    )


def _boolean(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _provider_enabled(provider_id: str | None, config: Mapping[str, Any]) -> bool:
    """Return the selected provider's explicit administrator-controlled state."""
    if not isinstance(provider_id, str) or not provider_id.strip():
        return False
    config_key = f"{provider_id.strip().replace('-', '_')}_enabled"
    return _boolean(config.get(config_key))


def _positive_int(
    value: Any, default: int, field: str, *, maximum: int | None = None
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be an integer."
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be an integer."
        ) from exc
    if parsed < 1:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be at least 1."
        )
    if maximum is not None and parsed > maximum:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} exceeds the permitted limit."
        )
    return parsed


def _setting_int(value: Any, default: int, field: str, *, maximum: int) -> int:
    """An administrator's setting. Above its cap it is held to the cap: a stale or hand-edited value must not make every
    request fail ("max_concurrent_requests exceeds the permitted limit"). What is not a positive integer is still an error."""
    return min(_positive_int(value, default, field), maximum)


def _agent_key(agent: Mapping[str, Any]) -> str:
    """Return an opaque per-agent limiter key without putting prompt data in telemetry."""
    for field in ("id", "agent_id", "name"):
        value = agent.get(field)
        if isinstance(value, (str, int)) and str(value):
            return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]
    return "unknown-agent"


def _repo_root() -> str:
    """Return the Evonic repository root for this skill's tool file."""
    return os.path.abspath(
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".."
        )
    )


def _reference_roots(agent: Mapping[str, Any]) -> list[str]:
    """Directories an agent may read reference images from.

    An agent may only condition a generation on files Evonic itself handed to
    it: its own chat attachments and its own artifact directory.  Everything
    else on the host stays unreadable.
    """
    from backend.tools import save_artifact as artifact_tool
    from backend.tools._workspace import effective_agent_id

    agent_id = effective_agent_id(dict(agent))
    if not agent_id:
        return []
    base_dir = getattr(artifact_tool, "BASE_DIR", None) or _repo_root()
    roots = [os.path.join(base_dir, "data", "attachments", agent_id)]
    try:
        roots.append(
            artifact_tool._artifacts_dir(
                agent_id, artifact_tool._resolve_run_as_user(dict(agent))
            )
        )
    except Exception:
        # The artifact directory is best-effort: attachments remain usable.
        pass
    return roots


def _is_within(path: str, root: str) -> bool:
    """Return whether ``path`` resolves inside ``root``."""
    resolved_root = os.path.realpath(root)
    try:
        return (
            os.path.commonpath([os.path.realpath(path), resolved_root])
            == resolved_root
        )
    except ValueError:
        return False


def _sniff_image_mime(data: bytes) -> str:
    """Return the still-image MIME type implied by the leading bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _resolve_reference_path(entry: str, roots: list[str]) -> str:
    """Resolve an agent-supplied reference path inside its own roots.

    Agents usually know an attachment by the path or filename Evonic showed
    them, which may be a sandbox mount rather than the host path.  A relative
    path is resolved against the repository root, and a bare filename is looked
    up inside the agent's own roots, so both forms land on a host-readable file.
    """
    from backend.tools import save_artifact as artifact_tool

    base_dir = getattr(artifact_tool, "BASE_DIR", None) or _repo_root()
    candidate = os.path.expanduser(entry.strip())
    if not os.path.isabs(candidate):
        candidate = os.path.join(base_dir, candidate)
    resolved = os.path.realpath(candidate)
    if os.path.isfile(resolved):
        return resolved

    # Fall back to a filename lookup inside the agent's own directories only.
    basename = os.path.basename(entry.strip())
    if not basename or basename in {".", ".."}:
        return resolved
    matches = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for directory, _subdirectories, files in os.walk(root):
            if basename in files:
                matches.append(os.path.realpath(os.path.join(directory, basename)))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST,
            "A reference image filename matches more than one file; pass a relative path instead.",
        )
    return resolved


def _reference_images(
    args: Mapping[str, Any], agent: Mapping[str, Any]
) -> tuple[Any, ...]:
    """Load validated reference images from the agent's own file roots."""
    raw = args.get("reference_images")
    if raw is None:
        return ()
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST,
            "reference_images must be a list of file paths.",
        )
    if len(raw) > _MAX_REFERENCE_IMAGES:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST,
            f"At most {_MAX_REFERENCE_IMAGES} reference images are allowed.",
        )
    roots = [root for root in _reference_roots(agent) if root]
    if not roots:
        raise VideoGenerationError(
            SafeErrorCode.PERMISSION_DENIED,
            "Reference images cannot be resolved for this agent.",
        )

    images = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Each reference image must be a file path.",
            )
        path = _resolve_reference_path(entry, roots)
        if not any(_is_within(path, root) for root in roots):
            raise VideoGenerationError(
                SafeErrorCode.PERMISSION_DENIED,
                "Reference images must come from the agent's own attachments "
                "or artifacts.",
            )
        if not os.path.isfile(path):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image path is not a readable file.",
            )
        expected_mime = _REFERENCE_MIME_BY_EXTENSION.get(
            os.path.splitext(path)[1].lower()
        )
        if not expected_mime:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "Reference images must be PNG, JPEG, or WebP.",
            )
        try:
            with open(path, "rb") as handle:
                data = handle.read(_MAX_REFERENCE_IMAGE_BYTES + 1)
        except OSError as exc:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image could not be read.",
            ) from exc
        if len(data) > _MAX_REFERENCE_IMAGE_BYTES:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image exceeds the permitted size.",
            )
        sniffed_mime = _sniff_image_mime(data)
        if sniffed_mime != expected_mime:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "A reference image's content does not match its file type.",
            )
        images.append(
            ReferenceImage(
                filename=os.path.basename(path),
                mime_type=sniffed_mime,
                data=data,
            )
        )
    return tuple(images)


@contextmanager
def _request_budget(
    agent: Mapping[str, Any], config: Mapping[str, Any], video_count: int
) -> Iterator[None]:
    """Apply in-process per-agent request, video, and concurrency limits.

    A request over a limit waits its turn (up to ``queue_wait_seconds``) instead of being refused; it is refused only
    when the limit will not clear in time."""
    key = _agent_key(agent)
    window = _setting_int(
        config.get("rate_limit_window_seconds"), 60, "rate_limit_window_seconds", maximum=3600
    )
    max_requests = _setting_int(
        config.get("requests_per_minute", config.get("max_requests_per_window")),
        4,
        "requests_per_minute",
        maximum=60,
    )
    max_videos = _setting_int(
        config.get("videos_per_day", config.get("max_videos_per_window")),
        10,
        "videos_per_day",
        maximum=10_000,
    )
    max_concurrent = _setting_int(
        config.get("max_concurrent_requests"),
        1,
        "max_concurrent_requests",
        maximum=_MAX_CONCURRENT_REQUESTS,
    )
    queue_wait = _setting_int(
        config.get("queue_wait_seconds"),
        _DEFAULT_QUEUE_WAIT_SECONDS,
        "queue_wait_seconds",
        maximum=_MAX_QUEUE_WAIT_SECONDS,
    )
    deadline = time.monotonic() + queue_wait
    ticket = object()
    with _RATE_COND:
        waiters = _WAITERS[key]
        waiters.append(ticket)
        try:
            while True:
                now = time.monotonic()
                bucket = _RATE_BUCKETS[key]
                while bucket and now - bucket[0][0] >= window:
                    bucket.popleft()
                remaining = deadline - now
                if waiters[0] is not ticket:
                    # an earlier request goes first
                    if remaining <= 0:
                        raise VideoGenerationError(
                            SafeErrorCode.RATE_LIMITED,
                            "Video generation stayed queued too long; retry later.",
                        )
                    _RATE_COND.wait(timeout=remaining)
                    continue
                if video_count > max_videos:
                    raise VideoGenerationError(
                        SafeErrorCode.QUOTA_EXCEEDED,
                        "Video generation quota is smaller than this request; lower the count.",
                    )
                # What stops this request from starting now: a code and message, and how long until it
                # clears (None: when another generation of this agent finishes).
                blocked: tuple[SafeErrorCode, str, float | None] | None = None
                video_total = sum(videos for _, videos in bucket)
                if _ACTIVE_REQUESTS[key] >= max_concurrent:
                    blocked = (
                        SafeErrorCode.RATE_LIMITED,
                        "Too many video generations are already running for this agent.",
                        None,
                    )
                elif len(bucket) >= max_requests:
                    blocked = (
                        SafeErrorCode.RATE_LIMITED,
                        "Video generation request limit exceeded; retry later.",
                        bucket[0][0] + window - now,
                    )
                elif video_total + video_count > max_videos:
                    need, freed, until = video_total + video_count - max_videos, 0, window
                    for stamp, videos in bucket:
                        freed += videos
                        if freed >= need:
                            until = stamp + window - now
                            break
                    blocked = (
                        SafeErrorCode.QUOTA_EXCEEDED,
                        "Video generation quota exceeded; retry later.",
                        until,
                    )
                if blocked is None:
                    _ACTIVE_REQUESTS[key] += 1
                    # Account at admission time so a failed provider call cannot be retried
                    # indefinitely to evade operational rate and cost controls.
                    bucket.append((now, video_count))
                    break
                code, message, clears_in = blocked
                if remaining <= 0 or (clears_in is not None and clears_in > remaining):
                    raise VideoGenerationError(code, message)
                _RATE_COND.wait(
                    timeout=min(remaining, clears_in) if clears_in is not None else remaining
                )
        finally:
            waiters.remove(ticket)
            _RATE_COND.notify_all()
    try:
        yield
    finally:
        with _RATE_COND:
            _ACTIVE_REQUESTS[key] = max(0, _ACTIVE_REQUESTS[key] - 1)
            _RATE_COND.notify_all()


def _optional_text(args: Mapping[str, Any], field: str, max_length: int) -> str | None:
    value = args.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be text."
        )
    value = value.strip()
    if not value:
        return None
    if len(value) > max_length:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} is too long."
        )
    return value


def _optional_number(
    args: Mapping[str, Any], field: str, *, minimum: float, maximum: float
) -> float | None:
    value = args.get(field)
    if value is None:
        return None
    if isinstance(value, bool):
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be a number."
        )
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} must be a number."
        ) from exc
    if not minimum <= parsed <= maximum:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, f"{field} is outside the permitted range."
        )
    return parsed


def _normalize_request(
    args: Mapping[str, Any], configured_limit: int, agent: Mapping[str, Any]
) -> VideoGenerationRequest:
    prompt = _optional_text(args, "prompt", _MAX_PROMPT_LENGTH)
    if not prompt:
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, "A video prompt is required."
        )

    size = _optional_text(args, "size", 32) or _optional_text(
        args, "aspect_ratio", 32
    )
    if size is not None and not re.fullmatch(r"\d{2,5}x\d{2,5}", size):
        raise VideoGenerationError(
            SafeErrorCode.INVALID_REQUEST, "size must use WIDTHxHEIGHT notation."
        )

    # More than one request holds is not refused: execute() queues the rest in batches.
    count = _positive_int(args.get("count"), 1, "count", maximum=_MAX_VIDEOS_PER_CALL)

    seed = args.get("seed")
    if seed is not None:
        if isinstance(seed, bool):
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST, "seed must be an integer."
            )
        try:
            seed = int(seed)
        except (TypeError, ValueError) as exc:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST, "seed must be an integer."
            ) from exc

    frame_count = None
    if args.get("frame_count") is not None:
        frame_count = _positive_int(
            args.get("frame_count"), 1, "frame_count", maximum=_MAX_FRAME_COUNT
        )

    output_format = _optional_text(args, "output_format", 16)
    if output_format is not None:
        output_format = output_format.lower().lstrip(".")
        if output_format not in {"mp4", "webm", "mov", "mkv", "gif", "webp"}:
            raise VideoGenerationError(
                SafeErrorCode.INVALID_REQUEST,
                "output_format must be mp4, webm, mov, mkv, gif, or webp.",
            )

    return VideoGenerationRequest(
        prompt=prompt,
        size=size,
        count=count,
        fps=_optional_number(args, "fps", minimum=1, maximum=120),
        frame_count=frame_count,
        duration_seconds=_optional_number(
            args, "duration_seconds", minimum=0.1, maximum=60
        ),
        negative_prompt=_optional_text(
            args, "negative_prompt", _MAX_NEGATIVE_PROMPT_LENGTH
        ),
        seed=seed,
        model=_optional_text(args, "model", 256),
        output_format=output_format,
        reference_images=_reference_images(args, agent),
    )


def _resolve_provider(args: Mapping[str, Any], config: Mapping[str, Any]):
    explicit = _optional_text(args, "provider", 128)
    default = str(config.get("default_provider") or "").strip() or None
    provider = provider_registry.resolve(explicit, default)
    if not _provider_enabled(provider.id, config):
        raise VideoGenerationError(
            SafeErrorCode.PROVIDER_DISABLED,
            "The selected video provider is not enabled for this skill.",
        )
    return provider


def _configured_max_bytes(config: Mapping[str, Any]) -> int:
    megabytes = _setting_int(
        config.get("max_output_megabytes"),
        _DEFAULT_OUTPUT_MEGABYTES,
        "max_output_megabytes",
        maximum=_MAX_OUTPUT_MEGABYTES,
    )
    return megabytes * 1024 * 1024


def _validated_filename(filename: str, mime_type: str, index: int) -> str:
    if not _SAFE_FILENAME.fullmatch(filename) or ".." in filename:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Provider returned an unsafe video filename.",
        )
    extension = _EXTENSION_BY_MIME_TYPE.get(mime_type)
    if not extension:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Provider returned an unsupported video MIME type.",
        )
    stem, supplied_extension = os.path.splitext(filename)
    if supplied_extension.lower() != extension:
        filename = f"{stem}{extension}"
    # Providers commonly use deterministic filenames. Add a nanosecond Unix
    # timestamp so repeated requests can coexist while retaining the provider
    # filename for human recognition and sortable creation order.
    return f"generated-video-{index + 1}-{time.time_ns()}-{filename}"


def _is_public_https_url(value: str) -> bool:
    """Allow only HTTPS URLs resolving to publicly routable addresses."""
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return False
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(
                parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM
            )
        }
        return bool(addresses) and all(
            not ipaddress.ip_address(address).is_private
            and not ipaddress.ip_address(address).is_loopback
            and not ipaddress.ip_address(address).is_link_local
            and not ipaddress.ip_address(address).is_reserved
            for address in addresses
        )
    except (OSError, ValueError):
        return False


def _download_video(url: str, max_bytes: int) -> bytes:
    """Download a provider video without following redirects or reaching private networks."""
    if not _is_public_https_url(url):
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID, "Provider returned an unsafe video URL."
        )
    opener = build_opener(HTTPRedirectHandler())
    opener.redirect_request = lambda *_args, **_kwargs: None
    try:
        with opener.open(
            Request(url, headers={"Accept": "video/*,image/webp,image/gif"}),
            timeout=30,
        ) as response:
            content_type = response.headers.get_content_type()
            if not (
                content_type.startswith("video/")
                or content_type in {"image/gif", "image/webp"}
            ):
                raise VideoGenerationError(
                    SafeErrorCode.ARTIFACT_INVALID,
                    "Provider URL did not return a video.",
                )
            data = response.read(max_bytes + 1)
    except VideoGenerationError:
        raise
    except Exception as exc:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Provider video URL could not be retrieved.",
        ) from exc
    if len(data) > max_bytes:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Generated video exceeds the maximum artifact size.",
        )
    return data


def _sniff_video_family(data: bytes) -> str:
    """Return a coarse container family from magic bytes, or an empty string."""
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _validate_video_bytes(
    artifact: VideoArtifact, max_bytes: int
) -> tuple[bytes, str]:
    data = (
        artifact.data if artifact.data is not None else _download_video(artifact.url or "", max_bytes)
    )
    if not data:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID, "Provider returned an empty video artifact."
        )
    if len(data) > max_bytes:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Generated video exceeds the maximum artifact size.",
        )
    mime_type = artifact.mime_type.lower()
    family = _sniff_video_family(data)
    if not family:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Provider returned unsafe or unrecognized video data.",
        )
    allowed = {
        "video/mp4": {"video/mp4", "video/quicktime"},
        "video/webm": {"video/webm", "video/x-matroska"},
        "image/gif": {"image/gif"},
        "image/webp": {"image/webp"},
    }[family]
    if mime_type not in allowed:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Generated video MIME type does not match its content.",
        )
    # Keep the container family precise when the provider used a broad type.
    if mime_type != family and mime_type not in {"video/quicktime", "video/x-matroska"}:
        mime_type = family
    return data, mime_type


def _persist_video(agent: Mapping[str, Any], filename: str, data: bytes) -> str:
    from backend.tools.save_artifact import (
        _artifacts_dir,
        _chown_to_run_as,
        _resolve_run_as_user,
    )
    from backend.tools._workspace import effective_agent_id

    agent_id = effective_agent_id(dict(agent))
    if not agent_id:
        raise VideoGenerationError(
            SafeErrorCode.ARTIFACT_INVALID,
            "Agent context has no artifact destination.",
        )
    directory = _artifacts_dir(agent_id, _resolve_run_as_user(dict(agent)))
    filepath = os.path.join(directory, filename)
    with open(filepath, "xb") as artifact_file:
        artifact_file.write(data)
    _chown_to_run_as(filepath, _resolve_run_as_user(dict(agent)))
    return filename


def execute(agent: dict, args: dict) -> dict:
    """Generate videos through one configured provider and return artifact metadata."""
    try:
        from backend.skills_manager import skills_manager

        # Pick up provider fixes made while the server is running.
        _refresh_providers()
        config = skills_manager.get_skill_config("video-generator")
        configured_limit = _setting_int(
            config.get("max_videos_per_request"),
            1,
            "max_videos_per_request",
            maximum=_MAX_VIDEOS_PER_REQUEST,
        )
        request = _normalize_request(args, configured_limit, agent)
        provider = _resolve_provider(args, config)
        max_bytes = _configured_max_bytes(config)
        # A provider request holds at most this many videos (the administrator's limit, or less when the provider
        # takes fewer); a call for more is made in batches, each waiting its turn in the queue.
        batch_limit = max(
            1, min(configured_limit, int(provider.capabilities.max_videos_per_request))
        )
        batches = [
            min(batch_limit, request.count - start)
            for start in range(0, request.count, batch_limit)
        ]

        artifacts: list[dict] = []
        warnings: list[str] = []
        provider_id, model = provider.id, None
        for batch_number, batch_count in enumerate(batches, start=1):
            batch = replace(
                request,
                count=batch_count,
                # the same seed would make the same video again
                seed=None if request.seed is None else request.seed + len(artifacts),
            )
            try:
                with _request_budget(agent, config, batch_count):
                    result = provider_registry.generate(
                        batch, config, provider_id=provider.id
                    )
                    if len(result.artifacts) > batch_count:
                        raise VideoGenerationError(
                            SafeErrorCode.ARTIFACT_INVALID,
                            "Provider returned more videos than requested.",
                        )
                    made = []
                    for artifact in result.artifacts:
                        data, mime_type = _validate_video_bytes(artifact, max_bytes)
                        filename = _validated_filename(
                            artifact.filename, mime_type, len(artifacts) + len(made)
                        )
                        stored_filename = _persist_video(agent, filename, data)
                        made.append(
                            {
                                "filename": stored_filename,
                                "mime_type": mime_type,
                                "size": len(data),
                            }
                        )
            except VideoGenerationError as exc:
                if not artifacts:
                    raise
                # keep what the earlier batches made, and say what did not come
                _audit_event(agent, exc.code.value)
                warnings.append(
                    f"Batch {batch_number} of {len(batches)} failed ({exc.message}); "
                    f"{request.count - len(artifacts)} video(s) were not made."
                )
                break
            artifacts.extend(made)
            provider_id, model = result.provider_id, result.model
            warnings.extend(result.warnings or ())
        _audit_event(agent, "success", provider=provider_id, video_count=len(artifacts))
        payload = {
            "status": "success",
            "provider": provider_id,
            "model": model,
            "artifacts": artifacts,
        }
        if len(batches) > 1:
            payload["batches"] = len(batches)
        if warnings:
            payload["warnings"] = warnings
        return payload
    except VideoGenerationError as exc:
        _audit_event(agent, exc.code.value)
        return _error(exc.code, exc.message)
    except FileExistsError:
        _audit_event(agent, SafeErrorCode.ARTIFACT_INVALID.value)
        return _error(
            SafeErrorCode.ARTIFACT_INVALID,
            "Generated artifact filename already exists; retry the request.",
        )
    except Exception:
        _audit_event(agent, SafeErrorCode.GENERATION_FAILED.value)
        return _error(
            SafeErrorCode.GENERATION_FAILED, "Video generation could not be completed."
        )
