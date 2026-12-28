"""WhatsApp channel implementation via Baileys Node.js sidecar."""

import base64
import logging
import mimetypes
import os
import re
import secrets
import subprocess
import time
import threading
import uuid
import requests
from typing import Dict, Any, Optional
from backend.channels.base import BaseChannel, strip_system_tags
from backend.tools.lib.decision_runtime import redact_decision_text
from backend.channels.whatsapp_group_reply import (
    GroupMembers, GroupReplyDecision, addresses_member, decide_group_reply, requires_group_mention,
)
from backend.channels.whatsapp_dispatcher import WhatsAppOutboundDispatcher
from backend.channels.attachment_protection import (
    MIB, download_limit, downloads, file_limit, media_limits, save_attachment, vision_image_url,
)
from backend.channels.text_utils import split_message as _split_message

_logger = logging.getLogger(__name__)
# Bridge (Node/Baileys) stdout is routed to logs/baileys.log via EVONIC_LOG_ROUTES
_bridge_logger = logging.getLogger('baileys')

_BRIDGE_DIR = os.path.join(os.path.dirname(__file__), 'whatsapp-bridge')


def _proc_info(pid: int):
    """(ppid, command line) of a live process, or None.

    Reads procfs first: the app runs in containers that may not ship ``ps`` at
    all, and a missing/failing ps used to look exactly like a dead owner, so the
    reaper silently did nothing while every new bridge refused the stale lock.
    Falls back to ps where procfs is unavailable (macOS, BSD).
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if os.path.isdir('/proc'):
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as fh:
                cmd = fh.read().replace(b'\0', b' ').decode('utf-8', 'replace').strip()
            with open(f'/proc/{pid}/stat', 'r', encoding='utf-8') as fh:
                stat = fh.read()
        except OSError:
            return None                    # no such process (or it just exited)
        # Field 4 is ppid, right after "(comm)" which itself may contain spaces.
        try:
            ppid = int(stat.rpartition(')')[2].split()[1])
        except (IndexError, ValueError):
            return None
        return (ppid, cmd) if cmd else None   # empty cmdline: kernel thread or zombie
    try:
        out = subprocess.run(['ps', '-p', str(pid), '-o', 'ppid=,command='],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    if not out:
        return None
    parts = out.split(None, 1)
    try:
        return int(parts[0]), (parts[1] if len(parts) > 1 else '')
    except ValueError:
        return None


def _pid_is_alive(pid: int) -> bool:
    """True when the PID exists, even if it belongs to another user (EPERM)."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def reap_orphan_bridge(session_dir: str, *, proc_info=_proc_info, kill=os.kill, sleep=time.sleep,
                       own_pid: Optional[int] = None, timeout: float = 8.0) -> Optional[int]:
    """Stop a WhatsApp bridge that is still running from a previous app instance.

    The bridge holds an exclusive lock on its auth dir (``<auth dir>.owner/pid``). If the app is restarted without the bridge
    being stopped (SIGKILL, crash, an older build), the orphan keeps the WhatsApp session connected but unmanaged, and every
    new bridge refuses to start ("auth directory is already owned by bridge PID ...") until the app gives up. Only a process
    that really is a whatsapp-bridge ``index.js`` and is not a child of this app is touched. Returns the reaped PID, if any.
    """
    import signal as _signal
    own_pid = os.getpid() if own_pid is None else own_pid
    try:
        with open(os.path.abspath(session_dir) + '.owner/pid', 'r', encoding='utf-8') as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    if pid <= 1 or pid == own_pid:
        return None
    info = proc_info(pid)
    if not info:
        # Either the owner is gone (the bridge clears the stale lock itself) or we
        # cannot identify the process at all. Never guess: signalling an unknown
        # PID is worse than refusing to start, so say so out loud instead of
        # letting the channel fail silently.
        if _pid_is_alive(pid):
            _logger.warning(
                "Cannot identify the process holding %s.owner (PID %s) — leaving the lock alone",
                os.path.abspath(session_dir), pid,
            )
        return None
    ppid, cmd = info
    if 'whatsapp-bridge' not in cmd or 'index.js' not in cmd:
        return None                       # PID was reused by something unrelated
    if ppid == own_pid:
        return None                       # ours
    _logger.warning("Found an orphaned WhatsApp bridge (PID %s) holding %s - stopping it before starting a new one", pid, session_dir)
    try:
        kill(pid, _signal.SIGTERM)
    except ProcessLookupError:
        return pid
    except OSError as e:
        _logger.error("Could not stop orphaned bridge %s: %s", pid, e)
        return None
    waited = 0.0
    while waited < timeout:
        if not proc_info(pid):
            return pid
        sleep(0.25)
        waited += 0.25
    try:
        kill(pid, _signal.SIGKILL)
    except OSError:
        pass
    sleep(0.5)
    return pid



def _whatsapp_format(text: str) -> str:
    """Convert Markdown/rich text to WhatsApp-native conversational formatting.

    Unlike _strip_markdown (which deleted markup destructively), this formatter:
    - Converts headings to plain-text labels.
    - Converts unordered-list bullets to '•'.
    - Preserves numbered lists.
    - Converts [label](url) → "label: url".
    - Converts fenced code blocks to compact "CODE:" sections.
    - Removes unsupported inline markup (**, __, ~~, `) without harming
      punctuation, URLs, or literal content.
    - Collapses excessive blank lines and trims leading/trailing whitespace.
    - Is deterministic and safe for noncompliant LLM output.
    """
    if not text or not isinstance(text, str):
        return ""

    # ── 1. Convert fenced code blocks into compact "CODE:" sections ──────────
    #     (process before inline rules so content inside blocks is untouched)
    text = re.sub(
        r'```[a-zA-Z]*\n(.*?)```',
        lambda m: 'CODE:\n' + m.group(1).rstrip() + '\n',
        text, flags=re.DOTALL
    )

    # ── 2. Convert headings (# ## ### …) to plain-text labels ────────────────
    text = re.sub(r'^######\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^#####\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^####\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^###\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^##\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^#\s+', '', text, flags=re.MULTILINE)

    # ── 3. Convert [label](url) → "label: url" ───────────────────────────────
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'\1: \2', text)

    # ── 4. Convert bold (**text** or __text__) – strip markers ─────────────
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'__(.+?)__', r'\1', text)

    # ── 5. Convert italic (_text_ or *text*) – strip markers ─────────────────
    #     Single * or _ wrapped text, but not double. Must not destroy URLs.
    text = re.sub(r'(?<!\w)_([^_]+)_(?!\w)', r'\1', text)
    text = re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)', r'\1', text)

    # ── 6. Convert strikethrough (~~text~~) – strip markers ──────────────────
    text = re.sub(r'~~(.+?)~~', r'\1', text)

    # ── 7. Convert inline code (`text`) – strip backticks ────────────────────
    text = re.sub(r'`([^`\n]+)`', r'\1', text)

    # ── 8. Convert unordered-list markers (- or * at line start) to '•' ──────
    #     Preserves indentation via leading spaces capture.
    text = re.sub(r'^(\s*)[-*]\s+', r'\1• ', text, flags=re.MULTILINE)

    # ── 9. Collapse 3+ consecutive blank lines to at most 2 ──────────────────
    text = re.sub(r'\n{3,}', '\n\n', text)

    # ── 10. Remove leading/trailing blank lines and whitespace ───────────────
    text = text.strip()

    return text


def _read_global_setting(key: str, default: str) -> str:
    """Read a WhatsApp safe-delivery setting from the global app_settings table."""
    try:
        from models.db import db
        return db.get_setting(key, default) or default
    except Exception:
        return default


def _is_status_broadcast(sender: str, jid: str) -> bool:
    """Return whether an inbound payload represents a WhatsApp Status update."""
    return sender in {"status", "status@broadcast"} or jid == "status@broadcast"


def _is_non_conversational_broadcast(sender: str, jid: str) -> bool:
    """Return whether an inbound payload is a Status or Channel broadcast."""
    return _is_status_broadcast(sender, jid) or jid.endswith('@newsletter')


def _media_download_failed_text(payload: Dict[str, Any]) -> str:
    """Placeholder text for an image/audio/video the bridge could not download.

    Documents have their own placeholder; this keeps a captionless failed
    download from being dropped as an empty message.
    """
    for kind in payload.get('media_download_failed') or []:
        if kind in ('image', 'audio', 'video'):
            return f"[{kind.capitalize()} download failed]"
    return ''


def _sanitize_attachment_filename(name: str) -> str:
    """Return a bounded path-safe filename for an inbound WhatsApp document."""
    basename = os.path.basename(str(name or '').replace('\\', '/'))
    cleaned = re.sub(r'[^A-Za-z0-9._-]', '_', basename)[:120]
    return cleaned.strip('.') or 'document'


def _decode_document_payload(document_data: Any,
                             max_bytes: int = 20 * MIB) -> Optional[Dict[str, Any]]:
    """Validate a document from the same bounded transport as other media."""
    document_bytes = _decode_media_bytes(document_data, max_bytes)
    if not document_bytes:
        return None
    mime_type = re.sub(
        r'[\x00-\x1f\x7f]', '',
        str(document_data.get('mimetype') or 'application/octet-stream'),
    )[:255] or 'application/octet-stream'
    return {
        'bytes': document_bytes,
        'filename': _sanitize_attachment_filename(document_data.get('filename')),
        'mime_type': mime_type,
    }


def _decode_media_bytes(media: Any, max_bytes: int) -> Optional[bytes]:
    """Bound the base64 input before allocating decoded bytes, then check actual size."""
    if not isinstance(media, dict):
        return None
    encoded = media.get('base64')
    if not isinstance(encoded, str) or not encoded:
        return None

    # Reject oversized data before allocating the decoded byte buffer. Four
    # base64 characters encode at most three bytes, with a small padding margin.
    if len(encoded) > ((max_bytes + 2) // 3) * 4:
        _logger.warning("WhatsApp media rejected before decode: payload exceeds %s bytes",
                        max_bytes)
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        _logger.warning("WhatsApp media decode failed: %s", exc)
        return None
    if not data or len(data) > max_bytes:
        return None

    declared_length = media.get('file_length')
    if declared_length is not None:
        try:
            if int(declared_length) != len(data):
                _logger.warning(
                    "WhatsApp media length mismatch: declared=%s actual=%s",
                    declared_length, len(data))
                return None
        except (TypeError, ValueError):
            return None

    return data


def _human_size(size_bytes: int) -> str:
    """Format an attachment size for the agent-visible attachment marker."""
    size = float(size_bytes)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{int(size)} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size_bytes} B'


def _format_attachment_marker(attachment_info: Dict[str, Any]) -> str:
    """Build the standard agent-readable attachment marker."""
    return (
        f"[Attached: {attachment_info.get('original_filename') or attachment_info['filename']} "
        f"({attachment_info['mime_type']}, {_human_size(attachment_info['size_bytes'])}) "
        f"id={attachment_info['attachment_id']} path={attachment_info['file_path']}]"
    )


def _normalize_location_payload(location_data: Any) -> Optional[Dict[str, Any]]:
    """Validate the bridge location payload and coerce numeric coordinates."""
    if not isinstance(location_data, dict):
        return None
    try:
        latitude = float(location_data.get('latitude'))
        longitude = float(location_data.get('longitude'))
    except (TypeError, ValueError):
        _logger.warning("WhatsApp location payload has invalid coordinates: %r",
                        location_data)
        return None
    if not (-90.0 <= latitude <= 90.0) or not (-180.0 <= longitude <= 180.0):
        _logger.warning("WhatsApp location coordinates out of range: %s, %s",
                        latitude, longitude)
        return None
    return {
        'latitude': latitude,
        'longitude': longitude,
        'name': str(location_data.get('name') or '').strip(),
        'address': str(location_data.get('address') or '').strip(),
        'accuracy_in_meters': location_data.get('accuracy_in_meters'),
        'is_live': bool(location_data.get('is_live')),
    }


def _format_location_text(location_data: Dict[str, Any]) -> str:
    """Render a shared location as agent-readable text with a maps link."""
    latitude = location_data['latitude']
    longitude = location_data['longitude']
    label = location_data.get('name') or location_data.get('address') or ''
    kind = 'Live location' if location_data.get('is_live') else 'Location'
    header = f'[{kind} shared]' + (f' {label}' if label else '')
    return (f'{header}\n'
            f'latitude={latitude}, longitude={longitude}\n'
            f'https://www.google.com/maps?q={latitude},{longitude}')


def _format_quoted_context(quoted_text=None, quoted_message=None,
                           quoted_is_bot=False, quoted_sender_name='',
                           quoted_sender='', is_group=False) -> str:
    """Render complete quoted content for an agent, including media identity."""
    details = quoted_message if isinstance(quoted_message, dict) else {}
    message_type = details.get('type') or 'text'
    content = details.get('caption') or details.get('text') or quoted_text or ''
    filename = details.get('filename') or ''
    mimetype = details.get('mimetype') or ''

    if not content and message_type == 'text' and not filename and not mimetype:
        return ''

    if quoted_is_bot:
        target = 'your message' if is_group else 'bot'
    elif is_group:
        target = quoted_sender_name or quoted_sender or 'unknown'
    else:
        target = ''

    prefix = f'Replying to {target}' if target else 'Replying to'
    if message_type == 'text' and not filename and not mimetype:
        return f'[{prefix}: "{content}"]'

    metadata = [f'quoted {message_type}']
    if filename:
        metadata.append(f'filename: "{filename}"')
    if mimetype:
        metadata.append(f'MIME type: "{mimetype}"')
    header = f'[{prefix} — {"; ".join(metadata)}]'
    if content:
        return f'{header}\n{content}\n[/Quoted message]'
    return f'{header}\n(no caption)\n[/Quoted message]'


def _wrap_group_message(text, group_name, push_name, sender,
                        quoted_text, quoted_is_bot,
                        quoted_sender_name, quoted_sender,
                        quoted_message=None) -> str:
    """Wrap a group message with sender and complete reply context."""
    group_label = f'WhatsApp group "{group_name}"' if group_name else 'WhatsApp group'
    sender_label = f'{push_name} ({sender})' if push_name else sender
    lines = [f'[{group_label} — message from {sender_label}]']
    quote_context = _format_quoted_context(
        quoted_text, quoted_message, quoted_is_bot,
        quoted_sender_name, quoted_sender, is_group=True)
    if quote_context:
        lines.append(quote_context)
    lines.append(text)
    return '\n'.join(lines)


def _reject_group_for_agent(agent, is_group: bool) -> bool:
    """dm_only agents reject every group message before further processing.

    The check is deliberately independent of @mentions, replies, and slash
    commands: a dm_only agent must not engage with group chats at all.
    """
    return bool(is_group and agent and agent.get('dm_only'))


class WhatsAppChannel(BaseChannel):
    def __init__(self, channel_id: str, agent_id: str, config: Dict[str, Any]):
        super().__init__(channel_id, agent_id, config)
        self._bridge_port = int(config.get('bridge_port', 3001))
        self._process = None
        self._approval_required_handler = None
        self._approval_resolved_handler = None
        self._llm_thinking_handler = None
        # Per-channel secret for authenticating sidecar → server callbacks
        self._callback_secret: str = secrets.token_urlsafe(32)
        self._group_members = GroupMembers()
        self.last_group_decision: Optional[GroupReplyDecision] = None
        # Last status pushed by the bridge ('connected' | 'qr_pending' | 'disconnected')
        self._last_bridge_status: Optional[str] = None
        # Maps session-facing external_user_id values to the exact inbound JID.
        # The alternate map retains the other WhatsApp identity namespace (PN or
        # LID) for diagnostics without changing the canonical reply target.
        self._jid_map: Dict[str, str] = {}
        self._alternate_jids: Dict[str, str] = {}
        self._load_persisted_jid_routes(config)
        # Debounce state for llm_thinking typing indicator
        self._typing_timer: Dict[str, threading.Timer] = {}
        self._typing_lock = threading.Lock()
        # Per-user suppression deadline (monotonic) — blocks late llm_thinking
        # events from re-scheduling typing right after a response was sent
        self._typing_suppress_until: Dict[str, float] = {}

        # ── Outbound dispatcher (lazy-init in start()) ──
        self._dispatcher: Optional[WhatsAppOutboundDispatcher] = None

    def _load_persisted_jid_routes(self, config: dict) -> None:
        """Restore reply JIDs learned from inbound traffic before a restart."""
        for user_id, route in (config.get('jid_routes') or {}).items():
            if not isinstance(route, dict):
                continue
            primary = route.get('primary') or ''
            alternate = route.get('alternate') or ''
            if primary:
                self._jid_map[str(user_id)] = primary
            if alternate and alternate != primary:
                self._alternate_jids[str(user_id)] = alternate

    def _remember_jid_route(self, user_id: str, primary: str,
                            alternate: str = '') -> None:
        """Remember reply JIDs for this conversation across restarts."""
        if not user_id or not primary:
            return
        self._jid_map[user_id] = primary
        if alternate and alternate != primary:
            self._alternate_jids[user_id] = alternate
        else:
            self._alternate_jids.pop(user_id, None)

        # Persist only when the learned route changed. Reading the latest config
        # first avoids clobbering route-table edits made while the channel runs.
        try:
            from models.db import db
            channel = db.get_channel(self.channel_id)
            if not channel:
                return
            config = dict(channel.get('config') or {})
            routes = dict(config.get('jid_routes') or {})
            learned = {'primary': primary}
            if alternate and alternate != primary:
                learned['alternate'] = alternate
            if routes.get(user_id) == learned:
                return
            routes[user_id] = learned
            # Bound persisted transport metadata independently from user routes.
            if len(routes) > 2000:
                routes.pop(next(iter(routes)))
            config['jid_routes'] = routes
            db.update_channel(self.channel_id, {'config': config})
            self.config = config
        except Exception as exc:
            _logger.warning("WhatsApp JID route persistence failed for channel %s: %s",
                            self.channel_id, exc)

    @staticmethod
    def _jid_namespace(jid: str) -> str:
        if not jid or '@' not in jid:
            return 'bare'
        return jid.rsplit('@', 1)[-1]

    @staticmethod
    def get_channel_type() -> str:
        return 'whatsapp'

    def get_system_instructions(self) -> Optional[str]:
        return (
            "WhatsApp response style:\n"
            "- Reply concisely, naturally, and conversationally. Avoid repetitive greetings, "
            "signatures, and unnecessary ceremony.\n"
            "- Prefer one complete combined answer over several fragmented messages.\n"
            "- Use plain text that renders reliably in WhatsApp. Avoid Markdown constructs "
            "such as heading markers, fenced code blocks, and Markdown links; use plain URLs.\n"
            "- Images and files: ALWAYS deliver them with the `send_file` tool so they arrive "
            "as attachments. NEVER embed images with HTML `<img>` tags or Markdown image "
            "embeds (`![alt](url)`) — WhatsApp does not render them; they arrive as raw text.\n"
            "- Do not claim to be human. Be transparent that you are an AI assistant when "
            "identity is relevant.\n"
            "- Preserve useful structure with short paragraphs or simple numbered items "
            "when needed."
        )

    def _resolve_agent(self, sender: str, is_group: bool, jid: str,
                       alt_sender: str = '', payload: Optional[dict] = None) -> Optional[str]:
        """Pick the agent that handles this message. The base channel is
        bound to a single agent; subclasses may route per-sender/group and
        use the raw payload for identity hints. Returning None drops the
        message silently."""
        return self.agent_id

    def _media_agent(self, sender, is_group, jid, alt_sender):
        """Read-only access check. Pairing and pending approvals run on the actual callback."""
        from models.db import db
        identity = jid.split('@')[0] if is_group else sender
        if not db.is_user_allowed(self.channel_id, identity):
            return None
        if not is_group and db.needs_name(self.channel_id, sender):
            return None
        return self.agent_id

    def media_preflight(self, payload):
        """Authorize a bounded transfer before the sidecar contacts WhatsApp."""
        from models.db import db
        denied = {'max_bytes': 0}
        kind = payload.get('kind')
        sender = payload.get('from') or ''
        jid = payload.get('jid') or ''
        is_group = jid.endswith('@g.us')
        if (kind not in ('image', 'video', 'audio', 'document') or not jid or not sender
                or _is_non_conversational_broadcast(sender, jid)):
            return denied
        agent_id = self._media_agent(sender, is_group, jid, payload.get('alt_sender') or '')
        agent = db.get_agent(agent_id) if agent_id else None
        if not agent or not agent.get('enabled') or _reject_group_for_agent(agent, is_group):
            return denied
        if (is_group and requires_group_mention(agent)
                and not (payload.get('bot_mentioned') or payload.get('quoted_is_bot'))):
            return denied
        limits = media_limits(db)
        size = download_limit(db, agent_id, kind, limits, vision=agent.get('vision_enabled'))
        if size <= 0:
            return denied
        policy = {'max_bytes': size, 'concurrency': limits['attachment_concurrency']}
        if payload.get('reserve') is True:
            token = downloads.acquire(self.channel_id, limits, bridge=True)
            if not token:
                return {'max_bytes': 0, 'busy': True}
            policy['slot'] = token
        return policy

    def _request_group_approval(self, group_id: str, group_name: str) -> None:
        """Create a pending approval for an unapproved group (idempotent).

        Unlike DMs, no pairing code is sent into the group — the admin
        approves the group from the channel's Pending Approvals list. Once
        approved, messages still follow the agent's mention/reply setting.
        The pending entry lives 24h; each new group message recreates it
        after expiry so it stays visible while the group is active.
        """
        from models.db import db
        from datetime import datetime, timedelta
        try:
            existing = db.get_pending_approvals(self.channel_id)
            if any(p.get('external_user_id') == group_id for p in existing):
                return
            expires_at = (datetime.utcnow() + timedelta(hours=24)).isoformat()
            db.create_pending_approval(
                channel_id=self.channel_id,
                external_user_id=group_id,
                user_name=group_name or group_id,
                pair_code=db._generate_pair_code(),
                expires_at=expires_at,
            )
            _logger.info(
                "WhatsApp group approval requested: group=%s name=%r channel=%s",
                group_id, group_name, self.channel_id)
        except Exception as e:
            _logger.warning("Failed to create group pending approval: %s", e)

    def _gate_sender(self, sender: str, is_group: bool, jid: str, text: str,
                     push_name: str, payload: dict) -> bool:
        """Allowlist/pairing gate — returns True when the message should be
        processed. Groups are checked by group ID, DMs by individual user ID.
        Unapproved groups raise a pending approval request (visible in the
        channel modal) instead of being dropped silently.
        Subclasses may override (e.g. when a routing table is the allowlist)."""
        from models.db import db
        if is_group:
            group_id = jid.split('@')[0] if '@' in jid else jid
            if db.is_user_allowed(self.channel_id, group_id):
                return True
            self._request_group_approval(group_id, (payload or {}).get('group_name') or '')
            _logger.info("WhatsApp group not in allowlist (approval pending): group=%s", group_id)
            return False

        user_name = push_name or payload.get('name') or sender

        # Step 1: Fully approved user? (in allowlist AND has name set)
        if db.is_user_allowed(self.channel_id, sender):
            if db.needs_name(self.channel_id, sender):
                # NAME COLLECTION MODE — every message is treated as a name attempt
                name_candidate = text.strip() if text else ''
                if name_candidate and len(name_candidate) <= 100:
                    db.set_user_display_name(self.channel_id, sender, name_candidate)
                    self._do_send(sender,
                        "Thanks, %s! You're all set. How can I help you today?" % name_candidate)
                elif text:
                    self._do_send(sender,
                        "That name is too long. Please share a shorter name (max 100 characters).")
                else:
                    self._do_send(sender,
                        "Please tell me your name to continue (e.g. 'My name is Budi').")
                return False
            # User is fully approved — proceed to normal processing
            return True

        # Step 2: User NOT in allowlist — try pairing-code auto-approve
        from backend.channels.pairing import extract_pair_code
        raw_code = extract_pair_code(text) if text else None
        if raw_code:
            _logger.info("WhatsApp pairing code received from %s (channel %s)", sender, self.channel_id)
            pending = db.get_pending_approval_by_code(raw_code)
            if pending:
                if not pending.get('external_user_id'):
                    db.update_pending_user_id(pending['id'], sender)
                approved_user = db.approve_pending_with_name_needed(pending['id'])
                if approved_user:
                    if db.needs_name(self.channel_id, sender):
                        self._do_send(sender,
                            "✅ You're now approved! Welcome aboard.\n\n"
                            "Before we chat, please tell me your name (e.g. 'My name is Budi').")
                    else:
                        self._do_send(sender,
                            "✅ You're now approved! Welcome aboard. How can I help you today?")
                return False
            # The code did not match a live pending approval. Never dead-end the
            # sender: fall through so a pending approval is (re)created below and
            # the admin can approve them from the channel's Pending Approvals.

        # No live pairing code (or an unmatched one) — make sure the sender has a
        # pending approval so they show up in the channel modal, then reply.
        existing = db.get_pending_approvals(self.channel_id)
        already_pending = any(
            p.get('external_user_id') == sender for p in existing
        )
        if not already_pending:
            allowed, pair_code = self._check_allowlist(sender, user_name)
            if not allowed and pair_code:
                self._do_send(sender,
                    "👋 You're not yet approved to chat here. "
                    "Please ask the administrator for a pairing code, then send it in this chat.")
            # If open mode, user IS allowed — would have been caught above
        elif raw_code:
            # Already pending and the retried code no longer matches.
            self._do_send(sender,
                "❌ That pairing code is invalid or has expired. "
                "Please ask the administrator for a new one.")
        # If already pending (no code), stay silent (don't spam the user)
        _logger.info("WhatsApp DM from unapproved user %s (pending=%s, code=%s, channel %s)",
                     sender, already_pending, bool(raw_code), self.channel_id)
        return False

    def start(self):
        # Register EventStream handlers first (before background bridge startup)
        from backend.event_stream import event_stream

        def _on_approval_required(data):
            if not self._is_super_agent_channel():
                return
            if data.get('channel_id') != self.channel_id:
                return
            user_id = data.get('external_user_id')
            if not user_id:
                return
            approval_id = data.get('approval_id', '')
            tool_name = data.get('tool_name', '')
            info = data.get('approval_info', {})
            risk = info.get('risk_level', 'medium')
            desc = info.get('description', 'This action requires your approval.')
            source_agent = data.get('source_agent_name')
            header = f"Approval Required (agent: {source_agent})" if source_agent else "Approval Required"
            text = f"{header}\nTool: {tool_name}\nRisk: {risk}\n{desc}"
            # Include the focused snippet (window centered on the dangerous line with a
            # marker) so mobile reviewers can actually see the risky code. WhatsApp
            # interactive-button bodies are length-limited, so keep it compact.
            focus_snippet = info.get('focus_snippet') or ''
            if focus_snippet:
                if len(focus_snippet) > 700:
                    focus_snippet = focus_snippet[:700].rstrip() + '\n…'
                text += f"\n\n```{focus_snippet}```"
            try:
                self._bridge_post('/send-buttons', {
                    'to': self._jid_map.get(user_id, user_id),
                    'text': text,
                    'buttons': [
                        {'id': f'approve:{approval_id}', 'title': 'Approve'},
                        {'id': f'reject:{approval_id}', 'title': 'Reject'},
                    ],
                })
            except Exception as e:
                _logger.error("WhatsApp approval send failed: %s", e)

        def _on_approval_resolved(data):
            if not self._is_super_agent_channel():
                return
            if data.get('channel_id') != self.channel_id:
                return
            user_id = data.get('external_user_id')
            if not user_id:
                return
            decision = data.get('decision', 'reject')
            timed_out = data.get('timed_out', False)
            if timed_out:
                label = "Timed out — auto-rejected."
            elif decision == 'approve':
                label = "Approved."
            else:
                label = "Rejected."
            try:
                self._bridge_post('/send', {'to': self._jid_map.get(user_id, user_id), 'text': label})
            except Exception as e:
                _logger.error("WhatsApp approval resolution send failed: %s", e)

        def _on_llm_thinking(data):
            if data.get('channel_id') != self.channel_id:
                return
            user_id = data.get('external_user_id')
            if not user_id:
                return
            # Debounce: cancel any pending timer, fire after 3 s idle to avoid spamming
            with self._typing_lock:
                # llm_thinking events are dispatched async (event_stream thread pool)
                # and can arrive AFTER the response was sent — suppress those so
                # they don't schedule a phantom typing indicator.
                if time.monotonic() < self._typing_suppress_until.get(user_id, 0):
                    return
                existing = self._typing_timer.pop(user_id, None)
                if existing:
                    existing.cancel()

                def _fire():
                    with self._typing_lock:
                        self._typing_timer.pop(user_id, None)
                        if time.monotonic() < self._typing_suppress_until.get(user_id, 0):
                            return
                    self.send_typing(user_id)

                t = threading.Timer(3.0, _fire)
                self._typing_timer[user_id] = t
                t.start()

        self._approval_required_handler = _on_approval_required
        self._approval_resolved_handler = _on_approval_resolved
        self._llm_thinking_handler = _on_llm_thinking
        event_stream.on('approval_required', _on_approval_required)
        event_stream.on('approval_resolved', _on_approval_resolved)
        event_stream.on('llm_thinking', _on_llm_thinking)

        # ── Initialize outbound dispatcher ──
        self._dispatcher = WhatsAppOutboundDispatcher(
            self,
            settings_getter=_read_global_setting,
        )

        self._running = True

        # Start the bridge in a background thread so start() returns immediately
        threading.Thread(target=self._start_bridge, daemon=True).start()
        _logger.info("WhatsApp channel %s starting (bridge port %s)", self.channel_id, self._bridge_port)

    @property
    def bridge_port(self) -> int:
        """Local port the Baileys sidecar binds — read by the manager to avoid collisions."""
        return self._bridge_port

    def _start_bridge(self):
        """Launch the Baileys sidecar with auto-restart on unexpected exit.

        The bridge subprocess (Node.js Express + Baileys) can crash transiently
        during cold auto-start (e.g. auth state instability after forced kill).
        This method retries up to MAX_RESTARTS times with exponential backoff,
        then gives up and sets _running = False.
        """
        MAX_RESTARTS = 3
        backoff = 2  # seconds, doubles each retry
        node_modules_installed = os.path.isdir(os.path.join(_BRIDGE_DIR, 'node_modules'))
        restart_count = 0

        while restart_count <= MAX_RESTARTS:
            try:
                # Ensure npm dependencies are installed (only on first attempt)
                if not node_modules_installed:
                    _logger.info("Installing whatsapp-bridge npm dependencies...")
                    subprocess.run(
                        ['npm', 'install'],
                        cwd=_BRIDGE_DIR,
                        check=True,
                        capture_output=True,
                    )
                    node_modules_installed = True

                from config import PORT as EVONIC_PORT, APP_ROOT
                # Anchor to APP_ROOT (absolute) rather than a CWD-relative path:
                # if the server is ever launched from a different working dir
                # (e.g. symlinked release dirs), a relative path would resolve to
                # an empty auth dir and force a spurious QR re-scan.
                session_dir = os.path.join(APP_ROOT, 'data', 'whatsapp-sessions', self.channel_id)
                os.makedirs(session_dir, exist_ok=True)
                reap_orphan_bridge(session_dir)

                callback_url = (
                    f"http://127.0.0.1:{EVONIC_PORT}"
                    f"/api/channels/whatsapp-bridge/{self.channel_id}/callback"
                )

                env = {
                    **os.environ,
                    'PORT': str(self._bridge_port),
                    'CALLBACK_URL': callback_url,
                    'CALLBACK_SECRET': self._callback_secret,
                    'AUTH_DIR': os.path.abspath(session_dir),
                }

                # Reset cached status so probes reflect the new process until it pushes
                self._last_bridge_status = None
                self._process = subprocess.Popen(
                    ['node', os.path.join(_BRIDGE_DIR, 'index.js')],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )

                # Guard: if stop() was called during a retry sleep, kill the
                # newly spawned process immediately to avoid orphan processes.
                if not self._running:
                    _logger.info("WhatsApp bridge for channel %s stopped during startup — cleaning up", self.channel_id)
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                    self._process = None
                    return

                if restart_count == 0:
                    _logger.info("WhatsApp bridge started for channel %s on port %s",
                                 self.channel_id, self._bridge_port)
                else:
                    _logger.info("WhatsApp bridge restarted for channel %s (attempt %d/%d, port %s)",
                                 self.channel_id, restart_count, MAX_RESTARTS, self._bridge_port)

                # Consume stdout until the process dies or we're asked to stop
                for line in self._process.stdout:
                    if not self._running:
                        break
                    # INFO so bridge activity is visible (early feature — verbose monitoring).
                    # Routed to logs/baileys.log via the 'baileys' logger.
                    _bridge_logger.info("[%s] %s", self.channel_id[:8], line.decode().rstrip())

                # Reap the child process to prevent zombie accumulation.
                # The process may be already dead (stdout pipe closed) or
                # still alive if we broke out due to _running=False.
                try:
                    self._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    # Still alive — deliberate stop path; kill via stop() later
                    pass

                # If _running is False, this was a deliberate stop — exit cleanly
                if not self._running:
                    return

                # Bridge exited while _running is still True — unexpected crash
                restart_count += 1
                if restart_count <= MAX_RESTARTS:
                    _logger.warning(
                        "WhatsApp bridge exited unexpectedly for channel %s (port %s) — "
                        "restarting in %ds (%d/%d)",
                        self.channel_id, self._bridge_port, backoff, restart_count, MAX_RESTARTS,
                    )
                    time.sleep(backoff)
                    backoff *= 2
                else:
                    self._running = False
                    _logger.error(
                        "WhatsApp bridge failed to stay alive after %d restarts for channel %s",
                        MAX_RESTARTS, self.channel_id,
                    )

            except Exception as e:
                _logger.error("WhatsApp bridge error for channel %s: %s", self.channel_id, e)
                restart_count += 1
                if restart_count <= MAX_RESTARTS:
                    _logger.info("Retrying bridge startup for channel %s in %ds (%d/%d)",
                                 self.channel_id, backoff, restart_count, MAX_RESTARTS)
                    time.sleep(backoff)
                    backoff *= 2
                else:
                    self._running = False
                    _logger.error(
                        "WhatsApp bridge failed to start after %d attempts for channel %s",
                        MAX_RESTARTS + 1, self.channel_id,
                    )

    def stop(self):
        if not self._running:
            return
        self._running = False
        if self._dispatcher:
            self._dispatcher.shutdown()
            self._dispatcher = None

        from backend.event_stream import event_stream
        if self._approval_required_handler:
            event_stream.off('approval_required', self._approval_required_handler)
        if self._approval_resolved_handler:
            event_stream.off('approval_resolved', self._approval_resolved_handler)
        if self._llm_thinking_handler:
            event_stream.off('llm_thinking', self._llm_thinking_handler)

        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _logger.error(
                    "WhatsApp bridge did not finish graceful shutdown for channel %s — forcing exit",
                    self.channel_id,
                )
                self._process.kill()
                self._process.wait(timeout=5)
        self._process = None
        _logger.info("WhatsApp channel %s stopped", self.channel_id)

    def _group_reply_allowed(self, db, agent, group, session_id, texts, *, before_id=None):
        decision = decide_group_reply(db, agent, session_id, texts, before_id=before_id,
                                      member_names=self._group_members.names(group))
        if decision.warning and decision != self.last_group_decision:
            _logger.warning("WhatsApp channel %s: %s", self.channel_id, decision.warning)
        self.last_group_decision = decision
        return decision.reply

    def _allow_buffered_group(self, ctx, first_id, last_id):
        """Recheck access and classify the whole saved burst once at buffer expiry."""
        from models.db import db

        group = ctx.external_user_id
        channel = db.get_channel(self.channel_id)
        if not channel or not channel.get('enabled'):
            return False
        agent_id = self._media_agent('', True, group + '@g.us', '')
        if not agent_id or db.get_session_id(agent_id, group, self.channel_id) != ctx.session_id:
            return False
        agent = db.get_agent(agent_id)
        if (not agent or not agent.get('enabled') or agent.get('dm_only')
                or not db.is_session_bot_enabled(ctx.session_id, agent_id=agent_id)):
            return False
        rows = db.get_messages_between(ctx.session_id, first_id - 1, last_id, agent_id=agent_id)
        burst = [row for row in rows if row['role'] == 'user'
                 and 'whatsapp_group_direct' in (row.get('metadata') or {})]
        if not burst:
            return False
        if any(row['metadata']['whatsapp_group_direct'] for row in burst):
            return True
        if any(row['metadata'].get('whatsapp_group_other') for row in burst):
            return False
        if requires_group_mention(agent):
            return False
        return self._group_reply_allowed(db, agent, group, ctx.session_id,
                                         [row['content'] for row in burst], before_id=first_id)

    def handle_callback(self, payload: dict):
        """Process incoming message POSTed by the sidecar."""
        from backend.agent_runtime import agent_runtime
        from backend.slash_commands import parse_command
        from models.db import db
        from backend.event_stream import event_stream

        # Bridge status push — cache + broadcast, no message processing
        if payload.get('event') == 'status':
            status = payload.get('status') or 'disconnected'
            _logger.info("WhatsApp bridge status for channel %s: %s", self.channel_id, status)
            self._last_bridge_status = status
            event_stream.emit('whatsapp_bridge_status', {
                'agent_id': self.agent_id,
                'channel_id': self.channel_id,
                'status': status,
            })
            return

        if payload.get('event') == 'outbound_status':
            status = payload.get('status') or 'unknown'
            _logger.info(
                'WhatsApp outbound status: correlation_id=%s status=%s retry=%s reason=%s',
                payload.get('correlation_id'), status,
                payload.get('retry_count', 0), payload.get('reason', ''),
            )
            event_stream.emit('whatsapp_outbound_status', {
                'agent_id': self.agent_id,
                'channel_id': self.channel_id,
                **payload,
            })
            if (status == 'failed' and payload.get('terminal')
                    and payload.get('reachout_timelocked')):
                if self._dispatcher:
                    self._dispatcher.pause_for_restriction(
                        payload.get('reachout_enforcement_ends'),
                        payload.get('reachout_enforcement_type'),
                    )
                self._record_reachout_restriction(payload, db, event_stream)
            return

        # Handle button reply (approval flow)
        button_id = payload.get('button_id', '')
        if button_id:
            _logger.info("WhatsApp button reply: %s (channel %s)", button_id, self.channel_id)
            parts = button_id.split(':', 1)
            if len(parts) == 2 and parts[0] in ('approve', 'reject'):
                from backend.agent_runtime.approval import approval_registry
                approval_registry.resolve(parts[1], parts[0], resolved_by='user:whatsapp')
            return

        sender = payload.get('from', '')
        jid = payload.get('jid') or sender  # full WhatsApp JID for replies
        is_group = payload.get('is_group', False)
        bot_mentioned = payload.get('bot_mentioned', False)
        quoted_is_bot = payload.get('quoted_is_bot', False)
        push_name = payload.get('pushName') or ''
        group_name = payload.get('group_name') or ''
        quoted_sender = payload.get('quoted_sender') or ''
        quoted_sender_name = payload.get('quoted_sender_name') or ''

        # WhatsApp Status updates and Channel newsletters are broadcasts, not
        # direct user messages. Routing them can create synthetic conversations
        # or capture newsletter IDs as unassigned shared-channel senders.
        if _is_non_conversational_broadcast(sender, jid):
            _logger.info("WhatsApp broadcast/newsletter dropped (channel %s)",
                         self.channel_id)
            return

        # Reply through the exact namespace used by the inbound conversation.
        # Baileys may also resolve the peer's alternate PN/LID identity; retain it
        # for diagnostics and persist both identities across restarts.
        alt_jid = payload.get('alt_jid') or ''
        alt_sender = payload.get('alt_sender') or ''
        if is_group:
            self._remember_jid_route(jid.split('@')[0], jid)
        elif sender and jid:
            self._remember_jid_route(sender, jid, alt_jid)
        if not is_group and jid.endswith('@lid'):
            _logger.info(
                "WhatsApp LID DM route: primary_namespace=%s alternate_namespace=%s channel=%s",
                self._jid_namespace(jid), self._jid_namespace(alt_jid), self.channel_id)
        text = strip_system_tags(payload.get('text', ''))
        image_data = payload.get('image')
        audio_data = payload.get('audio')
        video_data = payload.get('video')
        document_data = payload.get('document')
        location_data = _normalize_location_payload(payload.get('location'))
        quoted_text = payload.get('quoted_text')
        quoted_message = payload.get('quoted_message')
        quoted_context = _format_quoted_context(
            quoted_text, quoted_message, quoted_is_bot,
            quoted_sender_name, quoted_sender, is_group=is_group)

        preview = redact_decision_text(text or '') if is_group else (text or '')
        _logger.info(
            "WhatsApp callback: sender=%s jid=%s group=%s mentioned=%s quoted_bot=%s text=%r",
            sender, jid, is_group, bot_mentioned, quoted_is_bot,
            preview[:60])

        # Determine message type for debug listener
        msg_type = payload.get('type') or 'text'
        if payload.get('image'):
            msg_type = 'image'
        elif payload.get('audio'):
            msg_type = 'audio'
        elif payload.get('video'):
            msg_type = 'video'
        elif payload.get('document'):
            msg_type = 'document'
        elif payload.get('sticker'):
            msg_type = 'sticker'
        elif location_data:
            msg_type = 'location'

        # Resolve before emitting diagnostics so the listener can report the route
        # outcome while still showing messages that are ultimately dropped.
        agent_id = self._resolve_agent(sender, is_group, jid, alt_sender,
                                       payload=payload)
        from datetime import datetime, timezone
        server_timestamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        event_stream.emit('whatsapp_inbound', {
            'channel_id': self.channel_id,
            'channel_name': self.config.get('name', self.channel_id),
            'message_id': payload.get('message_id') or '',
            'sender': sender,
            'jid': jid,
            'jid_namespace': self._jid_namespace(jid),
            'alt_sender': alt_sender,
            'alt_jid': alt_jid,
            'alt_jid_namespace': self._jid_namespace(alt_jid),
            'is_group': is_group,
            'push_name': push_name,
            'group_name': group_name,
            'text': preview[:200],
            'text_length': len(text or ''),
            'type': msg_type,
            'content_type': payload.get('content_type') or msg_type,
            'wrapper_types': payload.get('wrapper_types') or [],
            'payload_keys': payload.get('payload_keys') or [],
            'message_timestamp': payload.get('message_timestamp'),
            'server_timestamp': server_timestamp,
            # Keep timestamp for older listener clients.
            'timestamp': server_timestamp,
            'bot_mentioned': bot_mentioned,
            'quoted': bool(quoted_message or quoted_text),
            'quoted_is_bot': quoted_is_bot,
            'quoted_sender': quoted_sender,
            'quoted_sender_name': quoted_sender_name,
            'quoted_type': (quoted_message or {}).get('type')
                if isinstance(quoted_message, dict) else '',
            'route_status': 'matched' if agent_id else 'unmatched',
            'routed_agent_id': agent_id or '',
            'reply_jid': self._jid_map.get(sender, jid) if not is_group else jid,
            'fallback_jid': self._alternate_jids.get(sender, '') if not is_group else '',
        })

        if not agent_id:
            _logger.info("WhatsApp message dropped (no route): sender=%s is_group=%s jid=%s",
                         sender, is_group, jid)
            return

        # dm_only agents reject every group message before any further processing,
        # including @mentions, replies, and slash commands.
        agent = db.get_agent(agent_id)
        if _reject_group_for_agent(agent, is_group):
            _logger.info("WhatsApp group message dropped (agent dm_only): agent=%s sender=%s text=%s",
                         agent_id, sender, preview[:80])
            return

        # Allowlist check — groups use group ID, DMs use individual user ID.
        # Runs before the mention gate so that any activity in an unapproved
        # group surfaces a pending approval request in the channel modal.
        if not self._gate_sender(sender, is_group, jid, text, push_name, payload):
            return

        addressed_to_bot = bot_mentioned or quoted_is_bot
        accept_group_messages = is_group and not requires_group_mention(agent)
        other_mentioned = is_group and payload.get('other_mentioned') is True
        if is_group:
            group = jid.split('@')[0]
            self._group_members.remember(group, sender, push_name)
            if not quoted_is_bot:
                self._group_members.remember(group, quoted_sender, quoted_sender_name)
        if accept_group_messages and not addressed_to_bot and not other_mentioned:
            # Match only the sender's own text, before adding quotes or attachment
            # markers. Keep the result in the existing burst metadata, not a roster.
            matches = payload.get('group_member_names')
            names = self._group_members.names(group)
            if isinstance(matches, list):
                names.extend(matches[:64])
            other_mentioned = addresses_member(text, names, agent.get('name') or agent_id)
        if is_group and not addressed_to_bot and not accept_group_messages:
            _logger.info("WhatsApp group message dropped (not mentioned): sender=%s text=%s", sender, preview[:80])
            return

        # Strip the @mention tag from the message text
        if bot_mentioned and text:
            text = re.sub(r'@\d+', '', text).strip()

        image_url = None
        caption = text.strip()[:500]
        image_bytes = audio_bytes = video_bytes = document = None
        if image_data or audio_data or video_data or document_data:
            limits = media_limits(db)
            cfg = db.get_agent_attachment_config(agent_id)
            # At most one media item per message. Recheck type and agent
            # limits even for callbacks from older bridges.
            if image_data:
                image_bytes = _decode_media_bytes(image_data, file_limit(limits, 'image', cfg))
                if image_bytes and agent and agent.get('vision_enabled'):
                    image_url = vision_image_url(image_bytes)
                text = text or ('[Image]' if image_bytes else '[Image skipped]')
            elif audio_data:
                audio_bytes = _decode_media_bytes(audio_data, file_limit(limits, 'audio', cfg))
                text = text or ('[Audio]' if audio_bytes else '[Audio skipped]')
            elif video_data:
                video_bytes = _decode_media_bytes(video_data, file_limit(limits, 'video', cfg))
                text = text or ('[Video]' if video_bytes else '[Video skipped]')
            elif document_data:
                document = _decode_document_payload(document_data, file_limit(limits, 'document', cfg))
                if document and not text:
                    text = '[Document]'
        if payload.get('document_download_failed') and not text:
            text = '[Document download failed]'

        if not text:
            text = _media_download_failed_text(payload)

        if location_data and not text:
            text = _format_location_text(location_data)

        # A mention by itself can call attention to a request we stored silently.
        if accept_group_messages and bot_mentioned and not text and not image_url:
            text = '[Mentioned you without additional text. Refer to the recent group conversation.]'

        if not text and not image_url and not quoted_context:
            _logger.info("WhatsApp message dropped (no usable content): sender=%s", sender)
            return

        # Keep group slash commands raw so the runtime can detect them before
        # adding the sender context that normal group messages require.
        group_command = is_group and parse_command(text)
        # Commands like /clear must still be explicitly directed at this bot.
        if group_command and not addressed_to_bot:
            return

        # Prepend group/sender context (groups) or reply context (DMs).
        final_text = text
        if is_group and not group_command:
            final_text = _wrap_group_message(
                text, group_name, push_name, sender,
                quoted_text, quoted_is_bot,
                quoted_sender_name, quoted_sender, quoted_message)
        elif not is_group and quoted_context:
            final_text = f"{quoted_context}\n{text}"

        # For group messages, anchor the session to the group ID so all
        # participants share a single session.  Individual DMs keep the
        # sender as the external_user_id.
        if is_group:
            group_id = jid.split('@')[0] if '@' in jid else jid
            session_user_id = group_id
            # Map group_id → sender JID so that _do_send (including the
            # buffered worker path where external_user_id is the group_id)
            # can resolve the correct individual JID for replies.
            self._jid_map[group_id] = jid
        else:
            session_user_id = sender

        session_id = db.get_or_create_session(agent_id, session_user_id, self.channel_id)

        # Persist media to disk so attachment tools can access the original bytes.
        attachment_info = None
        if image_bytes:
            attachment_info = self._save_image_attachment(
                session_id, sender, image_bytes,
                image_data.get('mimetype') or 'image/jpeg', agent_id=agent_id, caption=caption)
        elif audio_bytes:
            attachment_info = self._save_audio_attachment(
                session_id, sender, audio_bytes, audio_data.get('mimetype') or 'audio/ogg',
                agent_id=agent_id, caption=caption)
        elif video_bytes:
            video_mime = video_data.get('mimetype') or 'video/mp4'
            attachment_info = self._save_document_attachment(
                session_id, sender, video_bytes, video_mime,
                f"video{mimetypes.guess_extension(video_mime.split(';')[0].strip()) or '.mp4'}",
                agent_id=agent_id, caption=caption, file_type='video')
        elif document:
            attachment_info = self._save_document_attachment(
                session_id, sender, document['bytes'], document['mime_type'],
                document['filename'], agent_id=agent_id, caption=caption)

        # Release raw media before agent execution, which can outlive the
        # HTTP callback by minutes. Only metadata and the vision input remain.
        for key in ('image', 'audio', 'video', 'document'):
            payload.pop(key, None)
        del image_data, audio_data, video_data, document_data
        del image_bytes, audio_bytes, video_bytes, document

        # Append the standard marker only after persistence succeeds. This keeps
        # paths and attachment IDs truthful and makes captionless PDFs usable.
        if attachment_info:
            try:
                marker = _format_attachment_marker(attachment_info)
            except Exception:
                # A malformed attachment record must never swallow the message itself.
                _logger.exception("WhatsApp attachment marker failed (session %s)", session_id)
            else:
                final_text = f"{final_text}\n{marker}" if final_text else marker

        start_turn = db.is_session_bot_enabled(session_id, agent_id=agent_id)
        buffer_group = (accept_group_messages and not group_command
                        and agent and (agent.get('message_buffer_seconds') or 0) > 0)
        if start_turn and is_group and not addressed_to_bot:
            if not agent or not agent.get('enabled'):
                start_turn = False
            elif not buffer_group:
                start_turn = not other_mentioned and self._group_reply_allowed(
                    db, agent, session_user_id, session_id, [final_text])

        if not start_turn:
            _logger.info("WhatsApp message stored without a turn for session %s", session_id)
            stored = final_text or text or '[Attachment]'
            stored_meta = {'whatsapp_group_passive': True} if is_group else None
            if other_mentioned:
                stored_meta['whatsapp_group_other'] = True
            message_id = db.add_chat_message(
                session_id, 'user', stored, agent_id=agent_id, metadata=stored_meta,
            )
            message_id = message_id if type(message_id) in (int, str) else None
            from models.chatlog import chatlog_manager
            chatlog_manager.get(agent_id, session_id).append({
                'type': 'user', 'session_id': session_id, 'content': stored,
                'sender_id': session_user_id, 'message_id': message_id, 'metadata': stored_meta,
            })
            from backend.event_stream import event_stream
            event_stream.emit('message_received', {
                'agent_id': agent_id, 'session_id': session_id,
                'external_user_id': session_user_id, 'channel_id': self.channel_id,
                'message': stored, 'message_id': message_id, 'role': 'user',
            })
            return

        _logger.info("WhatsApp message received from %s (channel %s)", sender, self.channel_id)
        inbound_metadata = {"channel_message_id": str(payload.get("message_id") or ""),
                            "is_reply": bool(quoted_message or quoted_text or quoted_is_bot or quoted_sender)}
        if attachment_info:
            inbound_metadata["attachment_info"] = attachment_info
        options = {}
        if is_group and not group_command and (addressed_to_bot or buffer_group):
            inbound_metadata['whatsapp_group_direct'] = bool(addressed_to_bot)
        if other_mentioned:
            inbound_metadata['whatsapp_group_other'] = True
        if buffer_group:
            inbound_metadata['whatsapp_group_passive'] = not addressed_to_bot
            options['buffer_gate'] = self._allow_buffered_group
        result = agent_runtime.handle_message(
            agent_id, session_user_id, final_text, self.channel_id,
            image_url=image_url, metadata=inbound_metadata, **options,
        )
        if result.get('buffered'):
            _logger.info("WhatsApp message buffered for %s (session %s)", sender, session_id)
            return

        # Cancel any pending debounced typing timer so it doesn't fire
        # after the response is sent (would show a phantom "typing" indicator).
        self._clear_typing(sender)

        response = result.get('response') or ''
        if response and response != "(No response)":
            # Use the session identity for delivery. Group slash commands need
            # the group recipient rather than the participant who issued them.
            response_recipient = session_user_id if is_group else sender
            self.send_message(response_recipient, response, session_id=session_id)
        else:
            # No message will follow — actively clear any composing presence
            # shown during the thinking phase.
            self.send_typing(sender, state='paused')

        event_stream.emit('message_sent', {
            'channel_type': 'whatsapp',
            'channel_id': self.channel_id,
            'external_user_id': sender,
            'message': response,
        })

    def _save_image_attachment(self, session_id: str, external_user_id: str,
                               image_bytes: bytes, mime_type: str,
                               agent_id: Optional[str] = None, caption: str = '') -> Optional[Dict[str, Any]]:
        ext = {
            'image/jpeg': '.jpg', 'image/png': '.png',
            'image/webp': '.webp', 'image/gif': '.gif',
        }.get(mime_type, '.jpg')
        return self._save_document_attachment(
            session_id, external_user_id, image_bytes, mime_type, f"whatsapp{ext}",
            agent_id=agent_id, caption=caption, file_type='photo')

    def _save_audio_attachment(self, session_id: str, external_user_id: str,
                               audio_bytes: bytes, mime_type: str,
                               agent_id: Optional[str] = None, caption: str = '') -> Optional[Dict[str, Any]]:
        ext = {
            'audio/ogg': '.ogg', 'audio/ogg; codecs=opus': '.ogg',
            'audio/mpeg': '.mp3', 'audio/mp4': '.m4a',
            'audio/wav': '.wav', 'audio/webm': '.webm',
        }.get(mime_type, '.ogg')
        return self._save_document_attachment(
            session_id, external_user_id, audio_bytes, mime_type, f"whatsapp_voice{ext}",
            agent_id=agent_id, caption=caption, file_type='voice')

    def _save_document_attachment(self, session_id: str, external_user_id: str,
                                  document_bytes: bytes, mime_type: str,
                                  original_filename: str,
                                  agent_id: Optional[str] = None,
                                  file_type: str = 'document', caption: str = '') -> Optional[Dict[str, Any]]:
        """Use the same atomic quota check as Telegram and Discord."""
        from models.db import db
        agent_id = agent_id or self.agent_id
        kind = {'photo': 'image', 'voice': 'audio'}.get(file_type, file_type)
        try:
            return save_attachment(
                db, data=document_bytes, agent_id=agent_id, session_id=session_id,
                user_id=external_user_id, channel_id=self.channel_id, channel_type='whatsapp',
                kind=kind, file_type=file_type, mime_type=mime_type,
                name=_sanitize_attachment_filename(original_filename), description=caption or None)
        except Exception:
            _logger.exception("Failed to persist WhatsApp attachment for %s", agent_id)
            return None

    def _clear_typing(self, external_user_id: str):
        """Cancel any pending typing debounce timer and suppress late
        llm_thinking events (dispatched async, they can outlive the turn)
        so no phantom composing fires around an outbound send."""
        with self._typing_lock:
            pending = self._typing_timer.pop(external_user_id, None)
            if pending:
                pending.cancel()
            self._typing_suppress_until[external_user_id] = time.monotonic() + 10.0

    def send_typing(self, external_user_id: str, state: str = 'composing'):
        """Send composing/paused presence to the given user."""
        to = self._jid_map.get(external_user_id, external_user_id)
        try:
            self._bridge_post('/typing', {'to': to, 'state': state})
        except Exception as e:
            _logger.warning("WhatsApp typing indicator failed for %s: %s", external_user_id, e)

    def send_message_buffered(self, external_user_id: str, text: str,
                              session_id: str = None):
        """Suppress intermediate agent output; WhatsApp delivers final responses only."""
        _logger.debug(
            "Suppressing WhatsApp intermediate output for channel %s", self.channel_id)

    def sends_later(self) -> bool:
        return bool(self._dispatcher)

    def send_message(self, external_user_id: str, text: str,
                     session_id: str = None):
        """Queue final output and absorb pending intermediate messages."""
        if self._dispatcher:
            self._dispatcher.enqueue(
                external_user_id, text, session_id=session_id, is_final=True)
            return
        super().send_message(external_user_id, text, session_id=session_id)

    def get_qr(self) -> dict:
        """Fetch QR code data from the bridge."""
        try:
            resp = requests.get(f"http://127.0.0.1:{self._bridge_port}/qr", timeout=5)
            return resp.json()
        except Exception as e:
            return {'status': 'disconnected', 'error': str(e)}

    def get_bridge_status(self) -> dict:
        """Return live bridge status, falling back to the last valid push.

        Status callbacks can be missed or arrive during a transient reconnect, so
        the cached value must not permanently override the sidecar's current
        state.  A failed probe is non-destructive: retain the last known status
        rather than turning a temporary HTTP failure into a false disconnect.
        """
        try:
            resp = requests.get(f"http://127.0.0.1:{self._bridge_port}/status", timeout=5)
            resp.raise_for_status()
            live_status = resp.json().get('status')
            if live_status in ('connected', 'qr_pending', 'disconnected'):
                self._last_bridge_status = live_status
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            pass

        return {'status': self._last_bridge_status or 'disconnected'}

    def _do_send(self, external_user_id: str, text: str,
                 session_id: Optional[str] = None,
                 _inter_chunk_seconds: float = 0.0):
        # Prefer the exact inbound JID, including @lid. Persisted routes restore
        # this mapping for delayed agent/tool sends after a process restart.
        to = self._jid_map.get(external_user_id, external_user_id)
        alternate_jid = self._alternate_jids.get(external_user_id)
        from_map = external_user_id in self._jid_map
        _logger.info(
            "WhatsApp outbound route: primary_namespace=%s alternate_namespace=%s "
            "persisted=%s channel=%s",
            self._jid_namespace(to), self._jid_namespace(alternate_jid or ''),
            from_map, self.channel_id)
        # Format text for WhatsApp (already formatted by dispatcher; safe no-op
        # for bypass calls like pairing/approval failures).
        text = _whatsapp_format(text)
        # Every send path ends here — clear typing state so no phantom indicator
        # survives the send.
        self._clear_typing(external_user_id)
        chunks = _split_message(text)
        for i, chunk in enumerate(chunks):
            # Inter-chunk pacing: insert a short gap between 4096-char splits
            # so one answer is not emitted as a zero-gap burst.
            if i > 0 and _inter_chunk_seconds > 0:
                time.sleep(_inter_chunk_seconds)
            correlation_id = uuid.uuid4().hex
            payload = {
                'to': to,
                'text': chunk,
                'correlation_id': correlation_id,
            }
            if session_id:
                payload['session_id'] = session_id
            if self._bridge_send_retry(payload, external_user_id):
                _logger.info(
                    "WhatsApp outbound accepted: correlation_id=%s channel=%s",
                    correlation_id, self.channel_id)
        # Actively clear any lingering composing presence on the recipient
        self.send_typing(external_user_id, state='paused')
        from backend.event_stream import event_stream
        event_stream.emit('message_sent', {
            'channel_type': 'whatsapp',
            'channel_id': self.channel_id,
            'external_user_id': external_user_id,
            'message': text,
        })

    def _do_send_file(self, external_user_id: str, file_path: str,
                      caption: Optional[str] = None,
                      mime_type: Optional[str] = None) -> bool:
        """Send a file to a WhatsApp user via the bridge.

        Returns True on success, False on failure (missing file, too large, etc).
        """
        # 1. Validate file exists and is readable
        if not os.path.isfile(file_path) or not os.access(file_path, os.R_OK):
            _logger.error("File not found or not readable: %s", file_path)
            return False

        # 2. Check WhatsApp file size limit: 100 MB for documents
        file_size = os.path.getsize(file_path)
        max_size = 100 * 1024 * 1024  # 100 MB
        if file_size > max_size:
            _logger.error("File too large: %s bytes (max %s)", file_size, max_size)
            return False

        # 3. Resolve JID
        to = self._jid_map.get(external_user_id, external_user_id)

        # 4. Strip markdown from caption (WhatsApp uses plain text)
        if caption:
            caption = _whatsapp_format(caption)

        # 5. Submit through the bridge delivery lifecycle. A successful HTTP
        # response means Baileys accepted the attachment; delivery is confirmed
        # later through whatsapp_outbound_status callbacks.
        correlation_id = uuid.uuid4().hex
        self._clear_typing(external_user_id)
        try:
            result = self._bridge_post('/send-file', {
                'to': to,
                'filePath': file_path,
                'caption': caption,
                'mimeType': mime_type,
                'correlation_id': correlation_id,
            })
            status = result.get('status')
            if status != 'accepted':
                _logger.error(
                    "WhatsApp file was not accepted for %s: status=%s correlation_id=%s",
                    external_user_id, status, correlation_id)
                return False
            _logger.info(
                "WhatsApp file accepted for %s (channel %s): correlation_id=%s "
                "message_id=%s file=%s",
                external_user_id, self.channel_id, correlation_id,
                result.get('message_id'), file_path)
        except Exception as e:
            _logger.error("WhatsApp file send failed to %s: %s", external_user_id, e)
            return False
        finally:
            self.send_typing(external_user_id, state='paused')

        # 6. Report queue acceptance without claiming confirmed delivery.
        from backend.event_stream import event_stream
        event_stream.emit('message_sent', {
            'channel_type': 'whatsapp',
            'channel_id': self.channel_id,
            'external_user_id': external_user_id,
            'message': f"[File: {os.path.basename(file_path)}]",
            'status': 'accepted',
            'correlation_id': correlation_id,
            'message_id': result.get('message_id'),
        })
        return True

    def _bridge_send_retry(self, payload: dict, external_user_id: str,
                           max_attempts: int = 4, delay: float = 3.0) -> bool:
        """POST /send, retrying while the bridge is momentarily not connected.

        A 503 (bridge reports not-connected) or a connection error means the
        message was NOT sent — so retrying is duplicate-safe. The bridge
        normally reconnects within a few seconds (creds are preserved), so a
        short bounded retry keeps replies from being silently lost during a
        transient reconnect — the root cause of "agent replied but nothing
        arrived in WhatsApp". Read timeouts are NOT retried (the send may have
        gone through, and retrying could duplicate the message).
        """
        for attempt in range(1, max_attempts + 1):
            try:
                self._bridge_post('/send', payload)
                return True
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 503 and attempt < max_attempts:
                    _logger.warning(
                        "WhatsApp bridge not connected (503) sending to %s — retry %d/%d",
                        external_user_id, attempt, max_attempts - 1)
                    time.sleep(delay)
                    continue
                _logger.error("WhatsApp send failed to %s: %s", external_user_id, e)
                return False
            except requests.exceptions.ConnectionError as e:
                if attempt < max_attempts:
                    _logger.warning(
                        "WhatsApp bridge connection error sending to %s — retry %d/%d: %s",
                        external_user_id, attempt, max_attempts - 1, e)
                    time.sleep(delay)
                    continue
                _logger.error("WhatsApp send failed to %s: %s", external_user_id, e)
                return False
            except Exception as e:
                _logger.error("WhatsApp send failed to %s: %s", external_user_id, e)
                return False
        return False

    def _record_reachout_restriction(self, payload: dict, db, event_stream) -> None:
        """Persist a deduplicated restriction warning in the originating session."""
        session_id = payload.get('session_id')
        if not session_id or self.get_channel_type() not in ('whatsapp', 'whatsapp_shared'):
            return
        session = db.get_session_with_details(session_id)
        if not session:
            _logger.warning('Ignoring WhatsApp restriction callback for unknown session %s', session_id)
            return
        if session.get('channel_id') != self.channel_id:
            _logger.warning('Ignoring WhatsApp restriction callback for channel mismatch: %s', session_id)
            return
        session_agent_id = session.get('agent_id')
        if (self.get_channel_type() == 'whatsapp'
                and session_agent_id != self.agent_id):
            _logger.warning('Ignoring WhatsApp restriction callback for agent mismatch: %s', session_id)
            return
        if not session_agent_id:
            _logger.warning('Ignoring WhatsApp restriction callback without session agent: %s', session_id)
            return
        enforcement_type = payload.get('reachout_enforcement_type') or 'unknown enforcement'
        ends = payload.get('reachout_enforcement_ends') or 'an unknown time'
        restriction_key = f'{enforcement_type}|{ends}'
        content = (
            '[SYSTEM/whatsapp-restriction] WhatsApp sending is temporarily restricted '
            f'for this account ({enforcement_type}). Sending may resume after {ends}.'
        )
        for message in db.get_session_messages(session_id, limit=100, agent_id=session_agent_id):
            metadata = message.get('metadata') or {}
            if metadata.get('whatsapp_restriction_key') == restriction_key:
                return
        metadata = {
            'whatsapp_restriction_key': restriction_key,
            'reachout_enforcement_type': enforcement_type,
            'reachout_enforcement_ends': ends,
            'correlation_id': payload.get('correlation_id'),
        }
        db.add_chat_message(session_id, 'system', content, agent_id=session_agent_id,
                            metadata=metadata)
        _logger.warning(
            'WhatsApp reach-out restriction in session %s: type=%s ends=%s',
            session_id, enforcement_type, ends,
        )
        event_stream.emit('whatsapp_restriction_warning', {
            'agent_id': session_agent_id,
            'channel_id': self.channel_id,
            'session_id': session_id,
            'content': content,
            'metadata': metadata,
        })

    def _bridge_post(self, path: str, payload: dict):
        resp = requests.post(
            f"http://127.0.0.1:{self._bridge_port}{path}",
            json=payload,
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()
