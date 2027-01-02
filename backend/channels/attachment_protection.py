"""Shared limits and storage accounting for incoming channel attachments."""

import asyncio
import base64
import logging
import os
import secrets
import shutil
import threading
import time
from contextlib import asynccontextmanager
from io import BytesIO
from typing import NamedTuple

import httpx

from backend.channels.base import unique_attachment_path
from backend.channels.text_utils import human_size, sanitize_filename

_logger = logging.getLogger(__name__)
MIB = 1024 * 1024


class Limit(NamedTuple):
    label: str
    default: int
    minimum: int
    maximum: int
    description: str

    def parse(self, raw):
        if not str(raw).isascii() or not str(raw).isdecimal():
            raise ValueError('expected a positive integer')
        value = int(raw)
        if not self.minimum <= value <= self.maximum:
            raise ValueError(f'expected a value between {self.minimum} and {self.maximum}')
        return value


# Keep the existing 20 MiB per-agent ceiling. Documents may opt in to a higher
# ceiling because WhatsApp requests them in the bridge with a 100 MiB cap.
MEDIA_LIMITS = {
    'attachment_image_mb': Limit('Images (MB)', 10, 1, 20, 'Includes photos processed by Vision.'),
    'attachment_video_mb': Limit('Videos (MB)', 20, 1, 20, 'Includes video notes and animations.'),
    'attachment_audio_mb': Limit('Audio (MB)', 20, 1, 20, 'Includes voice messages.'),
    'attachment_document_mb': Limit('Documents (MB)', 20, 1, 100,
        'Includes videos sent as files. Raise the per-message allowance to match.'),
    'attachment_message_mb': Limit('Total per message (MB)', 40, 1, 200,
        'Skip files that exceed the remaining allowance for this message.'),
    'attachment_concurrency': Limit('Downloads per channel', 2, 1, 4,
        'Maximum simultaneous transfers for one bot or WhatsApp number.'),
    'attachment_global_concurrency': Limit('Total concurrent downloads', 4, 1, 16,
        'Maximum simultaneous transfers across all three channel types.'),
    'attachment_quota_mb': Limit('Attachment quota per agent (MB)', 1024, 1, 1048576,
        'Count stored attachments across all channels and sessions for each agent.'),
    'attachment_reserve_mb': Limit('Free disk space to reserve (MB)', 2048, 128, 1048576,
        'Skip files that would leave less free space on the attachment volume.'),
    'attachment_retention_days': Limit('Retention (days)', 7, 1, 365,
        'Nightly cleanup deletes older channel attachments, including existing files.'),
}


def media_limits(db):
    stored = db.get_settings_by_prefix('attachment_')
    limits = {}
    for key, spec in MEDIA_LIMITS.items():
        try:
            limits[key] = spec.parse(stored.get(key, spec.default))
        except ValueError:
            limits[key] = spec.default
    return limits


def file_limit(limits, kind, agent_config):
    return min(limits[f'attachment_{kind}_mb'], limits['attachment_message_mb'],
               agent_config['max_size_mb']) * MIB


def storage_available(db, agent_id, limits):
    root = os.path.join('data', 'attachments')
    os.makedirs(root, exist_ok=True)
    free = shutil.disk_usage(root).free - limits['attachment_reserve_mb'] * MIB
    quota = limits['attachment_quota_mb'] * MIB - db.attachment_usage_bytes(agent_id)
    return max(0, min(free, quota))


def download_limit(db, agent_id, kind, limits, *, vision=False):
    cfg = db.get_agent_attachment_config(agent_id)
    cap = file_limit(limits, kind, cfg)
    if cfg['enabled']:
        return min(cap, storage_available(db, agent_id, limits))
    return cap if kind == 'image' and vision else 0


class AttachmentSkipped(Exception):
    """Safe to show to the sender. Never include URLs or credentials."""


class DownloadSlots:
    """Coordinate the independent bot event loops and authenticated bridge callbacks."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = {}

    def acquire(self, channel_id, limits, *, bridge=False):
        with self._lock:
            now = time.monotonic()
            # A terminated Node sidecar cannot release its slot. Allow longer
            # than the bounded transfer plus callback timeouts before reclaiming.
            self._active = {k: v for k, v in self._active.items() if v[1] > now}
            if len(self._active) >= limits['attachment_global_concurrency']:
                return None
            count = sum(cid == channel_id for cid, _ in self._active.values())
            if count >= limits['attachment_concurrency']:
                return None
            token = secrets.token_hex(16)
            self._active[token] = (channel_id, now + 180 if bridge else float('inf'))
            return token

    def release(self, channel_id, token):
        with self._lock:
            if token in self._active and self._active[token][0] == channel_id:
                del self._active[token]

    @asynccontextmanager
    async def hold(self, channel_id, limits):
        deadline = time.monotonic() + 10
        while not (token := self.acquire(channel_id, limits)):
            if time.monotonic() >= deadline:
                raise AttachmentSkipped('Downloads are busy. Please try again.')
            await asyncio.sleep(0.1)
        try:
            yield
        finally:
            self.release(channel_id, token)


downloads = DownloadSlots()
_write_lock = threading.Lock()


def save_attachment(db, *, data, agent_id, session_id, user_id, channel_id, channel_type,
                    kind, file_type, mime_type, name, telegram_file_id=None, description=None):
    """Recheck quota and reserve under one lock through the file and DB writes."""
    size = len(data)
    with _write_lock:
        cfg = db.get_agent_attachment_config(agent_id)
        limits = media_limits(db)
        if not cfg['enabled'] or not size or size > file_limit(limits, kind, cfg):
            return None
        if size > storage_available(db, agent_id, limits):
            _logger.warning("Skipping incoming attachment at storage limit for %s", agent_id)
            return None
        directory = os.path.join('data', 'attachments', agent_id, session_id)
        path = unique_attachment_path(directory, sanitize_filename(name))
        filename = os.path.basename(path)
        original = filename if channel_type == 'whatsapp' and file_type in ('photo', 'voice') else name
        handle = open(path, 'xb')
        try:
            with handle:
                handle.write(data)
            attachment_id = db.save_attachment(
                agent_id=agent_id, session_id=session_id, filename=filename, file_path=path,
                external_user_id=user_id, channel_id=channel_id, channel_type=channel_type,
                original_filename=original, mime_type=mime_type, file_type=file_type,
                size_bytes=size, telegram_file_id=telegram_file_id, description=description,
            )
        except Exception:
            os.unlink(path)
            raise
    return {
        'attachment_id': attachment_id, 'filename': filename, 'original_filename': original,
        'mime_type': mime_type, 'size_bytes': size, 'is_image': mime_type.startswith('image/'),
        'file_path': path,
    }


def vision_image_url(data):
    """Check pixel count before decoding a compressed image."""
    try:
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 25_000_000:
                _logger.warning("Image too large for inline vision")
                return None
            if image.mode in ('RGBA', 'LA', 'P'):
                image = image.convert('RGB')
            buf = BytesIO()
            image.save(buf, format='JPEG', quality=85)
            return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception as exc:
        _logger.warning("Image conversion failed: %s", exc)
        return None


class MessageBudget:
    """Debit actual bytes even if an attachment turns out to be invalid."""

    def __init__(self, limits):
        self.remaining = limits['attachment_message_mb'] * MIB


def check_size(size, cap):
    if size is not None and (type(size) is not int or size < 0):
        raise AttachmentSkipped('Invalid file size.')
    if cap <= 0 or (size and size > cap):
        raise AttachmentSkipped('File too large or attachment storage is full.')


async def stream_file(url, channel_type, cap, declared, budget):
    """Read bounded chunks from the platform CDN. Never log token-bearing URLs."""
    hosts = {'telegram': {'api.telegram.org'},
             'discord': {'cdn.discordapp.com', 'media.discordapp.net'}}
    target = httpx.URL(url)
    if target.scheme != 'https' or target.host not in hosts[channel_type] or target.port is not None:
        raise AttachmentSkipped('Invalid attachment location.')
    # Direct transport avoids logging Telegram bot tokens in HTTP client
    # request logs. It also does not follow redirects to arbitrary destinations.
    request = httpx.Request('GET', target, headers={'Accept-Encoding': 'identity'},
                            extensions={'timeout': httpx.Timeout(20).as_dict()})
    async with httpx.AsyncHTTPTransport() as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code != 200:
                raise AttachmentSkipped('Attachment download failed. Please try again.')
            length = response.headers.get('content-length')
            length = int(length) if length is not None else None
            check_size(length, cap)
            if length is not None and declared and length != declared:
                raise AttachmentSkipped('Attachment size mismatch.')
            # Stop on the first excess chunk even if the declared size is
            # much smaller than the configured maximum.
            cap = min(cap, declared or cap, length if length is not None else cap)
            data = bytearray()
            async for chunk in response.aiter_raw():
                budget.remaining = max(0, budget.remaining - len(chunk))
                check_size(len(data) + len(chunk), cap)
                data.extend(chunk)
            if not data or (declared and declared != len(data)) or (length is not None and length != len(data)):
                raise AttachmentSkipped('Attachment size mismatch.')
            return data
        finally:
            await response.aclose()


async def ingest_file(db, *, agent_id, session_id, user_id, channel_id, channel_type,
                      name, mime_type, kind, file_type, declared, resolve, vision=False,
                      telegram_file_id=None, budget=None):
    """Telegram and Discord share a single download for Vision and persistence."""
    limits = media_limits(db)
    budget = budget or MessageBudget(limits)
    cfg = db.get_agent_attachment_config(agent_id)
    if not cfg['enabled'] and not vision:
        raise AttachmentSkipped('Attachments are not enabled for this assistant.')
    check_size(declared, min(budget.remaining, file_limit(limits, kind, cfg)))
    async with downloads.hold(channel_id, limits):
        cap = min(budget.remaining, download_limit(db, agent_id, kind, limits, vision=vision))
        check_size(declared, cap)
        url, resolved_size = await asyncio.wait_for(resolve(), timeout=20)
        check_size(resolved_size, cap)
        if declared and resolved_size and declared != resolved_size:
            raise AttachmentSkipped('Attachment size mismatch.')
        data = await asyncio.wait_for(
            stream_file(url, channel_type, cap, declared or resolved_size, budget), timeout=60)
        image_url = await asyncio.to_thread(vision_image_url, data) if vision else None
        info = None
        if cfg['enabled']:
            info = await asyncio.to_thread(
                save_attachment, db, data=data, agent_id=agent_id, session_id=session_id,
                user_id=user_id, channel_id=channel_id, channel_type=channel_type, kind=kind,
                file_type=file_type, mime_type=mime_type, name=name, telegram_file_id=telegram_file_id)
        if not info and not image_url:
            raise AttachmentSkipped('Attachment could not be saved.')
        line = None
        if info:
            line = (f"[Attached: {name} ({mime_type}, {human_size(len(data))}) "
                    f"id={info['attachment_id']} path={info['file_path']}]")
            if kind == 'audio' and (db.get_agent(agent_id) or {}).get('audio_enabled'):
                line += "\nUse the `transcribe_audio` tool to listen to this audio."
        return image_url, line
