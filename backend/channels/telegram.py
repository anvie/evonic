"""Telegram channel implementation using python-telegram-bot."""

import base64
import logging
import os
import re
import time
import threading
from typing import Dict, Any, Optional, Tuple
from backend.channels.base import BaseChannel, strip_system_tags, unique_attachment_path
from backend.channels.text_utils import sanitize_filename as _sanitize_filename, human_size as _human_size

_logger = logging.getLogger(__name__)

# Tool-call notification timing: coalesce a burst of calls into one line, and
# retry after this interval while a reply is still streaming into the chat.
_TOOL_NOTIFY_WINDOW = 5.0
_TOOL_NOTIFY_RETRY = 1.0


_TG_FILE_TYPE_DEFAULT_MIME = {
    'voice': 'audio/ogg',
    'video_note': 'video/mp4',
    'sticker': 'image/webp',
    'animation': 'video/mp4',
}


_IMAGE_DOC_MIMES = frozenset({'image/jpeg', 'image/png', 'image/webp'})


def _has_image_document(message) -> bool:
    """Return True when the Telegram message carries an image-mime document.

    Image-mime documents are routed exclusively through the photo / vision
    pipeline; this helper lets the non-photo path skip them cleanly without
    relying on side-effects from a sibling branch.
    """
    doc = getattr(message, 'document', None)
    if not doc:
        return False
    return getattr(doc, 'mime_type', None) in _IMAGE_DOC_MIMES


def _detect_non_photo_attachment(message) -> Optional[Tuple[str, Optional[str], str, Optional[int], str]]:
    """Inspect a Telegram message for a non-photo attachment.

    Returns (file_id, original_filename, mime_type, size_bytes, file_type) or None.
    """
    candidates = [
        ('document', getattr(message, 'document', None)),
        ('audio', getattr(message, 'audio', None)),
        ('voice', getattr(message, 'voice', None)),
        ('video', getattr(message, 'video', None)),
        ('video_note', getattr(message, 'video_note', None)),
        ('animation', getattr(message, 'animation', None)),
        ('sticker', getattr(message, 'sticker', None)),
    ]
    for file_type, obj in candidates:
        if not obj:
            continue
        file_id = getattr(obj, 'file_id', None)
        if not file_id:
            continue
        original_filename = getattr(obj, 'file_name', None)
        mime_type = getattr(obj, 'mime_type', None) or _TG_FILE_TYPE_DEFAULT_MIME.get(file_type)
        size_bytes = getattr(obj, 'file_size', None)
        if not original_filename:
            # Synthesize a filename from the file_type for media with no name.
            ext = {
                'voice': 'ogg', 'video_note': 'mp4', 'sticker': 'webp',
                'animation': 'mp4', 'audio': 'mp3', 'video': 'mp4',
            }.get(file_type, 'bin')
            original_filename = f"{file_type}.{ext}"
        return file_id, original_filename, mime_type, size_bytes, file_type
    return None


async def _ingest_non_photo_attachment(message, context, agent_id, session_id,
                                       user_id, channel_id, db):
    """Detect, gate, download and persist a non-photo Telegram attachment.

    The helper is the single owner of the non-photo branch: it inspects the
    message exactly once, resolves the agent attachment config exactly once,
    and on rejection it sends its own reply (mirroring legacy behaviour).

    Returns a tuple ``(info_line, rejected)`` where:
      * ``(None, False)``  — no non-photo attachment present (or it is an
                              image-mime document routed to the photo branch);
                              the caller continues with the photo / text flow.
      * ``(info_line, False)`` — attachment persisted; ``info_line`` should be
                                  prepended to the user's text.
      * ``(None, True)`` — the message was rejected (gating, oversize, or
                            download failure). A user-facing reply has already
                            been sent and the caller must ``return`` early.
    """
    # Image-mime documents are owned by the photo / vision branch.
    if _has_image_document(message):
        return None, False
    non_photo = _detect_non_photo_attachment(message)
    if not non_photo:
        return None, False

    file_id, original_filename, mime_type, size_bytes, file_type = non_photo
    cfg = db.get_agent_attachment_config(agent_id)
    if not cfg['enabled']:
        await message.reply_text(
            "Attachments are not enabled for this assistant."
        )
        return None, True
    max_bytes = cfg['max_size_mb'] * 1024 * 1024
    if size_bytes and size_bytes > max_bytes:
        await message.reply_text(
            f"File too large (max {cfg['max_size_mb']}MB)."
        )
        return None, True
    safe = _sanitize_filename(original_filename)
    target_dir = os.path.join('data', 'attachments', agent_id, session_id)
    try:
        target_path = unique_attachment_path(target_dir, safe)
        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(target_path)
    except Exception as e:
        _logger.error(
            "Failed to download attachment %s for agent %s: %s",
            file_id, agent_id, e, exc_info=True,
        )
        try:
            await message.reply_text(
                "Failed to download attachment. Please try again."
            )
        except Exception:
            pass
        return None, True
    real_size = size_bytes or (
        os.path.getsize(target_path) if os.path.isfile(target_path) else 0
    )
    attachment_id = db.save_attachment(
        agent_id=agent_id,
        session_id=session_id,
        filename=os.path.basename(target_path),
        file_path=target_path,
        external_user_id=user_id,
        channel_id=channel_id,
        channel_type='telegram',
        original_filename=original_filename,
        mime_type=mime_type,
        file_type=file_type,
        size_bytes=real_size,
        telegram_file_id=file_id,
    )
    info_line = (
        f"[Attached: {original_filename} "
        f"({mime_type or 'application/octet-stream'}, "
        f"{_human_size(real_size)}) "
        f"id={attachment_id} path={target_path}]"
    )
    if file_type in ('voice', 'audio'):
        agent = db.get_agent(agent_id)
        if agent and agent.get('audio_enabled'):
            info_line += "\nUse the `transcribe_audio` tool to listen to this audio."
    return info_line, False


async def _ingest_photo(message, context, agent_id, session_id, user_id,
                        channel_id, db):
    """Handle photo / image-document messages: vision conversion + optional persist.

    The helper is the single owner of the photo branch: it derives
    ``photo_file_id`` / ``photo_size`` / ``photo_bytes_for_attachment`` exactly
    once and never relies on state set by another branch.

    Returns ``(image_url, info_line)``: either or both may be ``None``.
      * ``image_url`` is a ``data:`` URL when the agent has vision enabled and
        the photo was successfully decoded; ``None`` otherwise.
      * ``info_line`` is the ``[Attached: …]`` line emitted exactly when the
        photo was also persisted as an attachment row. This is the single
        composition point for the photo info-line.
    """
    has_photo = bool(getattr(message, 'photo', None))
    has_image_doc = _has_image_document(message)
    if not (has_photo or has_image_doc):
        return None, None

    # Derive photo identifiers exactly once.
    if has_photo:
        photo = message.photo[-1]
        photo_file_id = photo.file_id
        photo_size = getattr(photo, 'file_size', None)
        photo_mime = 'image/jpeg'
        photo_orig_name = 'photo.jpg'
        photo_file_type = 'photo'
    else:
        doc = message.document
        photo_file_id = doc.file_id
        photo_size = getattr(doc, 'file_size', None)
        photo_mime = doc.mime_type or 'image/jpeg'
        photo_orig_name = doc.file_name or 'image.jpg'
        photo_file_type = 'document'

    image_url = None
    photo_bytes_for_attachment = None

    agent = db.get_agent(agent_id)
    if agent and agent.get('vision_enabled'):
        file = await context.bot.get_file(photo_file_id)
        img_bytes = await file.download_as_bytearray()
        photo_bytes_for_attachment = bytes(img_bytes)
        # Convert to JPEG for consistent LLM input.
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(photo_bytes_for_attachment))
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGB')
        buf = BytesIO()
        img.save(buf, format='JPEG', quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
        image_url = f"data:image/jpeg;base64,{b64}"

    info_line = None
    cfg = db.get_agent_attachment_config(agent_id)
    if cfg['enabled']:
        try:
            max_bytes = cfg['max_size_mb'] * 1024 * 1024
            if photo_size and photo_size > max_bytes:
                _logger.info(
                    "Skipping photo attachment row for agent %s: "
                    "size %s exceeds %s bytes",
                    agent_id, photo_size, max_bytes,
                )
            else:
                safe = _sanitize_filename(photo_orig_name)
                target_dir = os.path.join(
                    'data', 'attachments', agent_id, session_id
                )
                target_path = unique_attachment_path(target_dir, safe)
                if photo_bytes_for_attachment is not None:
                    with open(target_path, 'wb') as f:
                        f.write(photo_bytes_for_attachment)
                else:
                    tg_file = await context.bot.get_file(photo_file_id)
                    await tg_file.download_to_drive(target_path)
                real_size = (
                    photo_size
                    or (os.path.getsize(target_path) if os.path.isfile(target_path) else 0)
                )
                attachment_id = db.save_attachment(
                    agent_id=agent_id,
                    session_id=session_id,
                    filename=os.path.basename(target_path),
                    file_path=target_path,
                    external_user_id=user_id,
                    channel_id=channel_id,
                    channel_type='telegram',
                    original_filename=photo_orig_name,
                    mime_type=photo_mime,
                    file_type=photo_file_type,
                    size_bytes=real_size,
                    telegram_file_id=photo_file_id,
                )
                info_line = (
                    f"[Attached: {photo_orig_name} "
                    f"({photo_mime}, {_human_size(real_size)}) "
                    f"id={attachment_id} path={target_path}]"
                )
        except Exception as e:
            _logger.error(
                "Failed to persist photo attachment for agent %s: %s",
                agent_id, e, exc_info=True,
            )

    return image_url, info_line


def _extract_name(text: str) -> str:
    """Extract a proper name from a self-introduction phrase using LLM.

    e.g. 'my name is amir' → 'Amir', 'nama saya budi' → 'Budi'.
    Falls back to the raw text (title-cased) if LLM call fails.
    """
    try:
        from backend.llm_client import llm_client
        response = llm_client.chat_completion(
            messages=[
                {"role": "system", "content": (
                    "Extract only the person's name from their message. "
                    "Reply with the name only — no other words. "
                    "Capitalize it properly (e.g. 'Amir Oktaviana'). "
                    "If the message contains no name, reply with the original message verbatim."
                )},
                {"role": "user", "content": text},
            ],
            tools=None,
            temperature=0.0,
            enable_thinking=False,
            max_tokens=20,
        )
        if response.get("success"):
            choices = response.get("response", {}).get("choices", [])
            if choices:
                name = choices[0].get("message", {}).get("content", "").strip()
                if name:
                    return name
    except Exception:
        pass
    return text.strip().title()


def _strip_markdown(text: str) -> str:
    """Remove markdown symbols (bold, italic, headers) from text for plain Telegram messages."""
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)  # headers
    text = re.sub(r'\*+', '', text)  # bold/italic
    return text


def _split_message(text: str, max_len: int = 4050) -> list:
    """Split text into chunks that fit within Telegram's 4096 char limit.

    Prefers splitting at paragraph breaks, then line breaks, then spaces.
    """
    if len(text) <= max_len:
        return [text]

    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break

        # Try splitting at paragraph boundary, then line, then space
        split_at = -1
        for sep in ('\n\n', '\n', ' '):
            pos = text.rfind(sep, 0, max_len)
            if pos > 0:
                split_at = pos
                break

        if split_at <= 0:
            split_at = max_len  # hard cut

        chunks.append(text[:split_at])
        text = text[split_at:].lstrip('\n')  # strip leading newlines from next chunk

    return chunks


def _ask_user_view(question_id: str, prompt: dict):
    """Text and inline keyboard for the current step of an ask_user prompt.

    ``prompt`` holds ``questions``, ``step`` and ``answers`` (one
    ``{"selected": [...], "other": None}`` per question). Callback data stays
    within Telegram's 64-byte limit: ``aq:<question_id>:<action>[:<q>[:<o>]]``.
    """
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    questions, step = prompt['questions'], prompt['step']
    q = questions[step]
    selected = prompt['answers'][step]['selected']
    counter = f" ({step + 1}/{len(questions)})" if len(questions) > 1 else ''
    lines = [f"\u2753 {q['header']}{counter}", q['question'], '']
    rows = []
    for oi, opt in enumerate(q['options']):
        star = ' \u2b50 recommended' if opt.get('recommended') else ''
        lines.append(f"{oi + 1}. {opt['label']}{star}")
        if opt.get('description'):
            lines.append(f"   {opt['description']}")
        check = '\u2705 ' if q['multiSelect'] and opt['label'] in selected else ''
        rows.append([InlineKeyboardButton(
            f"{check}{oi + 1}. {opt['label']}", callback_data=f"aq:{question_id}:o:{step}:{oi}")])
    lines.append('')
    if q['multiSelect']:
        lines.append('Select one or more options, then tap Done. Or type a message to answer in your own words.')
        rows.append([InlineKeyboardButton('Done', callback_data=f"aq:{question_id}:d:{step}")])
    else:
        lines.append('Tap an option, or type a message to answer in your own words.')
    rows.append([InlineKeyboardButton('Cancel', callback_data=f"aq:{question_id}:x")])
    return '\n'.join(lines), InlineKeyboardMarkup(rows)


def _actions_keyboard(actions: list):
    """Inline keyboard for channel actions: up to three buttons per row."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from backend.channel_actions import encode_action
    buttons = [InlineKeyboardButton(a['label'], callback_data=encode_action(a)) for a in actions]
    return InlineKeyboardMarkup([buttons[i:i + 3] for i in range(0, len(buttons), 3)])


def _ask_user_summary(answers: list) -> str:
    return 'Answered:\n' + '\n'.join(f"{a['header']}: {a['answer']}" for a in answers)


# How an ask_user prompt's message reads once the question stops waiting
# for a reason other than an answer.
_ASK_USER_CLOSED_TEXT = {
    'dismissed': 'Closed without answering.',
    'replied_in_chat': 'Answered in chat.',
    'cancelled': 'Stopped before answering.',
}


class TelegramChannel(BaseChannel):
    def __init__(self, channel_id: str, agent_id: str, config: Dict[str, Any]):
        super().__init__(channel_id, agent_id, config)
        self._app = None
        self._thread = None
        self._loop = None  # the event loop owned by the polling thread
        self._approval_required_handler = None
        self._approval_resolved_handler = None
        self._tool_executed_handler = None
        self._tool_timers: Dict[str, threading.Timer] = {}
        self._ask_user_required_handler = None
        self._ask_user_resolved_handler = None

    @staticmethod
    def get_channel_type() -> str:
        return 'telegram'

    def get_system_instructions(self) -> Optional[str]:
        return (
            "IMPORTANT — Telegram Formatting Constraint:\n"
            "You are responding via Telegram which uses PLAIN TEXT only. "
            "Markdown formatting (bold, italic, code blocks, headers, bullet lists, "
            "blockquotes, inline code, links) is NOT supported and will appear as "
            "raw symbols, making your response unreadable.\n\n"
            "STRICTLY FOLLOW THESE RULES:\n"
            "- NEVER use markdown symbols: **, *, `, ```, #, -, >, [], ()\n"
            "- Use UPPERCASE for emphasis instead of bold/italic\n"
            "- Use numbered lists (1. 2. 3.) for lists\n"
            "- Use indentation with spaces for structure\n"
            "- Use plain URLs without markdown link syntax\n"
            "- Write code inline with clear labels like \"CODE:\" prefix\n"
            "- NEVER embed images with HTML `<img>` tags or Markdown image embeds "
            "(`![alt](url)`) - Telegram renders them as raw text. To send images or files, "
            "ALWAYS use the `send_file` tool so they arrive as attachments\n"
            "- Keep responses clean and readable in plain text"
        )

    def start(self):
        _logger.info("Telegram channel %s connecting (agent: %s)...", self.channel_id, self.agent_id)
        try:
            from telegram import Update
            from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes
        except ImportError:
            _logger.error("Telegram channel %s: python-telegram-bot not installed", self.channel_id)
            raise RuntimeError("python-telegram-bot not installed. Run: pip install python-telegram-bot")

        bot_token = self.config.get('bot_token', '')
        if not bot_token:
            _logger.error("Telegram channel %s: bot token is missing", self.channel_id)
            raise ValueError("Bot token is required for Telegram channel.")

        from backend.agent_runtime import agent_runtime

        channel_id = self.channel_id
        agent_id = self.agent_id

        async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if not update.message:
                return

            try:
                user_id = str(update.message.chat_id)
                text = strip_system_tags(update.message.text or update.message.caption or '')
                image_url = None

                # Allowlist check with pairing-code auto-approve (mirrors WhatsApp pattern)
                from_user = update.message.from_user
                user_name = None
                if from_user:
                    # Prefer Telegram @username as the identifier; fall back to display name
                    user_name = from_user.username or ' '.join(
                        p for p in [from_user.first_name, from_user.last_name] if p
                    ) or None
                from models.db import db

                # Auto-populate display name from Telegram profile if not yet set.
                # This ensures build_user_identity_context() can inject the user's
                # Telegram name into the agent's LLM context on every turn.
                if from_user and user_name:
                    current_name = db.get_user_display_name(self.channel_id, user_id)
                    if current_name == 'unknown' or current_name == user_id:
                        db.set_user_display_name(self.channel_id, user_id, user_name)

                # Step 1: Fully approved user? (in allowlist AND has name set)
                if db.is_user_allowed(self.channel_id, user_id):
                    if db.needs_name(self.channel_id, user_id):
                        name_candidate = _extract_name(text) if text and text.strip() else ''
                        if name_candidate and len(name_candidate) <= 100:
                            db.set_user_display_name(self.channel_id, user_id, name_candidate)
                            await update.message.reply_text(
                                f"Thanks, {name_candidate}! You're all set. How can I help you today?"
                            )
                        elif text:
                            await update.message.reply_text(
                                "That name is too long. Please share a shorter name (max 100 characters)."
                            )
                        else:
                            await update.message.reply_text(
                                "Please tell me your name to continue (e.g. 'My name is Budi')."
                            )
                        return
                    # User is fully approved — fall through to normal processing
                else:
                    # Step 2: User NOT in allowlist — try pairing-code auto-approve
                    from backend.channels.pairing import extract_pair_code
                    raw_code = extract_pair_code(text) if text else None
                    if raw_code:
                        pending = db.get_pending_approval_by_code(raw_code)
                        if pending:
                            if not pending.get('external_user_id'):
                                db.update_pending_user_id(pending['id'], user_id)
                            approved_user = db.approve_pending_with_name_needed(pending['id'])
                            if approved_user:
                                if db.needs_name(self.channel_id, user_id):
                                    await update.message.reply_text(
                                        "✅ You're now approved! Welcome aboard.\n\n"
                                        "Before we chat, please tell me your name (e.g. 'My name is Budi')."
                                    )
                                else:
                                    await update.message.reply_text(
                                        "✅ You're now approved! Welcome aboard. How can I help you today?"
                                    )
                            return
                        # Unmatched code — fall through so the sender is registered
                        # as a pending approval and stays approvable from the modal.

                    # No live pairing code (or an unmatched one) — make sure the
                    # sender has a pending approval visible in the channel modal.
                    existing = db.get_pending_approvals(self.channel_id)
                    already_pending = any(
                        p.get('external_user_id') == user_id for p in existing
                    )
                    if not already_pending:
                        allowed, pair_code = self._check_allowlist(user_id, user_name)
                        if not allowed and pair_code:
                            await update.message.reply_text(
                                "👋 You're not yet approved to chat here. "
                                "Please ask the administrator for a pairing code, then send it in this chat."
                            )
                    elif raw_code:
                        await update.message.reply_text(
                            "❌ That pairing code is invalid or has expired. "
                            "Please ask the administrator for a new one."
                        )
                    return

                # Establish session_id early — needed for attachment storage paths.
                from models.db import db
                session_id = db.get_or_create_session(agent_id, user_id, channel_id)

                # Detect message shape exactly once. The non-photo and photo
                # helpers are mutually exclusive: image-mime documents are
                # routed through `_ingest_photo` only.
                has_photo = bool(update.message.photo)
                has_image_doc = _has_image_document(update.message)

                # Non-photo attachments (documents, audio, voice, video, etc.).
                non_photo_info, rejected = await _ingest_non_photo_attachment(
                    update.message, context, agent_id, session_id,
                    user_id, channel_id, db,
                )
                if rejected:
                    return

                # Photo / image-document branch: vision conversion + optional
                # attachment persistence. `photo_info` is the single source of
                # the `[Attached: …]` line for photos — never composed twice.
                image_url, photo_info = await _ingest_photo(
                    update.message, context, agent_id, session_id,
                    user_id, channel_id, db,
                )

                # Compose `info_line` once — the two helpers are mutually
                # exclusive by message shape, so at most one is non-None.
                info_line = non_photo_info or photo_info
                if info_line:
                    text = info_line + (f"\n{text}" if text else '')

                # Drop empty updates per legacy behavior.
                if has_photo or has_image_doc:
                    if image_url is None and not text:
                        return
                elif not text:
                    return

                # Check if bot is enabled for this session
                if not db.is_session_bot_enabled(session_id, agent_id=agent_id):
                    stored = text or '[Image]'
                    message_id = db.add_chat_message(session_id, 'user', stored, agent_id=agent_id)
                    message_id = message_id if type(message_id) in (int, str) else None
                    from models.chatlog import chatlog_manager
                    chatlog_manager.get(agent_id, session_id).append({
                        'type': 'user', 'session_id': session_id, 'content': stored,
                        'sender_id': user_id, 'message_id': message_id,
                    })
                    from backend.event_stream import event_stream
                    event_stream.emit('message_received', {
                        'agent_id': agent_id, 'session_id': session_id,
                        'external_user_id': user_id, 'channel_id': channel_id,
                        'message': stored, 'message_id': message_id, 'role': 'user',
                    })
                    return

                # Detect reply/quote: include replied message content as context
                final_text = text
                reply_to = update.message.reply_to_message
                if reply_to is not None:
                    try:
                        # Check if the replied message is from our bot
                        bot_info = await context.bot.get_me()
                        if reply_to.from_user and reply_to.from_user.id == bot_info.id:
                            # Bot message — include as context
                            replied_text = reply_to.text or reply_to.caption or ''
                            if replied_text:
                                final_text = f"[Replying to: {replied_text[:200]}]\n{text}"
                            else:
                                # Replied to a photo/document from bot
                                final_text = f"[Replying to: (media from bot)]\n{text}"
                        elif reply_to.from_user and reply_to.from_user.id == update.message.chat_id:
                            # User replying to their own previous message
                            replied_text = reply_to.text or reply_to.caption or ''
                            if replied_text:
                                final_text = f"[Replying to myself: {replied_text[:200]}]\n{text}"
                    except Exception:
                        pass  # Silently skip if we can't resolve the reply

                result = agent_runtime.handle_message(
                    agent_id, user_id, final_text, channel_id,
                    image_url=image_url,
                    metadata={"channel_message_id": str(update.message.message_id)},
                )
                if result.get('buffered'):
                    return  # message buffered, response will come from the first caller
                response = _strip_markdown(result.get('response') or '')
                if response and response != "(No response)":
                    # Don't quote slash commands — Telegram's reply preview would show the
                    # user's /command text, which is noisy and unnecessary.
                    is_cmd = text.lstrip().startswith('/')
                    reply_kwargs = {} if is_cmd else {'reply_to_message_id': update.message.message_id}
                    for chunk in _split_message(response):
                        await update.message.reply_text(chunk, **reply_kwargs)
                from backend.event_stream import event_stream
                event_stream.emit('message_sent', {
                    'channel_type': 'telegram',
                    'channel_id': channel_id,
                    'external_user_id': user_id,
                    'message': response,
                })
            except Exception as e:
                _logger.error("Error handling message from chat %s: %s",
                              update.message.chat_id, e, exc_info=True)
                try:
                    await update.message.reply_text(
                        "Sorry, an error occurred while processing your message. "
                        "Please try again.")
                except Exception:
                    pass

        self._app = ApplicationBuilder().token(bot_token).build()

        async def handle_error(update: object, context) -> None:
            from telegram.error import Conflict
            if isinstance(context.error, Conflict):
                _logger.warning(
                    "Telegram channel %s: bot token conflict — another bot instance is already "
                    "running with this token. Stopping polling. "
                    "Make sure only one instance uses this bot token.",
                    channel_id,
                )
                self._running = False
                # Stop polling asynchronously so we don't deadlock
                import asyncio
                asyncio.ensure_future(self._app.updater.stop())
            else:
                _logger.error("Telegram error: %s", context.error, exc_info=context.error)

        self._app.add_error_handler(handle_error)

        # Handle text, photos, and image documents (PNG, WebP)
        # Note: we intentionally do NOT exclude COMMAND filter so that
        # slash commands (/clear, /help, /summary) reach our backend handler.
        self._app.add_handler(MessageHandler(
            filters.TEXT
            | filters.PHOTO
            | filters.Document.ALL
            | filters.AUDIO
            | filters.VOICE
            | filters.VIDEO
            | filters.VIDEO_NOTE
            | filters.ANIMATION
            | filters.Sticker.ALL,
            handle_message,
        ))

        # Inline keyboard callback for approval decisions and ask_user prompts
        from telegram.ext import CallbackQueryHandler
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        _ask_user_prompts: dict = {}  # question_id -> {chat_id, message_id, questions, step, answers}

        async def _edit_query_text(query, text):
            try:
                await query.edit_message_text(text)
            except Exception:
                pass

        async def handle_ask_user_callback(query, raw):
            parts = raw.split(':')
            question_id = parts[1] if len(parts) >= 3 else ''
            prompt = _ask_user_prompts.get(question_id)
            if prompt is None:
                await query.answer()
                await _edit_query_text(query, 'This question is no longer open.')
                return
            from backend.ask_user_store import question_registry
            action = parts[2]
            if action == 'x':
                # Pop before resolving so the ask_user_resolved handler skips its edit.
                _ask_user_prompts.pop(question_id, None)
                await query.answer()
                _, error = question_registry.dismiss(question_id)
                await _edit_query_text(
                    query, 'This question is no longer open.' if error else _ASK_USER_CLOSED_TEXT['dismissed'])
                return
            try:
                step = int(parts[3])
            except (IndexError, ValueError):
                await query.answer()
                return
            if step != prompt['step']:
                await query.answer()  # a tap on an earlier step's buttons
                return
            q = prompt['questions'][step]
            selected = prompt['answers'][step]['selected']
            if action == 'o':
                try:
                    label = q['options'][int(parts[4])]['label']
                except (IndexError, ValueError):
                    await query.answer()
                    return
                if q['multiSelect']:
                    if label in selected:
                        selected.remove(label)
                    else:
                        selected.append(label)
                    await query.answer()
                    _, keyboard = _ask_user_view(question_id, prompt)
                    try:
                        await query.edit_message_reply_markup(reply_markup=keyboard)
                    except Exception:
                        pass
                    return
                selected[:] = [label]
            elif action == 'd':
                if not selected:
                    await query.answer('Pick at least one option.')
                    return
            else:
                await query.answer()
                return
            await query.answer()
            prompt['step'] += 1
            if prompt['step'] < len(prompt['questions']):
                text, keyboard = _ask_user_view(question_id, prompt)
                try:
                    await query.edit_message_text(text, reply_markup=keyboard)
                except Exception:
                    pass
                return
            _ask_user_prompts.pop(question_id, None)
            pending, error = question_registry.answer(question_id, prompt['answers'])
            await _edit_query_text(
                query, 'This question is no longer open.' if error else _ask_user_summary(pending.answers))

        async def handle_channel_action_callback(query, raw):
            import asyncio
            from backend.channel_actions import (
                UNAVAILABLE_TEXT, decode_action, dispatch_channel_action,
            )
            decoded = decode_action(raw)
            if decoded is None:
                await query.answer()
                return
            namespace, payload = decoded
            message = query.message
            action_context = {
                'channel_type': 'telegram',
                'channel_id': channel_id,
                'agent_id': agent_id,
                'external_user_id': str(message.chat_id) if message else '',
                'actor_id': str(query.from_user.id) if query.from_user else '',
                'source': 'button',
            }
            ack = await asyncio.to_thread(dispatch_channel_action, namespace, payload, action_context)
            await query.answer()
            if not ack or message is None:
                return
            original = message.text or ''
            text = ack if ack == UNAVAILABLE_TEXT and not original else f"{original}\n\n{ack}"
            await _edit_query_text(query, text)

        async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
            query = update.callback_query
            raw = query.data or ''
            if raw.startswith('aq:'):
                await handle_ask_user_callback(query, raw)
                return
            if raw.startswith('act:'):
                await handle_channel_action_callback(query, raw)
                return
            await query.answer()
            parts = raw.split(':', 1)
            if len(parts) != 2 or parts[0] not in ('approve', 'reject'):
                return
            decision, approval_id = parts[0], parts[1]
            from backend.agent_runtime.approval import approval_registry
            # Pop the pending message BEFORE resolve so the async approval_resolved
            # event handler (fired by run_tool_loop) always sees an empty dict and
            # skips its redundant edit — prevents race between two edit_message_text calls.
            _pending_approval_msgs.pop(approval_id, None)
            success = approval_registry.resolve(approval_id, decision, resolved_by='user:telegram')
            label = 'Approved' if decision == 'approve' else 'Rejected'
            if success:
                await query.edit_message_text(f"{label} by user.")
            else:
                await query.edit_message_text("This approval has already been resolved or expired.")

        self._app.add_handler(CallbackQueryHandler(handle_callback))

        # EventStream listener: send inline keyboard when approval is needed for this channel
        from backend.event_stream import event_stream

        _pending_approval_msgs: dict = {}  # approval_id -> (chat_id, message_id)

        def _on_approval_required(data):
            if not self._is_super_agent_channel():
                return
            if data.get('channel_id') != channel_id:
                return
            user_id = data.get('external_user_id')
            if not user_id:
                return
            approval_id = data.get('approval_id', '')
            tool_name = data.get('tool_name', '')
            info = data.get('approval_info', {})
            reasons = data.get('reasons', [])
            risk = info.get('risk_level', 'medium')
            desc = info.get('description', 'This action requires careful consideration.')
            reasons_str = ', '.join(reasons) if reasons else '-'
            tool_args = data.get('tool_args') or {}
            code_lang = 'bash' if 'script' in tool_args else 'python'
            # Prefer the focused snippet (window centered on the dangerous line with a
            # marker) so the risky code is always visible even when the full script is
            # long. Fall back to head-truncation only when no focus snippet is present.
            code_snippet = info.get('focus_snippet') or ''
            if not code_snippet:
                code_snippet = tool_args.get('script') or tool_args.get('code') or ''
                if code_snippet and len(code_snippet) > 500:
                    code_snippet = code_snippet[:500] + '\n... (truncated)'
            code_block = f"\n\n```{code_lang}\n{code_snippet}\n```" if code_snippet else ''
            source_agent = data.get('source_agent_name')
            header = f"\u26a0\ufe0f Approval Required(agent: {source_agent})" if source_agent else "\u26a0\ufe0f Approval Required"
            text = (
                f"{header}\n"
                f"Tool: {tool_name}\n"
                f"Risk: {risk}\n"
                f"{desc}\n"
                f"Reasons: {reasons_str}"
                f"{code_block}"
            )
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("Approve", callback_data=f"approve:{approval_id}"),
                InlineKeyboardButton("Reject", callback_data=f"reject:{approval_id}"),
            ]])
            try:
                sent_msg = self._run_async(
                    self._app.bot.send_message(
                        chat_id=int(user_id), text=text, reply_markup=keyboard
                    )
                )
                _pending_approval_msgs[approval_id] = (int(user_id), sent_msg.message_id)
            except Exception as e:
                _logger.error("Failed to send approval prompt: %s", e)

        def _on_approval_resolved(data):
            if not self._is_super_agent_channel():
                return
            if data.get('channel_id') != channel_id:
                return
            approval_id = data.get('approval_id', '')
            msg_info = _pending_approval_msgs.pop(approval_id, None)
            if not msg_info:
                return
            chat_id, message_id = msg_info
            timed_out = data.get('timed_out', False)
            decision = data.get('decision', 'reject')
            if timed_out:
                label = 'Timed out — auto-rejected.'
            elif decision == 'approve':
                label = 'Approved.'
            else:
                label = 'Rejected.'
            try:
                self._run_async(
                    self._app.bot.edit_message_text(
                        chat_id=chat_id, message_id=message_id, text=label
                    )
                )
            except Exception:
                pass

        self._approval_required_handler = _on_approval_required
        self._approval_resolved_handler = _on_approval_resolved
        event_stream.on('approval_required', _on_approval_required)
        event_stream.on('approval_resolved', _on_approval_resolved)

        # Typing status listener: send typing indicator on llm_thinking events
        _typing_last_sent: dict = {}  # external_user_id -> timestamp (debounce 3s)

        def _on_llm_thinking(data):
            if data.get('channel_id') != channel_id:
                return
            user_id = data.get('external_user_id')
            if not user_id:
                return
            now = time.time()
            last = _typing_last_sent.get(user_id, 0)
            if now - last < 3:
                return
            _typing_last_sent[user_id] = now
            try:
                self.send_typing(user_id)
            except Exception:
                pass

        self._llm_thinking_handler = _on_llm_thinking
        event_stream.on('llm_thinking', _on_llm_thinking)

        # EventStream listeners: show ask_user questions as inline-keyboard buttons
        def _on_ask_user_required(data):
            if data.get('channel_id') != channel_id:
                return
            user_id = data.get('external_user_id')
            question_id = data.get('question_id')
            questions = data.get('questions') or []
            if not user_id or not question_id or not questions:
                return
            prompt = {
                'chat_id': int(user_id), 'message_id': None, 'questions': questions, 'step': 0,
                'answers': [{'selected': [], 'other': None} for _ in questions],
            }
            _ask_user_prompts[question_id] = prompt
            text, keyboard = _ask_user_view(question_id, prompt)
            try:
                sent_msg = self._run_async(
                    self._app.bot.send_message(chat_id=int(user_id), text=text, reply_markup=keyboard)
                )
                prompt['message_id'] = sent_msg.message_id
            except Exception as e:
                _ask_user_prompts.pop(question_id, None)
                _logger.error("Failed to send ask_user prompt: %s", e)

        def _on_ask_user_resolved(data):
            if data.get('channel_id') != channel_id:
                return
            prompt = _ask_user_prompts.pop(data.get('question_id'), None)
            if not prompt or not prompt['message_id']:
                return
            status = data.get('status')
            if status == 'answered' and data.get('answers'):
                text = _ask_user_summary(data['answers'])
            else:
                text = _ASK_USER_CLOSED_TEXT.get(status, 'This question is no longer open.')
            try:
                self._run_async(
                    self._app.bot.edit_message_text(
                        chat_id=prompt['chat_id'], message_id=prompt['message_id'], text=text
                    )
                )
            except Exception:
                pass

        self._ask_user_required_handler = _on_ask_user_required
        self._ask_user_resolved_handler = _on_ask_user_resolved
        event_stream.on('ask_user_required', _on_ask_user_required)
        event_stream.on('ask_user_resolved', _on_ask_user_resolved)
        # Tool-call notifications — OFF by default. Operator opt-in via the
        # channel config `show_tool_calls: true` (Channel detail → Tool-call
        # notifications); not every deployment wants the internal tool loop
        # echoed into the chat.
        if self.config.get('show_tool_calls', False):
            # Coalesce tool calls in a short window into one compact line, so a
            # 100-tool loop collapses to a handful of messages instead of 100.
            _tool_pending: dict = {}  # external_user_id -> {last, counts, any_error}

            def _tool_busy(user_id: str) -> bool:
                # A reply mid-stream is exactly the state where the outbound
                # buffer still holds coalesced text for this chat.
                with self._buf_lock:
                    return user_id in self._buf or user_id in self._buf_timers

            def _schedule_tool_notify(user_id: str, delay: float):
                old = self._tool_timers.pop(user_id, None)
                if old:
                    old.cancel()
                timer = threading.Timer(delay, _flush_tool_notify, args=[user_id])
                timer.daemon = True
                self._tool_timers[user_id] = timer
                timer.start()

            def _flush_tool_notify(user_id: str):
                self._tool_timers.pop(user_id, None)
                entry = _tool_pending.get(user_id)
                if not entry:
                    return
                if not self._running:
                    # Channel torn down while the line was queued: drop it.
                    _tool_pending.pop(user_id, None)
                    return
                if _tool_busy(user_id):
                    # The reply is still streaming — hold the line and look again
                    # shortly. Never send into the middle of a reply.
                    _schedule_tool_notify(user_id, _TOOL_NOTIFY_RETRY)
                    return
                _tool_pending.pop(user_id, None)
                parts = [f"{name} ({n}x)" for name, n in sorted(entry['counts'].items())]
                icon = '\u26a0\ufe0f' if entry['any_error'] else '\U0001f6e0\ufe0f'
                try:
                    self.send_message(user_id, f"{icon} Tool: {', '.join(parts)}")
                except Exception as e:
                    _logger.error("Failed to send tool notification: %s", e)

            def _on_tool_executed(data):
                if data.get('channel_id') != channel_id:
                    return
                user_id = data.get('external_user_id')
                if not user_id:
                    return
                now = time.time()
                entry = _tool_pending.get(user_id)
                if entry:
                    name = data.get('tool_name', '')
                    entry['counts'][name] = entry['counts'].get(name, 0) + 1
                    entry['any_error'] = entry['any_error'] or data.get('has_error', False)
                    entry['last'] = now
                    return
                _tool_pending[user_id] = {
                    'last': now,
                    'counts': {data.get('tool_name', ''): 1},
                    'any_error': data.get('has_error', False),
                }
                _schedule_tool_notify(user_id, _TOOL_NOTIFY_WINDOW)

            self._tool_executed_handler = _on_tool_executed
            event_stream.on('tool_executed', _on_tool_executed)

        def run_polling():
            import asyncio
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop  # save reference so send_message/send_typing can use it
            try:
                loop.run_until_complete(self._app.initialize())
                loop.run_until_complete(self._app.start())
                loop.run_until_complete(self._app.updater.start_polling())
            except Exception as exc:
                # Check for Telegram Conflict error (another instance using the same token)
                exc_type = type(exc).__name__
                exc_module = type(exc).__module__
                if 'Conflict' in exc_type or (exc_module.startswith('telegram') and 'conflict' in str(exc).lower()):
                    _logger.warning(
                        "Telegram channel %s: bot token conflict — another bot instance is already "
                        "running with this token. Polling will not start. "
                        "Make sure only one instance uses this bot token.",
                        channel_id,
                    )
                else:
                    _logger.error("Telegram channel %s: failed to start polling: %s", channel_id, exc, exc_info=True)
                self._running = False
                loop.close()
                return
            self._running = True
            _logger.info("Telegram channel %s connected and polling (agent: %s)", channel_id, agent_id)
            loop.run_forever()

        self._thread = threading.Thread(target=run_polling, daemon=True)
        self._thread.start()
        self._running = True

    def stop(self):
        if not self._running:
            return
        _logger.info("Telegram channel %s disconnecting...", self.channel_id)
        self._running = False
        from backend.event_stream import event_stream
        if self._approval_required_handler:
            event_stream.off('approval_required', self._approval_required_handler)
        if self._approval_resolved_handler:
            event_stream.off('approval_resolved', self._approval_resolved_handler)
        if self._llm_thinking_handler:
            event_stream.off('llm_thinking', self._llm_thinking_handler)
        if self._ask_user_required_handler:
            event_stream.off('ask_user_required', self._ask_user_required_handler)
        if self._ask_user_resolved_handler:
            event_stream.off('ask_user_resolved', self._ask_user_resolved_handler)
        if self._tool_executed_handler:
            event_stream.off('tool_executed', self._tool_executed_handler)
            self._tool_executed_handler = None
        # A queued tool notification must not fire into a torn-down channel.
        for _timer in list(self._tool_timers.values()):
            _timer.cancel()
        self._tool_timers.clear()
        import asyncio
        loop = self._loop
        if loop and loop.is_running():
            async def _shutdown():
                try:
                    await self._app.updater.stop()
                    await self._app.stop()
                    await self._app.shutdown()
                finally:
                    loop.stop()
            asyncio.run_coroutine_threadsafe(_shutdown(), loop)
        # Wait for the polling thread to exit (up to 10s)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
        _logger.info("Telegram channel %s disconnected", self.channel_id)

    def _run_async(self, coro):
        """Run a coroutine on the bot's event loop from any thread."""
        import asyncio
        if self._loop and self._loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            return future.result(timeout=10)
        # Fallback: loop not ready yet (shouldn't normally happen)
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    def _do_send(self, external_user_id: str, text: str):
        if not self._app:
            raise RuntimeError('the Telegram bot is not connected')
        text = _strip_markdown(text)
        for chunk in _split_message(text):
            self._run_async(self._app.bot.send_message(chat_id=external_user_id, text=chunk))
        from backend.event_stream import event_stream
        event_stream.emit('message_sent', {
            'channel_type': 'telegram',
            'channel_id': self.channel_id,
            'external_user_id': external_user_id,
            'message': text,
        })

    def send_message_with_actions(self, external_user_id: str, text: str,
                                  actions: list, session_id: str = None):
        """Send a message with actions as an inline keyboard on its last chunk."""
        from backend.channel_actions import normalize_actions
        actions = normalize_actions(actions)
        if not actions:
            self.send_message(external_user_id, text, session_id=session_id)
            return
        if not self._app:
            self._store_send_error(external_user_id, 'the Telegram bot is not connected')
            return
        with self._buf_lock:
            pending = self._buf.pop(external_user_id, None)
            old = self._buf_timers.pop(external_user_id, None)
            if old:
                old.cancel()
        if pending:
            text = pending + "\n\n" + text
        text = _strip_markdown(text)
        chunks = _split_message(text)
        keyboard = _actions_keyboard(actions)
        try:
            for i, chunk in enumerate(chunks):
                markup = keyboard if i == len(chunks) - 1 else None
                self._run_async(self._app.bot.send_message(
                    chat_id=external_user_id, text=chunk, reply_markup=markup))
            self._last_sent[external_user_id] = time.time()
        except Exception as e:
            self._store_send_failure(external_user_id, e)
            return
        from backend.event_stream import event_stream
        event_stream.emit('message_sent', {
            'channel_type': 'telegram',
            'channel_id': self.channel_id,
            'external_user_id': external_user_id,
            'message': text,
        })

    def _do_send_file(self, external_user_id: str, file_path: str,
                      caption: str = None, mime_type: str = None) -> bool:
        """Send a file to a Telegram user via bot.send_document."""
        if not self._app:
            return False

        # Validate file exists and is readable
        if not os.path.isfile(file_path):
            _logger.error("File not found for sending: %s", file_path)
            return False
        if not os.access(file_path, os.R_OK):
            _logger.error("File not readable: %s", file_path)
            return False

        # Enforce Telegram's 50 MB file size limit
        _TG_MAX_FILE_BYTES = 50 * 1024 * 1024
        file_size = os.path.getsize(file_path)
        if file_size > _TG_MAX_FILE_BYTES:
            _logger.error(
                "File too large for Telegram: %s (%d bytes, limit %d)",
                file_path, file_size, _TG_MAX_FILE_BYTES,
            )
            return False

        filename = os.path.basename(file_path)
        safe_caption = _strip_markdown(caption) if caption else None

        try:
            from telegram import InputFile
            with open(file_path, 'rb') as fh:
                doc = InputFile(fh, filename=filename)
            self._run_async(
                self._app.bot.send_document(
                    chat_id=external_user_id,
                    document=doc,
                    caption=safe_caption,
                )
            )
        except Exception as e:
            _logger.error(
                "Failed to send file %s to %s: %s",
                file_path, external_user_id, e, exc_info=True,
            )
            return False

        from backend.event_stream import event_stream
        event_stream.emit('message_sent', {
            'channel_type': 'telegram',
            'channel_id': self.channel_id,
            'external_user_id': external_user_id,
            'message': f"[FILE] {filename} (with caption)" if safe_caption else f"[FILE] {filename}",
        })
        _logger.info("Sent file %s to %s via Telegram", filename, external_user_id)
        return True

    def send_typing(self, external_user_id: str):
        if not self._app:
            return
        self._run_async(self._app.bot.send_chat_action(chat_id=external_user_id, action='typing'))
