"""Global inbound WhatsApp limits shared by dedicated and shared numbers."""

import os
import shutil
from typing import NamedTuple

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


# The per-agent attachment ceiling is 20 MiB. One base64-encoded attachment
# must also fit inside the app's 50 MiB JSON request limit.
MEDIA_LIMITS = {
    'whatsapp_media_image_mb': Limit('Images (MB)', 10, 1, 20, 'Maximum size per incoming photo.'),
    'whatsapp_media_video_mb': Limit('Videos (MB)', 20, 1, 20, 'Maximum size per incoming video.'),
    'whatsapp_media_audio_mb': Limit('Audio (MB)', 20, 1, 20, 'Includes voice messages.'),
    'whatsapp_media_document_mb': Limit('Documents (MB)', 20, 1, 20, 'Includes videos sent as files.'),
    'whatsapp_media_concurrency': Limit('Concurrent downloads', 2, 1, 4,
        'Maximum simultaneous downloads per WhatsApp number.'),
    'whatsapp_media_quota_mb': Limit('Attachment quota per agent (MB)', 1024, 1, 1048576,
        'Pause new WhatsApp attachments when files across all channels reach this total.'),
    'whatsapp_media_reserve_mb': Limit('Free disk space to reserve (MB)', 2048, 128, 1048576,
        'Skip files that would leave less free space on the attachment volume.'),
    'whatsapp_media_retention_days': Limit('WhatsApp retention (days)', 7, 1, 365,
        'Nightly cleanup deletes older WhatsApp attachments, including existing ones.'),
}


def media_limits(db):
    stored = db.get_settings_by_prefix('whatsapp_media_')
    limits = {}
    for key, spec in MEDIA_LIMITS.items():
        try:
            limits[key] = spec.parse(stored.get(key, spec.default))
        except ValueError:
            limits[key] = spec.default
    return limits


def file_limit(limits, kind, agent_config):
    return min(limits[f'whatsapp_media_{kind}_mb'], agent_config['max_size_mb']) * MIB


def storage_available(db, agent_id, limits):
    """Remaining bytes on both budgets. Check again while serializing writes."""
    root = os.path.join('data', 'attachments')
    os.makedirs(root, exist_ok=True)
    free = shutil.disk_usage(root).free - limits['whatsapp_media_reserve_mb'] * MIB
    quota = limits['whatsapp_media_quota_mb'] * MIB - db.attachment_usage_bytes(agent_id)
    return max(0, min(free, quota))
