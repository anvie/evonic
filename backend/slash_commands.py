"""Slash command registry and executor for agent sessions.

Commands are parsed and executed in the backend so they work on all channels
(Telegram, web, etc.) without any frontend-specific logic.
"""

import contextvars
import inspect
import json
import logging
import re
import os
import threading
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, Callable, List, Tuple

_logger = logging.getLogger(__name__)

# Command handler signature: (session_id, agent_id, external_user_id, channel_id, args) -> str
CommandHandler = Callable[[str, str, str, Optional[str], str], str]


@dataclass
class CommandContext:
    """Per-invocation context for handlers that opt in via a ``ctx`` keyword.

    ``attachments`` holds the attachment info dicts of the message that
    carried the command (see ``attachment_infos_from_metadata``).
    ``raw_message`` is the full original text, including any leading
    ``[Attached: ...]`` markers (channels such as Telegram/Discord only carry
    attachment ids there, not in metadata).
    """
    session_id: str
    agent_id: str
    external_user_id: str
    channel_id: Optional[str] = None
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    image_url: Optional[str] = None
    raw_message: str = ""


# Context of the command currently being executed. Lets a handler reach its
# CommandContext even when a plugin wraps it with a positional-only wrapper
# (e.g. ``guarded(session_id, agent_id, *rest)``) that drops the ``ctx`` kwarg.
_current_command_context: contextvars.ContextVar = contextvars.ContextVar(
    "slash_command_context", default=None)


def current_command_context() -> Optional[CommandContext]:
    """Return the CommandContext of the slash command being executed, if any."""
    return _current_command_context.get()


class SlashCommand:
    """Represents a single slash command."""

    def __init__(self, name: str, handler: CommandHandler, description: str = "", parameters: list = None):
        self.name = name
        self.handler = handler
        self.description = description
        self.parameters = parameters or []
        self.accepts_args = bool(self.parameters)
        self._context_check: Optional[Tuple[Any, bool]] = None

    @property
    def accepts_context(self) -> bool:
        """True when the handler itself declares a ``ctx`` parameter.

        Cached per handler object: plugins may replace ``self.handler`` with a
        wrapper after registration, so a swap invalidates the cache. Wrappers
        are inspected as-is (``follow_wrapped=False``) so a ``ctx=`` keyword is
        never passed to a wrapper that cannot accept it.
        """
        handler = self.handler
        if self._context_check is None or self._context_check[0] is not handler:
            try:
                params = inspect.signature(handler, follow_wrapped=False).parameters
                accepts = 'ctx' in params
            except (TypeError, ValueError):
                accepts = False
            self._context_check = (handler, accepts)
        return self._context_check[1]

    def to_dict(self) -> dict:
        """Return a dict suitable for JSON serialization to the frontend."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "accepts_args": self.accepts_args,
        }


class SlashCommandRegistry:
    """Registry for slash commands. Supports dynamic registration."""

    def __init__(self):
        self._commands: Dict[str, SlashCommand] = {}
        self._providers: Dict[str, Callable[[str], list]] = {}

    def register(self, name: str, handler: CommandHandler, description: str = "", parameters: list = None):
        """Register a command handler."""
        self._commands[name] = SlashCommand(name, handler, description, parameters)

    def register_provider(self, key: str, provider: Callable[[str], list]):
        """Register a per-agent command provider.

        `provider(agent_id)` returns a list of SlashCommand objects that exist only
        for that agent (e.g. panel actions with an assigned slash command).
        Statically registered commands always win on a name clash.
        """
        self._providers[key] = provider

    def get(self, name: str) -> Optional[SlashCommand]:
        """Get a statically registered command by name."""
        return self._commands.get(name)

    def list_commands(self) -> list:
        """Return list of statically registered SlashCommand objects."""
        return list(self._commands.values())

    def provided_commands(self, agent_id: str) -> list:
        """Return provider commands for an agent, minus any static name clash."""
        out = []
        for key, provider in list(self._providers.items()):
            try:
                for cmd in provider(agent_id) or []:
                    if cmd.name not in self._commands:
                        out.append(cmd)
            except Exception:
                _logger.warning("Slash command provider %r failed for agent %s", key, agent_id, exc_info=True)
        return out

    def resolve(self, name: str, agent_id: str) -> Optional[SlashCommand]:
        """Get a command by name for an agent — static first, then providers."""
        cmd = self._commands.get(name)
        if cmd:
            return cmd
        return next((c for c in self.provided_commands(agent_id) if c.name == name), None)


def _expand_slash_list(raw_value: str, all_names: set) -> set:
    """Expand comma-separated list with wildcard '*' and inverse mode '!' support."""
    if not raw_value or not raw_value.strip():
        return set()
    raw = raw_value.strip()
    if raw == '*':
        return set(all_names)
    if raw.startswith('!'):
        allowed = {c.strip() for c in raw[1:].split(',') if c.strip()}
        return set(all_names) - allowed
    return {c.strip() for c in raw.split(',') if c.strip()}


class _CommandSuppressed:
    """Sentinel: a slash command was recognized but suppressed by a per-agent setting.

    This is distinct from `None` (unknown command), which tells callers to fall
    through to normal LLM chat processing. When a command is suppressed, callers
    must not reply and must not forward the message to the LLM.
    """
    __slots__ = ()

    def __repr__(self):  # pragma: no cover
        return "<COMMAND_SUPPRESSED>"


# Returned by execute_command() when a command is deliberately ignored
# (`disabled_slash_commands` match, or `/help` when the agent's
# `help_enabled` setting is off).
COMMAND_SUPPRESSED = _CommandSuppressed()


def _command_disabled_for_agent(cmd_name: str, agent_id: str) -> bool:
    """Return whether the agent's `disabled_slash_commands` blocks `cmd_name`.

    Super agents are exempt. Semantics mirror `list_available_commands()`:
    `*` disables every command, a comma list disables the named commands, and a
    leading `!` is inverse mode (everything except the named commands).
    Never raises: on lookup failure the command is treated as enabled.
    """
    try:
        from models.db import db

        agent = db.get_agent(agent_id)
        if not agent:
            return False
        is_super = agent.get('is_super')
        if is_super is None:
            # Defense in depth for callers that pass a partial row: fall back to
            # whichever agent the DB marks as super.
            super_agent = db.get_super_agent()
            is_super = bool(super_agent and super_agent.get('id') == agent_id)
        if is_super:
            return False

        disabled_raw = agent.get('disabled_slash_commands') or ''
        if not disabled_raw.strip():
            return False

        all_names = {c.name for c in command_registry.list_commands()}
        all_names |= {c.name for c in command_registry.provided_commands(agent_id)}
        all_names.add(cmd_name)
        return cmd_name in _expand_slash_list(disabled_raw, all_names)
    except Exception:
        _logger.warning(
            "Failed to evaluate disabled_slash_commands for agent %s; "
            "treating /%s as enabled", agent_id, cmd_name, exc_info=True,
        )
        return False


def _help_command_enabled(agent_id: str) -> bool:
    """Return whether the agent should respond to the `/help` command (default True)."""
    try:
        from models.db import db
        agent = db.get_agent(agent_id)
        if agent is None:
            return True
        return bool(agent.get('help_enabled', True))
    except Exception:
        return True


def _persist_session_agent_state(chat_db, session_id: str, ms) -> None:
    """Merge-write session-scoped AgentState fields for slash commands."""
    import json

    raw = chat_db.get_session_state(session_id)
    try:
        session_data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        session_data = {}
    if not isinstance(session_data, dict):
        session_data = {}
    data = json.loads(ms.serialize())
    session_data.update({
        'mode': data.get('mode', 'plan'),
        'tasks': data.get('tasks', []),
        'next_task_id': data.get('next_task_id', 1),
        'plan_file': data.get('plan_file'),
        'states': data.get('states', {}),
        'auto_trivial': data.get('auto_trivial', False),
        'cmp': data.get('cmp'),
    })
    chat_db.upsert_session_state(session_id, json.dumps(session_data))


def list_available_commands(agent_id: str, channel_id: Optional[str] = None) -> list:
    """Return registered commands available to an agent on the given channel."""
    commands = command_registry.list_commands() + command_registry.provided_commands(agent_id)
    try:
        from models.db import db
        super_agent = db.get_super_agent()
        is_super = bool(super_agent and super_agent.get('id') == agent_id)
        agent = db.get_agent(agent_id)
        workplace_id = agent.get('workplace_id') if agent else None
        workplace = db.get_workplace(workplace_id) if workplace_id else None
        can_cd = is_super or bool(workplace and workplace.get('type') in ('remote', 'tunnel'))
        has_subagent = is_super or 'subagent' in db.get_agent_skills(agent_id)
        disabled_raw = (agent.get('disabled_slash_commands') or '') if agent else ''
        help_enabled = bool(agent.get('help_enabled', True)) if agent else True
    except Exception:
        is_super = can_cd = has_subagent = False
        disabled_raw = ''
        help_enabled = True

    disabled_set = _expand_slash_list(disabled_raw, {cmd.name for cmd in commands})

    available = []
    for cmd in commands:
        if cmd.name in {'cd', 'cwd'} and not can_cd:
            continue
        if cmd.name in {'restart', 'shutdown'} and not is_super:
            continue
        if cmd.name == 'sub' and not has_subagent:
            continue
        if not is_super and cmd.name in disabled_set:
            continue
        if cmd.name == 'help' and not help_enabled:
            continue
        available.append(cmd)
    return sorted(available, key=lambda c: c.name)


# Global registry instance
command_registry = SlashCommandRegistry()

SUBAGENT_USER_DIRECT_PREFIX = (
    "You were spawned directly by the user via the `/sub` command"
    " \u2014 not delegated by your parent agent."
    " Execute the task below directly and report your result."
    " Since your response will appear in the parent agent\u2019s chat,"
    " begin your response with a brief line about the user request,"
    " so the parent agent has context.\n\n"
    "--- USER TASK ---\n"
)


# Server-generated attachment marker, as composed by routes/sessions.py and the
# Telegram/Discord/WhatsApp channels:
#   [Attached: <name> (<mime>, <size>) id=<N> path=<path>]
_ATTACHMENT_MARKER_RE = re.compile(
    r"^\[Attached: .+ \([^()]*\) id=\d+ path=[^\]]*\]$"
)
# Hint line channels append directly after an audio/voice marker.
_ATTACHMENT_HINT_RE = re.compile(r"^Use the `transcribe_audio` tool to listen to this audio\.$")


def strip_leading_attachment_markers(text: str) -> str:
    """Return ``text`` without server-generated attachment markers at its start.

    Only markers at the very beginning are removed (plus the audio hint line
    and blank lines between them), and only when the first remaining line is a
    slash command. Any other message is returned unchanged, so ordinary chat
    that merely starts with an ``[Attached: ...]``-looking line is untouched.
    The stored transcript is never affected — this is a matching view only.
    """
    if not text or not text.startswith("[Attached: "):
        return text
    lines = text.split("\n")
    idx = 0
    saw_marker = False
    while idx < len(lines):
        line = lines[idx].strip()
        if _ATTACHMENT_MARKER_RE.match(line):
            saw_marker = True
        elif not line or (saw_marker and _ATTACHMENT_HINT_RE.match(line)):
            pass
        else:
            break
        idx += 1
    if not saw_marker or idx >= len(lines):
        return text
    rest = "\n".join(lines[idx:])
    return rest if rest.lstrip().startswith("/") else text


_ATTACHMENT_MARKER_ID_RE = re.compile(r" id=(\d+) path=[^\]]*\]$")


def leading_attachment_marker_ids(text: str) -> List[int]:
    """Return attachment ids from the server-generated markers preceding a command.

    Empty unless ``text`` is a marker-prefixed slash command (same rule as
    ``strip_leading_attachment_markers``). The ids are unverified hints; callers
    must check ownership in the database before using them.
    """
    if not text or strip_leading_attachment_markers(text) == text:
        return []
    ids: List[int] = []
    for line in text.split("\n"):
        line = line.strip()
        if _ATTACHMENT_MARKER_RE.match(line):
            m = _ATTACHMENT_MARKER_ID_RE.search(line)
            if m:
                ids.append(int(m.group(1)))
        elif not line or _ATTACHMENT_HINT_RE.match(line):
            continue
        else:
            break
    return ids


def parse_command(message: str) -> Optional[Tuple[str, str]]:
    """Parse a message and extract command + args if it starts with /.

    Leading server-generated ``[Attached: ...]`` marker lines are ignored for
    matching, so a command sent together with an attachment is still detected;
    the returned args never contain marker text.

    Returns (command_name, args_string) or None if not a command.
    """
    message = strip_leading_attachment_markers(message)
    if not message or not message.startswith("/"):
        return None

    # Match /command, /command args, or /command:sub args (hyphens allowed
    # in names; the :sub part becomes the first args token, e.g.
    # "/panel:build foo" -> ("panel", "build foo"))
    match = re.match(r"^/([\w-]+)(?::([\w-]+))?(?:\s+(.*))?$", message.strip(), re.DOTALL)
    if not match:
        return None

    cmd_name = match.group(1).lower()
    sub = match.group(2)
    args = match.group(3) or ""
    if sub:
        args = f"{sub} {args}".strip()
    return (cmd_name, args)


def execute_command(
    cmd_name: str,
    args: str,
    session_id: str,
    agent_id: str,
    external_user_id: str,
    channel_id: Optional[str] = None,
    attachments: Optional[List[Dict[str, Any]]] = None,
    image_url: Optional[str] = None,
    raw_message: Optional[str] = None,
) -> Optional[str]:
    """Execute a slash command and return the response text.

    ``attachments`` / ``image_url`` describe files sent together with the
    command. They reach only handlers that declare a ``ctx`` parameter (as a
    ``CommandContext`` keyword); all other handlers are called exactly as
    before with the five positional arguments.

    Returns the command response string, or None if the command is not found
    (caller should then treat the message as normal chat). Returns
    COMMAND_SUPPRESSED when the command is recognized but disabled for this
    agent — either listed in the agent's `disabled_slash_commands` setting, or
    `/help` with `help_enabled` off. Callers must then ignore the message
    entirely: no reply, no LLM fallthrough.
    """
    cmd = command_registry.resolve(cmd_name, agent_id)
    if not cmd:
        return None  # Unknown command — fall through to normal LLM processing

    # Per-agent `disabled_slash_commands` blocks execution, not just listing.
    if _command_disabled_for_agent(cmd_name, agent_id):
        return COMMAND_SUPPRESSED

    if cmd_name == 'help' and not _help_command_enabled(agent_id):
        return COMMAND_SUPPRESSED

    ctx = CommandContext(
        session_id=session_id, agent_id=agent_id,
        external_user_id=external_user_id, channel_id=channel_id,
        attachments=[a for a in (attachments or []) if isinstance(a, dict)],
        image_url=image_url,
        raw_message=raw_message or "",
    )
    ctx_reset = _current_command_context.set(ctx)
    try:
        if cmd.accepts_context:
            return cmd.handler(session_id, agent_id, external_user_id, channel_id, args, ctx=ctx)
        return cmd.handler(session_id, agent_id, external_user_id, channel_id, args)
    finally:
        _current_command_context.reset(ctx_reset)


# ==================== /sub attachment forwarding helpers ====================

def _format_size(size_bytes: Optional[int]) -> str:
    n = float(size_bytes or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{int(n)} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024
    return f"{size_bytes} B"


def _is_image_attachment(row: Dict[str, Any]) -> bool:
    return str(row.get('mime_type') or '').startswith('image/') or row.get('file_type') == 'photo'


def _collect_command_attachments(ctx: CommandContext, agent_id: str,
                                 session_id: str) -> Tuple[List[Dict[str, Any]], int]:
    """Resolve the attachments sent with a command to verified DB rows.

    Ids come from the message metadata and from leading ``[Attached: ...]``
    markers (Telegram/Discord carry ids only there). A row is accepted only
    when it belongs to this agent and this session, so a hand-typed marker can
    never pull in another agent's or another session's file.
    Returns ``(rows, rejected_count)`` in message order.
    """
    from models.db import db
    ids: List[int] = []
    for info in ctx.attachments:
        try:
            ids.append(int(info.get('attachment_id')))
        except (TypeError, ValueError):
            continue
    ids.extend(leading_attachment_marker_ids(ctx.raw_message))
    rows: List[Dict[str, Any]] = []
    rejected = 0
    seen = set()
    for aid in ids:
        if aid in seen:
            continue
        seen.add(aid)
        try:
            row = db.get_attachment(aid)
        except Exception:
            row = None
        if not row or row.get('agent_id') != agent_id or row.get('session_id') != session_id:
            rejected += 1
            continue
        rows.append(row)
    return rows, rejected


def _clone_attachment_for_subagent(row: Dict[str, Any], sub_id: str,
                                   sub_session: str) -> Dict[str, Any]:
    """Copy a parent attachment into a new row/file owned by the sub-agent.

    The parent's row and file are never modified or shared: the clone gets its
    own file under ``data/attachments/<sub_id>/<sub_session>/`` so deleting
    either record never removes the other's file. Returns an attachment info
    dict (same shape as the upload route's ``attachment_info``).
    """
    import shutil
    import time
    from models.db import db

    src = row.get('file_path') or ''
    if src and not os.path.isabs(src) and not os.path.isfile(src):
        from backend.agent_runtime.context import _BASE_DIR
        src = os.path.join(_BASE_DIR, src)
    if not src or not os.path.isfile(src):
        raise FileNotFoundError(f"attachment {row.get('id')} file is missing on disk")

    original = row.get('original_filename') or row.get('filename') or 'attachment'
    safe_name = re.sub(r'[^\w.\-]+', '_', os.path.basename(original)).strip('._') or 'attachment'
    target_dir = os.path.join('data', 'attachments', sub_id, sub_session)
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, f"{time.time_ns()}_{safe_name}")
    shutil.copy2(src, target)
    size = os.path.getsize(target)
    mime = row.get('mime_type') or 'application/octet-stream'
    try:
        new_id = db.save_attachment(
            agent_id=sub_id,
            session_id=sub_session,
            filename=os.path.basename(target),
            file_path=target,
            external_user_id=row.get('external_user_id'),
            channel_id=row.get('channel_id'),
            channel_type=row.get('channel_type'),
            original_filename=original,
            mime_type=mime,
            file_type=row.get('file_type'),
            size_bytes=size,
        )
    except Exception:
        try:
            os.remove(target)
        except OSError:
            pass
        raise

    info: Dict[str, Any] = {
        'filename': original,
        'mime_type': mime,
        'is_image': _is_image_attachment(row),
        'attachment_id': new_id,
        'size_bytes': size,
        'file_path': target,
    }
    # Mirror the upload route: make the copy visible inside a sandbox/workplace.
    try:
        from backend.subagent_manager import subagent_manager
        cfg = subagent_manager.get(sub_id) or {}
        if cfg.get('workplace_id') or cfg.get('sandbox_enabled'):
            from backend.tools._ensure_workplace_file import ensure_workplace_file
            info['workplace_path'] = ensure_workplace_file(
                target, {**cfg, 'session_id': sub_session})
    except Exception as e:
        _logger.warning("Failed to sync cloned attachment %s to workplace for %s: %s",
                        new_id, sub_id, e)
    return info


def _attachment_marker(info: Dict[str, Any]) -> str:
    path = info.get('workplace_path') or info['file_path']
    return (f"[Attached: {info['filename']} ({info['mime_type']}, "
            f"{_format_size(info.get('size_bytes'))}) "
            f"id={info['attachment_id']} path={path}]")


# ==================== Effective model resolution helpers ====================


def _effective_session_model(agent_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    """Return the session-level model override row, or None if there is none.

    The UI model dialog stores a per-session ``model_override_id`` in the
    session state (see ``routes/agents.py``); this is the same field the
    runtime consults (``backend/agent_runtime/llm_loop.py``). Overrides that
    point at a deleted or disabled model are ignored so callers fall back to
    the legacy agent-level behaviour. Never raises: a missing session,
    unreadable state, or broken JSON simply yields None.
    """
    try:
        from models.db import db

        raw = db.get_session_state(session_id, agent_id=agent_id)
        if not raw:
            return None
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        override_id = data.get("model_override_id")
        if not override_id:
            return None
        model = db.get_model_by_id(override_id)
        if not model or not model.get("enabled", True):
            return None
        return model
    except Exception:
        return None


def _resolve_effective_model(agent_id: str, session_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Resolve the model this session actually runs with, mirroring the runtime.

    Priority: session override (``model_override_id``) -> active fallback
    model (agent_state ``active_fallback_model_id``) -> agent primary model.

    Returns ``(model_row, source)`` where ``source`` is one of
    ``"session_override"``, ``"fallback"``, ``"primary"`` or None when no
    model could be resolved at all. A fallback id whose model row is missing
    is skipped (same behaviour as the legacy /model handler).
    """
    from models.db import db

    override_model = _effective_session_model(agent_id, session_id)
    if override_model:
        return override_model, "session_override"

    try:
        state_content = db.get_agent_state(agent_id)
        if state_content:
            state_data = json.loads(state_content) if isinstance(state_content, str) else state_content
            if isinstance(state_data, dict):
                fb_id = state_data.get("active_fallback_model_id")
                if fb_id:
                    fb_model = db.get_model_by_id(fb_id)
                    if fb_model:
                        return fb_model, "fallback"
    except Exception:
        pass

    return db.get_agent_model(agent_id), "primary"


def _format_model_label(model: Dict[str, Any]) -> str:
    """Format a model row as ``name (model_name) [#shortcode]``."""
    sc = model.get("shortcode", "?")
    name = model.get("name", "unknown")
    mn = model.get("model_name", "")
    if mn:
        return f"{name} ({mn}) [#{sc}]"
    return f"{name} [#{sc}]"


# ==================== Built-in Command Handlers ====================


def _register_builtins():
    """Register all built-in slash commands."""

    # /clear [ar] — Clear chat history and agent LLM log; `ar` also archives it.
    def clear_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db
        import os
        import config

        # Archive only when explicitly requested with the `ar` argument.
        archive_requested = "ar" in set(args.strip().lower().split())
        no_archive = not archive_requested

        db.clear_session(session_id, agent_id, no_archive=no_archive)
        # Clear in-memory loaded skill state so skill badges disappear from session state UI
        from backend.agent_runtime import agent_runtime
        agent_runtime._session_skill_mds.pop(session_id, None)
        agent_runtime._session_skill_tools.pop(session_id, None)

        # Reset agent state so next turn starts fresh in plan mode (no stale execute state).
        from backend.agent_state import AgentState
        fresh = AgentState()
        # Per-session: save to session_state
        import json
        session_data = {
            'mode': fresh.mode,
            'tasks': fresh.tasks,
            'next_task_id': fresh._next_task_id,
            'plan_file': fresh.plan_file,
            'states': fresh.states,
            'auto_trivial': fresh.auto_trivial,
            'cmp': None,   # full-replace already wipes this; explicit for clarity
        }
        db.upsert_session_state(session_id, json.dumps(session_data), agent_id=agent_id)
        # Global: reset focus only
        global_data = {'focus': fresh.focus, 'focus_reason': fresh.focus_reason}
        db.upsert_agent_state(json.dumps(global_data), agent_id)

        now = __import__('datetime').datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        # Truncate agent's llm.log file
        log_path = os.path.join("logs", "agents", agent_id, "llm.log")
        if os.path.exists(log_path):
            with open(log_path, "w") as f:
                f.write(f"# LLM Log — Cleared on {now} UTC\n")

        # Truncate agent's sessrecap.log file
        recap_path = os.path.join("logs", "agents", agent_id, "sessrecap.log")
        if os.path.exists(recap_path):
            with open(recap_path, "w") as f:
                f.write(f"# Session Recap Log — Cleared on {now} UTC\n")

        # Emit session_clear event
        try:
            from backend.event_stream import event_stream
            event_stream.emit('session_clear', {
                'session_id': session_id, 'agent_id': agent_id, 'turn_id': None,
            })
        except Exception:
            pass

        if no_archive and config.SESSION_ARCHIVE:
            return "History cleared without archive"
        return "History cleared."

    command_registry.register(
        "clear",
        clear_handler,
        "Clear chat history (`/clear ar` archives it)",
        parameters=[{"name": "archive", "options": ["ar"]}],
    )

    # /help — Show available commands
    def help_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        lines = ["**Available commands:**"]
        for cmd in list_available_commands(agent_id, channel_id):
            lines.append(f"- `/{cmd.name}` — {cmd.description}")
        return "\n".join(lines)

    command_registry.register(
        "help",
        help_handler,
        "Show available commands",
    )

    # /summary — Force regenerate session summary
    def summary_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db
        from backend.agent_runtime import agent_runtime

        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."

        # Trigger summarization for this session
        updated = agent_runtime.summarize_session(agent, session_id)
        if updated:
            return "Session summary has been regenerated."
        else:
            return "Summary is already up to date, or there are not enough messages to summarize."

    command_registry.register(
        "summary",
        summary_handler,
        "Force regenerate session summary",
    )

    # /investigate — Send investigation request to another agent with session context
    def investigate_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db

        # Parse target agent-id and context
        parts = args.strip().split(None, 1)
        if not parts or not parts[0]:
            return "Usage: /investigate <agent-id> <context>"
        target_agent_id = parts[0].strip().lower()
        if target_agent_id == agent_id.lower():
            return "Cannot investigate the current agent. Choose a different agent."
        context = parts[1].strip() if len(parts) > 1 else ""

        # Validate context
        if not context:
            return "Context is required. Usage: /investigate <agent-id> <context>"

        # Validate target agent exists and is enabled
        target = db.get_agent(target_agent_id)
        if not target or not target.get("enabled", True):
            return f"Agent '{target_agent_id}' not found or is disabled."

        # Get current agent info
        current = db.get_agent(agent_id)
        current_name = current.get("name", agent_id) if current else agent_id

        # Build session log path
        jsonl_id = session_id.split("-")[-1]
        session_log_path = f"agents/{agent_id}/sessions/{jsonl_id}.jsonl"

        # Build investigation message
        # The platform owner is asking the target agent to investigate the
        # current agent's session — phrase it from the owner's perspective.
        target_name = target.get("name", target_agent_id)
        message = (
            f"[INVESTIGATION REQUEST from the platform owner]\n\n"
            f"The platform owner has asked you to investigate another agent's session.\n\n"
            f"Agent under investigation: {current_name} ({agent_id})\n"
            f"Session: {session_id}\n"
            f"Session log: {session_log_path}\n"
            f"Owner's request: {context}\n\n"
            f"Please investigate the session log above and report back to the owner."
        )

        # Clear the target agent's investigation session before delivering the
        # request, so stale/unrelated history from a previous investigation does
        # not pollute the LLM context. Resolve the exact session notify_agent
        # will deliver into (target agent + this sender's agent-message user id).
        _AGENT_MSG_PREFIX = "__agent__"
        target_external_user_id = f"{_AGENT_MSG_PREFIX}{agent_id}"
        try:
            target_session_id = db.get_or_create_session(
                target_agent_id, target_external_user_id, None)
            db.clear_session(target_session_id, target_agent_id)

            # Reset per-session agent state so the investigation starts fresh
            # (plan mode, no stale tasks). Do NOT touch the target's global
            # agent_state or logs — those are not specific to this session.
            from backend.agent_runtime import agent_runtime
            agent_runtime._session_skill_mds.pop(target_session_id, None)
            agent_runtime._session_skill_tools.pop(target_session_id, None)

            from backend.agent_state import AgentState
            import json
            fresh = AgentState()
            db.upsert_session_state(target_session_id, json.dumps({
                'mode': fresh.mode,
                'tasks': fresh.tasks,
                'next_task_id': fresh._next_task_id,
                'plan_file': fresh.plan_file,
                'states': fresh.states,
                'auto_trivial': fresh.auto_trivial,
            }), agent_id=target_agent_id)

            from backend.event_stream import event_stream
            event_stream.emit('session_clear', {
                'session_id': target_session_id, 'agent_id': target_agent_id})
        except Exception:
            # Clearing is best-effort; still deliver the investigation request.
            pass

        # Deliver via notify_agent (same mechanism as send_agent_message)
        from backend.agent_runtime.notifier import notify_agent

        result = notify_agent(
            agent_id=target_agent_id,
            tag="SYSTEM/Owner",
            message=message,
            external_user_id=target_external_user_id,
            channel_id=None,
            dedup=False,
            metadata={
                "agent_message": True,
                "from_agent_id": agent_id,
                "from_agent_name": current_name,
                "investigation_request": True,
                "investigation_session_id": session_id,
                "investigation_session_log": session_log_path,
            },
        )

        if not result.get("success"):
            reason = result.get("reason", "unknown")
            return f"Failed to deliver investigation request to {target_name}: {reason}."

        return f"Investigation request sent to **{target_name}**."

    command_registry.register(
        "investigate",
        investigate_handler,
        "Send investigation request to another agent with session context",
        parameters=[{"name": "agent_id"}, {"name": "context"}],
    )


    # /stop — Stop current agent processing loop
    def stop_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from backend.agent_runtime import agent_runtime  # global singleton (lazy import to avoid circular dep)
        agent_runtime.request_stop(session_id)
        return "Stop signal sent."

    command_registry.register(
        "stop",
        stop_handler,
        "Stop the agent's current processing loop",
    )

    # /cwd — Show current workspace directory
    def cwd_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        import json as _json

        from models.db import db

        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."

        # Determine which workspace to show
        is_super = False
        try:
            super_agent = db.get_super_agent()
            is_super = super_agent and super_agent.get('id') == agent_id
        except Exception:
            pass

        if is_super:
            workspace = agent.get('workspace')
            if not workspace:
                return "No workspace directory configured."
            return f"Current workspace: {workspace}"

        # Check for remote/tunnel workplace
        workplace_id = agent.get('workplace_id')
        if workplace_id:
            workplace = db.get_workplace(workplace_id)
            if workplace and workplace.get('type') in ('remote', 'tunnel'):
                cfg_raw = workplace.get('config', '{}')
                if isinstance(cfg_raw, str):
                    cfg = _json.loads(cfg_raw)
                else:
                    cfg = cfg_raw or {}
                workspace = cfg.get('workspace_path')
                if not workspace:
                    return "No workspace directory configured."
                return f"Current workspace: {workspace}"

        return "Permission denied: /cwd is only available to the super agent or agents with remote/tunnel workplaces."

    command_registry.register(
        "cwd",
        cwd_handler,
        "Show current workspace directory",
        parameters=[],
    )

    # /cd — Change workspace directory (super agent or remote/tunnel workplace)
    def cd_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        import json as _json

        from models.db import db
        from backend.workplaces.manager import workplace_manager

        # Determine if this agent is allowed to use /cd:
        #   - super agent (local/Docker-based)
        #   - agent with a remote or tunnel workplace
        is_super = False
        try:
            super_agent = db.get_super_agent()
            is_super = super_agent and super_agent.get('id') == agent_id
        except Exception:
            pass

        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."

        workplace_id = agent.get('workplace_id')
        is_remote_or_tunnel = False
        if workplace_id:
            try:
                workplace = db.get_workplace(workplace_id)
                if workplace and workplace.get('type') in ('remote', 'tunnel'):
                    is_remote_or_tunnel = True
            except Exception:
                pass

        if not is_super and not is_remote_or_tunnel:
            return (
                "Permission denied: /cd is only available to the super agent "
                "or agents with remote/tunnel workplaces."
            )

        if not args or not args.strip():
            return "Usage: /cd [path] — change workspace directory"

        raw_path = args.strip()

        # Path sanitization (.. rejection) applies to all
        sanitized = raw_path.replace('\\', '/')
        if '..' in sanitized.split('/'):
            return f"Error: path contains '..' which is not allowed: {raw_path}"

        if is_super:
            # Super agent: local filesystem — expand, verify, update agent.workspace,
            # and recreate Docker container so the new workspace is mounted.
            new_path = os.path.expanduser(raw_path)
            if '..' in new_path.split(os.sep):
                return f"Error: path contains '..' which is not allowed: {new_path}"
            new_path = os.path.abspath(new_path)
            if not os.path.isdir(new_path):
                return f"Error: directory does not exist: {new_path}"

            db.update_agent(agent_id, {'workspace': new_path})

            from backend.tools.runpy import _destroy_container
            _destroy_container(session_id)

            return f"Workspace changed to: {new_path}"

        # Remote / tunnel agent: update the workplace config (skip
        # os.path.expanduser / os.path.abspath / os.path.isdir — meaningless
        # for remote filesystems). Also update the in-memory backend so the
        # change takes effect immediately.
        workplace = db.get_workplace(workplace_id)
        cfg_raw = workplace.get('config', '{}') if workplace else '{}'
        if isinstance(cfg_raw, str):
            cfg = _json.loads(cfg_raw)
        else:
            cfg = cfg_raw or {}
        cfg['workspace_path'] = raw_path
        db.update_workplace(workplace_id, {'config': cfg})
        workplace_manager.set_backend_workspace(workplace_id, raw_path)

        return f"Workspace changed to: {raw_path}"

    command_registry.register(
        "cd",
        cd_handler,
        "Change workspace directory",
        parameters=[{"name": "path"}],
    )


    # /restart — Restart the service (super agent only)
    def restart_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db

        super_agent = db.get_super_agent()
        if not super_agent or super_agent.get('id') != agent_id:
            return "Permission denied: /restart is only available to the super agent."

        # Persist caller info so the new process can send "Evonic ready!" after boot
        import json
        db.set_setting('restart_ready_needed', json.dumps({
            'channel_id': channel_id,
            'external_user_id': external_user_id,
            'session_id': session_id,
            'agent_id': agent_id,
        }))

        # Clear fallback flag from agent_state before restart so the agent
        # starts with its primary model after reboot
        try:
            from models.chat import agent_chat_manager as _restart_cm
            _restart_raw = _restart_cm.get(agent_id).get_agent_state()
            if _restart_raw:
                _restart_data = json.loads(_restart_raw)
                if _restart_data.pop('active_fallback_model_id', None):
                    _restart_cm.get(agent_id).upsert_agent_state(json.dumps(_restart_data))
        except Exception:
            pass

        from backend.restart import restart_service
        restart_service()
        return "Restarting..."

    command_registry.register(
        "restart",
        restart_handler,
        "Restart the service (super agent only)",
    )

    # /shutdown — Shut down the server completely (super agent only)
    def shutdown_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db

        super_agent = db.get_super_agent()
        if not super_agent or super_agent.get('id') != agent_id:
            return "Permission denied: /shutdown is only available to the super agent."

        def _do_shutdown():
            import time
            time.sleep(1.5)  # brief delay so response is sent first

            # Stop all channels cleanly
            from backend.channels.registry import channel_manager
            channel_manager.stop_all()
            time.sleep(1.0)

            os._exit(0)

        from backend.restart import stop_service
        stop_service(fallback=_do_shutdown)
        return "Shutting down..."

    command_registry.register(
        "shutdown",
        shutdown_handler,
        "Shut down the Evonic server completely (super agent only)",
    )

    # /plan - Switch agent to plan mode
    def plan_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from backend.agent_state import AgentState
        from models.chat import agent_chat_manager

        _db = agent_chat_manager.get(agent_id)
        session_content = _db.get_session_state(session_id)
        # Preserve CMP, plan, tasks, and extension-owned session fields.
        # Only the operating mode changes for this command.
        ms = AgentState.deserialize(session_content) if session_content else AgentState()
        ms.set_mode("plan", reason="slash command /plan")
        _persist_session_agent_state(_db, session_id, ms)

        # Focus is global, but do not replace unrelated global state such as
        # an active fallback-model marker.
        raw_global = _db.get_agent_state()
        try:
            global_data = json.loads(raw_global) if raw_global else {}
        except (TypeError, ValueError):
            global_data = {}
        if not isinstance(global_data, dict):
            global_data = {}
        global_data.update({'focus': False, 'focus_reason': None})
        _db.upsert_agent_state(json.dumps(global_data))

        return "Switched to plan mode."

    command_registry.register(
        "plan",
        plan_handler,
        "Switch to plan mode",
    )

    # /exec — Switch agent to execute mode
    def exec_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db
        from backend.agent_state import AgentState
        from models.chat import agent_chat_manager

        # Check if agent state is enabled for this agent
        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."

        if not agent.get("enable_agent_state"):
            return "Agent state is not enabled for this agent."

        # Load current per-session state
        _db = agent_chat_manager.get(agent_id)
        session_content = _db.get_session_state(session_id)

        if session_content:
            ms = AgentState.deserialize(session_content)
        else:
            ms = AgentState()  # fresh plan-mode state

        # Transition to execute mode
        result = ms.set_mode(
            "execute",
            reason="slash command /exec",
            bypass_plan_requirement=True,
        )
        if "error" in result:
            return f"Error: {result['error']}"

        _persist_session_agent_state(_db, session_id, ms)

        return "Switched to execute mode."

    command_registry.register(
        "exec",
        exec_handler,
        "Switch to execute mode",
    )

    # /goal <query> — persist a durable goal and start an agent-visible system turn.
    # The runtime records a translated system event rather than forwarding the
    # slash-command literal into the model's conversation history.
    def goal_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> Optional[str]:
        from models.db import db
        from backend.agent_state import AgentState
        from models.chat import agent_chat_manager

        goal = args.strip()
        if not goal:
            return "Usage: /goal <what the agent should complete>"

        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."
        if not agent.get("enable_agent_state"):
            return "Agent state is not enabled for this agent."

        chat_db = agent_chat_manager.get(agent_id)
        session_content = chat_db.get_session_state(session_id)
        ms = AgentState.deserialize(session_content) if session_content else AgentState()
        result = ms.set_mode(
            "execute",
            reason="slash command /goal",
            bypass_plan_requirement=True,
        )
        if "error" in result:
            return f"Error: {result['error']}"

        raw = chat_db.get_session_state(session_id)
        try:
            session_data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            session_data = {}
        if not isinstance(session_data, dict):
            session_data = {}
        from backend.active_goal import create_active_goal, render_active_goal_event

        state_data = json.loads(ms.serialize())
        active_goal = create_active_goal(goal)
        session_data.update({
            'mode': state_data.get('mode', 'plan'),
            'tasks': state_data.get('tasks', []),
            'next_task_id': state_data.get('next_task_id', 1),
            'plan_file': state_data.get('plan_file'),
            'states': state_data.get('states', {}),
            'auto_trivial': state_data.get('auto_trivial', False),
            'cmp': state_data.get('cmp'),
            'active_goal': active_goal,
        })
        chat_db.upsert_session_state(session_id, json.dumps(session_data))
        # The runtime turns this into an agent-visible [SYSTEM] goal event and
        # drives the turn with it, keeping the slash-command literal out of the
        # LLM transcript.
        return render_active_goal_event(active_goal)

    command_registry.register(
        "goal",
        goal_handler,
        "Execute a goal until it is complete, blocked, or reaches its nudge limit",
        parameters=[{"name": "query", "placeholder": "Describe the goal to complete"}],
    )

    def unfocus_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from backend.agent_state import AgentState
        from models.chat import agent_chat_manager

        content = agent_chat_manager.get(agent_id).get_agent_state()
        if not content:
            return "Tidak ada agent state aktif."
        ms = AgentState.deserialize(content)
        if not ms.focus:
            return "Focus mode sudah off."
        reason = ms.focus_reason or "unknown"
        ms.focus = False
        ms.focus_reason = None
        agent_chat_manager.get(agent_id).upsert_agent_state(ms.serialize())
        return (f"Focus mode cleared (was: {reason}). "
                f"Agent sekarang bisa menerima semua session.")

    command_registry.register(
        "unfocus",
        unfocus_handler,
        "Force-clear focus mode — use when agent is stuck in focus after a failed task",
    )

    # /status — Show agent status information
    def status_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        import json

        from models.db import db
        from backend.agent_state import AgentState
        from models.chat import agent_chat_manager

        agent = db.get_agent(agent_id)
        if not agent:
            return "Error: Agent not found."

        # Detect platform: messaging channels need compact output
        is_compact = False
        if channel_id:
            channel = db.get_channel(channel_id)
            if channel:
                ch_type = channel.get("type", "")
                is_compact = ch_type in ("telegram", "whatsapp", "whatsapp_shared")

        lines = []
        if is_compact:
            lines.append(f"STATUS \u2014 {agent.get('name', agent_id)}")
            lines.append(f"Session: {session_id}")
        else:
            lines.append(f"**Status \u2014 {agent.get('name', agent_id)}**")
            lines.append(f"Session: {session_id}")

        # Model — the one this session actually runs with:
        # session override → active fallback → agent primary.
        model, _model_source = _resolve_effective_model(agent_id, session_id)
        _source_label = {
            "session_override": " (session override)",
            "fallback": " (fallback)",
        }.get(_model_source, "")
        if model:
            model_name = model.get("name", "unknown")
            model_id = model.get("model_name", "")
            if model_id:
                lines.append(f"Model: {model_name} ({model_id}){_source_label}")
            else:
                lines.append(f"Model: {model_name}{_source_label}")
        else:
            lines.append("Model: unknown")

        # Agent state: per-session (mode/plan_file) from session_state, global (focus) from agent_state
        _db = agent_chat_manager.get(agent_id)
        session_content = _db.get_session_state(session_id)
        try:
            session_data = json.loads(session_content) if session_content else {}
        except (TypeError, ValueError):
            session_data = {}
        if not isinstance(session_data, dict):
            session_data = {}
        try:
            resolved_model = db.resolve_model_config(model) if model else {}
        except Exception:
            resolved_model = model or {}
        from backend.provider.codex_client import model_supports_fast_mode
        fast_available = (
            resolved_model.get("api_format") == "codex"
            and model_supports_fast_mode(resolved_model.get("model_name"))
        )
        lines.append(
            f"Fast: {'on' if session_data.get('service_tier') == 'priority' else 'off'}"
            if fast_available else "Fast: unavailable"
        )
        if session_content:
            sess_ms = AgentState.deserialize(session_content)
            lines.append(f"Mode: {sess_ms.mode}")
            task_counts = {
                status: sum(1 for task in sess_ms.tasks if task.get("status") == status)
                for status in ("pending", "in_progress", "done")
            }
            lines.append(
                f"Tasks: {task_counts['pending']} pending, "
                f"{task_counts['in_progress']} in progress, {task_counts['done']} done"
            )
            if sess_ms.cmp and sess_ms.cmp.get('paths'):
                _paths = sess_ms.cmp['paths']
                _active = _paths.get(sess_ms.cmp.get('active_id')) or {}
                _preserved = sum(1 for p in _paths.values()
                                 if p.get('status') in ('preserved', 'dormant'))
                _archived = sum(1 for p in _paths.values() if p.get('status') == 'archived')
                lines.append(
                    f"Paths: {len(_paths)} (active: {_active.get('id')} "
                    f"\"{_active.get('title', '')[:40]}\"; "
                    f"{_preserved} preserved, {_archived} archived)")
            if sess_ms.plan_file:
                # Try per-agent path first, then fallback to legacy centralized path
                project_root = os.path.normpath(os.path.join(os.path.dirname(__file__), '..'))
                agent_plan = os.path.normpath(os.path.join(project_root, 'agents', agent_id, sess_ms.plan_file))
                legacy_plan = os.path.normpath(os.path.join(project_root, sess_ms.plan_file))
                if os.path.exists(agent_plan) or os.path.exists(legacy_plan):
                    lines.append(f"Plan file: {sess_ms.plan_file}")
        else:
            lines.append("Mode: plan")
        # Focus (global) from agent_state
        state_content = _db.get_agent_state()
        if state_content:
            ms = AgentState.deserialize(state_content)
            if ms.focus:
                reason = f" \u2014 {ms.focus_reason}" if ms.focus_reason else ""
                lines.append(f"Focus: yes{reason}")
            else:
                lines.append("Focus: no")
        else:
            lines.append("Focus: no")

        # Active model badge: mirrors the Model line priority
        # (session override → fallback → primary).
        if model:
            _am_name = model.get('name', model.get('model_name', 'unknown'))
            _badge_label = {
                'session_override': 'session override',
                'fallback': 'fallback',
            }.get(_model_source, 'primary')
            lines.append(f"Active Model: {_am_name} ({_badge_label})")
        else:
            lines.append("Active Model: unknown")

        # Workplace
        workplace_id = agent.get("workplace_id")
        if workplace_id:
            workplace = db.get_workplace(workplace_id)
            if workplace:
                wp_name = workplace.get("name", "unknown")
                wp_type = workplace.get("type", "unknown")
                wp_status = workplace.get("status", "disconnected")
                lines.append(f"Workplace: {wp_name} ({wp_type}, {wp_status})")
            else:
                lines.append("Workplace: not found")
        else:
            lines.append("Workplace: none")

        # Workspace
        workspace = agent.get("workspace")
        if workspace:
            lines.append(f"Workspace: {workspace}")
        else:
            lines.append("Workspace: not configured")

        # Toggles
        sandbox = "enabled" if agent.get("sandbox_enabled") else "disabled"
        safety = "enabled" if agent.get("safety_checker_enabled") else "disabled"
        vision = "enabled" if agent.get("vision_enabled") else "disabled"
        agent_msg = "enabled" if agent.get("agent_messaging_enabled") else "disabled"
        if is_compact:
            lines.append(f"Toggles: Sandbox={sandbox}, Safety={safety}, Vision={vision}, Msg={agent_msg}")
        else:
            lines.append("Toggles:")
            lines.append(f"  Sandbox: {sandbox}")
            lines.append(f"  Safety Checker: {safety}")
            lines.append(f"  Vision: {vision}")
            lines.append(f"  Agent Messaging: {agent_msg}")

        # Tools and skills count
        tools = db.get_agent_tools(agent_id)
        skills = db.get_agent_skills(agent_id)
        if is_compact:
            lines.append(f"Tools: {len(tools)}  |  Skills: {len(skills)}")
        else:
            lines.append(f"Tools: {len(tools)}")
            lines.append(f"Skills: {len(skills)}")

        # Channels
        channels = db.get_channels(agent_id)
        if channels:
            from backend.channels.registry import channel_manager
            if is_compact:
                ch_parts = []
                for ch in channels:
                    ch_name = ch.get("name", "unknown")
                    ch_type = ch.get("type", "unknown")
                    ch_id = ch.get("id", "")
                    is_connected = channel_manager.is_running(ch_id)
                    status = "connected" if is_connected else "disconnected"
                    ch_parts.append(f"{ch_name} ({ch_type})={status}")
                lines.append(f"Channels: {', '.join(ch_parts)}")
            else:
                lines.append("Channels:")
                for ch in channels:
                    ch_name = ch.get("name", "unknown")
                    ch_type = ch.get("type", "unknown")
                    ch_id = ch.get("id", "")
                    is_connected = channel_manager.is_running(ch_id)
                    status = "connected" if is_connected else "disconnected"
                    lines.append(f"  {ch_name} ({ch_type}) \u2014 {status}")

        # Web: double newline between every field so markdown renders each as
        # a separate paragraph (single \n would collapse into one line).
        # Telegram/WhatsApp: single newline for a compact, clean layout.
        if is_compact:
            return "\n".join(lines)
        else:
            return "\n\n".join(lines)

    command_registry.register(
        "status",
        status_handler,
        "Show agent status information",
    )

    # /model — Show or set the agent's LLM model
    def model_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from models.db import db

        if not args or not args.strip():
            # No args — show the model this session actually runs with:
            # session override -> active fallback -> agent primary.
            hint = "\n\nType /model list to see all available models. /model <number> to switch."
            effective, source = _resolve_effective_model(agent_id, session_id)

            if source == "session_override":
                # Consistent with the runtime: an active override hides the
                # fallback line. Mention the agent default when it differs.
                current = db.get_agent_model(agent_id)
                label = f"**Current model:** {_format_model_label(effective)} (session override)"
                if current and current.get("id") != effective.get("id"):
                    label += f"\n\nAgent default: {_format_model_label(current)}"
                return label + hint

            if not effective:
                return "No model configured. Type /model list to see available models, or /model <number> to set one."

            if source == "fallback":
                return f"**Current model:** {_format_model_label(effective)} (fallback)" + hint

            # No override, no fallback — show the agent primary model.
            return f"**Current model:** {_format_model_label(effective)}" + hint

        if args.strip().lower() in ("list", "ls"):
            # Full listing grouped by provider. The checkmark marks the model
            # this session actually runs with (override -> fallback -> primary),
            # not necessarily the agent-level default.
            current = db.get_agent_model(agent_id)
            effective, source = _resolve_effective_model(agent_id, session_id)
            effective_id = effective.get("id") if effective else None
            providers = db.get_providers()
            all_models = db.get_enabled_llm_models()

            if not all_models:
                return "No models configured. Add models in Settings > Models."

            models_by_prov = {}
            for m in all_models:
                prov = m.get("provider", "unknown")
                models_by_prov.setdefault(prov, []).append(m)

            prov_names = {p["id"]: p.get("name", p["id"]) for p in providers}

            is_compact = False
            if channel_id:
                channel = db.get_channel(channel_id)
                if channel:
                    ch_type = channel.get("type", "")
                    is_compact = ch_type in ("telegram", "whatsapp", "whatsapp_shared")
            dot = "." if is_compact else "\\."

            def _sort_key(m):
                sc = m.get("shortcode")
                return sc if isinstance(sc, int) else 1_000_000

            lines = ["**Available Models**", ""]
            for prov_id in sorted(models_by_prov.keys()):
                prov_label = prov_names.get(prov_id, prov_id)
                lines.append(f"**{prov_label}**")
                lines.append("")
                for m in sorted(models_by_prov[prov_id], key=_sort_key):
                    sc = m.get("shortcode", "?")
                    name = m.get("name", "unknown")
                    model_name = m.get("model_name", "")
                    is_current = " ✓" if m.get("id") == effective_id else ""
                    if model_name:
                        lines.append(f"{sc}{dot} {name} ({model_name}){is_current}")
                    else:
                        lines.append(f"{sc}{dot} {name}{is_current}")
                lines.append("")

            if source == "session_override" and effective:
                sc = effective.get("shortcode", "?")
                lines.append(
                    f"**Current:** {effective.get('name', 'unknown')} (#{sc}) — session override")
                if current and current.get("id") != effective.get("id"):
                    dsc = current.get("shortcode", "?")
                    lines.append(
                        f"**Agent default:** {current.get('name', 'unknown')} (#{dsc})")
            elif effective:
                sc = effective.get("shortcode", "?")
                suffix = " — fallback" if source == "fallback" else ""
                lines.append(
                    f"**Current:** {effective.get('name', 'unknown')} (#{sc}){suffix}")
            else:
                lines.append("**Current:** none")
            lines.append("")
            lines.append("Type /model <number> or /model <provider/model> to switch.")
            if is_compact:
                return "\n".join(lines)
            return "\n\n".join(l for l in lines if l)

        # Set model
        new_model_id = args.strip()

        # Try shortcode first (numeric input)
        model = None
        if new_model_id.isdigit():
            model = db.get_model_by_shortcode(int(new_model_id))

        if not model:
            model = db.get_model_by_id(new_model_id)
        if not model:
            model = db.get_model_by_model_name(new_model_id)

        if not model:
            return f"Model '{new_model_id}' not found. Type /model to see available models."

        success = db.set_agent_model(agent_id, model["id"])
        if not success:
            return f"Failed to set model to '{new_model_id}'."

        sc = model.get("shortcode", "?")
        model_name = model.get("name", "unknown")
        model_model = model.get("model_name", "")
        if model_model:
            return f"Model set to: {model_name} ({model_model}) [#{sc}]"
        else:
            return f"Model set to: {model_name} [#{sc}]"

    command_registry.register(
        "model",
        model_handler,
        "Show or switch LLM model — /model, /model list|ls, /model [number|provider/model]",
        parameters=[{"name": "action", "options": ["current", "list", "set"]}, {"name": "model"}],
    )

    # /fast — Session-scoped Codex Priority Processing toggle
    def fast_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        import json

        from backend.provider.codex_client import model_supports_fast_mode
        from models.chat import agent_chat_manager
        from models.db import db

        model = db.get_agent_model(agent_id)
        model = db.resolve_model_config(model) if model else {}
        if (model.get("api_format") != "codex"
                or not model_supports_fast_mode(model.get("model_name"))):
            return "Fast mode is not supported by the current model."

        chat_db = agent_chat_manager.get(agent_id)
        raw = chat_db.get_session_state(session_id)
        try:
            session_data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            session_data = {}
        if not isinstance(session_data, dict):
            session_data = {}

        action = args.strip().lower()
        if action in ("", "status"):
            mode = "on" if session_data.get("service_tier") == "priority" else "off"
            return f"Fast mode: {mode}."
        if action in ("on", "fast"):
            session_data["service_tier"] = "priority"
            reply = "Fast mode enabled for this session (higher credit usage)."
        elif action in ("off", "normal"):
            session_data.pop("service_tier", None)
            reply = "Fast mode disabled for this session."
        else:
            return "Usage: /fast [on|off|status]"

        chat_db.upsert_session_state(session_id, json.dumps(session_data))
        return reply

    command_registry.register(
        "fast",
        fast_handler,
        "Show or set Codex Fast mode for this session — /fast [on|off|status]",
        parameters=[{"name": "mode", "options": ["on", "off", "status", "fast", "normal"]}],
    )



    # /sub — Spawn a sub-agent with a direct task (requires subagent skill)
    def sub_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
        ctx: Optional[CommandContext] = None,
    ) -> str:
        # Plugin wrappers may drop the ctx kwarg; fall back to the contextvar.
        ctx = ctx or current_command_context()
        if not args or not args.strip():
            if ctx and (ctx.attachments or ctx.image_url
                        or leading_attachment_marker_ids(ctx.raw_message)):
                return (
                    "Usage: /sub <task description>\n"
                    "Your attachment was received, but a task description is "
                    "required — no sub-agent was spawned. Send the file again "
                    "with `/sub <what the sub-agent should do>`."
                )
            return "Usage: /sub <task description>"

        from models.db import db

        # Super agents have implicit access to all skills
        super_agent = db.get_super_agent()
        is_super = super_agent and super_agent.get('id') == agent_id
        if not is_super:
            skills = db.get_agent_skills(agent_id)
            if "subagent" not in skills:
                return "This command requires the `subagent` skill to be assigned to this agent."

        # Fetch parent agent
        parent_agent = db.get_agent(agent_id)
        if not parent_agent:
            return "Error: Agent not found."

        # Spawn sub-agent
        from backend.subagent_manager import subagent_manager
        try:
            sub_id = subagent_manager.spawn(parent_agent)
        except ValueError as e:
            return f"Failed to spawn sub-agent: {e}"

        # Resolve report_to destination
        from backend.agent_report_to import resolve_report_to_for_subagent_spawn
        report_to_id, report_to_channel_id, _ = resolve_report_to_for_subagent_spawn(
            agent_id, external_user_id, channel_id
        )

        # Forward attachments sent with the command: clone each verified parent
        # row into a row/file owned by the sub-agent's own session, so native
        # vision and read_attachment work without relaxing access control.
        rows: List[Dict[str, Any]] = []
        rejected = 0
        if ctx:
            rows, rejected = _collect_command_attachments(ctx, agent_id, session_id)
        from backend.agent_runtime.native_images import MAX_IMAGES
        image_rows = [r for r in rows if _is_image_attachment(r)]
        over_limit = image_rows[MAX_IMAGES:]
        over_ids = {r['id'] for r in over_limit}
        rows = [r for r in rows if r['id'] not in over_ids]

        sub_session = None
        infos: List[Dict[str, Any]] = []
        failed = 0
        if rows:
            try:
                sub_session = db.get_or_create_session(
                    sub_id, f"__agent__{agent_id}", channel_id, db_agent_id=agent_id)
            except Exception as e:
                _logger.warning("/sub: could not resolve session for %s: %s", sub_id, e)
            for row in rows:
                if not sub_session:
                    failed += 1
                    continue
                try:
                    infos.append(_clone_attachment_for_subagent(row, sub_id, sub_session))
                except Exception as e:
                    failed += 1
                    _logger.warning("/sub: failed to forward attachment %s to %s: %s",
                                    row.get('id'), sub_id, e, exc_info=True)

        # Build task message with direct-spawn prefix
        task_text = args.strip()
        if infos:
            markers = "\n".join(_attachment_marker(i) for i in infos)
            message = SUBAGENT_USER_DIRECT_PREFIX + markers + "\n\n" + task_text
        else:
            message = SUBAGENT_USER_DIRECT_PREFIX + task_text

        metadata = {
            "agent_message": True,
            "from_agent_id": agent_id,
            "subagent_user_direct": True,
            "report_to_id": report_to_id,
            "report_to_channel_id": report_to_channel_id,
        }
        if infos:
            metadata["attachment_infos"] = infos

        # Send task message to the sub-agent. With attachments, target the exact
        # session the clones belong to (no fallback rerouting).
        from backend.agent_runtime.notifier import notify_agent
        result = notify_agent(
            agent_id=sub_id,
            tag="SUBSPAWN",
            message=message,
            external_user_id=f"__agent__{agent_id}",
            channel_id=channel_id,
            session_id=sub_session if infos else None,
            dedup=False,
            trigger_llm=True,
            metadata=metadata,
        )

        if not result.get("success"):
            reason = result.get("reason", "unknown")
            return f"Sub-agent spawned ({sub_id}) but failed to deliver task: {reason}."

        notes = []
        if infos:
            notes.append(f"{len(infos)} attachment{'s' if len(infos) != 1 else ''} forwarded")
        if over_limit:
            notes.append(f"{len(over_limit)} image(s) not forwarded — limit is {MAX_IMAGES} per task")
        if failed:
            notes.append(f"{failed} attachment(s) could not be forwarded")
        if rejected:
            notes.append(f"{rejected} attachment(s) not found in this session")
        if ctx and ctx.image_url and not image_rows:
            notes.append("the image was not stored as an attachment, so it was not forwarded")
        reply = f"Sub-agent spawned: **{sub_id}** — task sent."
        if notes:
            reply += " (" + "; ".join(notes) + ")"
        return reply

    command_registry.register(
        "sub",
        sub_handler,
        "Spawn a sub-agent with a direct task",
    )

    # /detach — Hand off the running long-running process to a background watcher
    def detach_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from backend.agent_runtime import agent_runtime
        from backend.agent_runtime import monitors
        from backend.agent_runtime.background_jobs import background_jobs

        jobs = background_jobs.running_for_session(session_id)
        if not jobs:
            return (
                "No running background process found for this session. "
                "Check with /jobs."
            )

        already = monitors.monitored_job_ids(agent_id, session_id)
        pending = [j for j in jobs if j.job_id not in already]
        if not pending:
            names = ", ".join(f"`{j.command}`" for j in jobs)
            return (f"Already monitored: {names}.\n"
                    "I'll report back when they finish. See /jobs.")

        # End the current polling turn so the agent stops waiting and can chat.
        agent_runtime.request_stop(session_id)

        agent = {
            'agent_id': agent_id, 'session_id': session_id,
            'user_id': external_user_id, 'channel_id': channel_id,
        }
        attached, failed = [], []
        for job in pending:
            res = monitors.attach(agent, target={'job_id': job.job_id},
                                  when={'on_exit': True},
                                  note='attached via /detach')
            (failed if res.get('error') else attached).append(job)

        if not attached:
            return "Failed to detach: could not attach the monitor."

        names = ", ".join(f"`{j.command}`" for j in attached)
        msg = (f"Monitoring {len(attached)} background job(s): {names}.\n"
               "They keep running — I'll report back when they finish (even if "
               "the server restarts). Check anytime with /jobs.")
        if failed:
            msg += f"\nCould not monitor {len(failed)} job(s)."
        return msg

    command_registry.register(
        "detach",
        detach_handler,
        "Stop waiting on the running long-running process and monitor it instead",
    )

    # /jobs — List background jobs tracked for this session
    def jobs_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        import time as _time
        from backend.agent_runtime import monitors
        from backend.agent_runtime.background_jobs import (
            background_jobs, refresh_statuses)
        from models.db import db

        # Nothing polls these in the background, so refresh on demand — one
        # round-trip for the whole session.
        try:
            agent = db.get_agent(agent_id) or {}
            refresh_statuses(session_id, {**agent, 'agent_id': agent_id})
        except Exception:
            pass

        by_job = {}
        loose = []
        for m in monitors.list_for_session(agent_id, session_id):
            (by_job.setdefault(m['job_id'], []) if m.get('job_id')
             else loose).append(m)

        lines = []
        for j in background_jobs.list_for_session(session_id):
            if j.status == 'running':
                state = f"⏳ running, {int(_time.time() - j.started_at)}s"
            else:
                code = '' if j.exit_code is None else f" (exit {j.exit_code})"
                state = f"✅ {j.status}{code}"
            watchers = by_job.get(j.job_id) or []
            watch = (" · 👁 " + "; ".join(m['condition'] for m in watchers)
                     if watchers else " · unmonitored")
            log = f" · log: {j.log_file}" if j.log_file else ""
            lines.append(f"- `{j.job_id}` `{j.command}` — {state}{watch}{log}")

        for m in loose:
            lines.append(f"- `{m['monitor_id']}` watching `{m['watching']}` "
                         f"— 👁 {m['condition']}")

        if not lines:
            return ("No background jobs or monitors for this session. "
                    "Background processes run unwatched unless a monitor is "
                    "attached to them.")
        return "**Background jobs:**\n" + "\n".join(lines)

    command_registry.register(
        "jobs",
        jobs_handler,
        "List background jobs for this session and their monitors",
    )

    # /kb-organize — Manually trigger KB organizer sub-agent for the current agent
    def kb_organize_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        from backend.agent_runtime.memory_manager import (
            trigger_kb_organizer, resolve_kb_organizer_mode, sefton_tidy_agent,
        )
        from models.db import db
        agent = db.get_agent(agent_id)
        if agent and resolve_kb_organizer_mode(agent) == 'sefton':
            return sefton_tidy_agent(agent_id, keep_session=True)
        return trigger_kb_organizer(agent_id, session_id, keep_session=True)

    command_registry.register(
        "kb-organize",
        kb_organize_handler,
        "Manually trigger KB organizer sub-agent for the current agent",
    )

    # /dump -- Dump current session as JSONL file for download
    def dump_handler(
        session_id: str,
        agent_id: str,
        external_user_id: str,
        channel_id: Optional[str],
        args: str,
    ) -> str:
        """Dump the current agent session JSONL file and send it to the user."""
        import shutil
        from models.chatlog import chatlog_manager
        from models.db import db
        from backend.agent_runtime import agent_runtime

        hash_part = session_id
        if hash_part.startswith(f'{agent_id}-'):
            hash_part = hash_part[len(agent_id) + 1:]
        # A sub-agent's session (organizer/explorer) is persisted under its PARENT's
        # agent dir, so resolve the owning agent; ChatLog owns the path logic.
        owner_id = db._find_agent_for_session(session_id) or agent_id
        jsonl_path = chatlog_manager.get(owner_id, session_id)._path

        if not os.path.exists(jsonl_path):
            return f"Session log not found: {jsonl_path}"

        if os.path.getsize(jsonl_path) == 0:
            return "Session log is empty. No messages to dump yet."

        # Create a snapshot copy so the live file is not affected
        dump_path = f"/tmp/dump-{agent_id}-{hash_part}.jsonl"
        try:
            shutil.copy2(jsonl_path, dump_path)
        except Exception as e:
            _logger.error("Failed to copy session log: %s", e, exc_info=True)
            return f"Failed to create dump file: {e}"

        # Send the dump file to the user via the chat UI
        caption = f"Session dump: {session_id}"
        mime_type = "application/jsonl"
        try:
            success = agent_runtime.send_file_as_bot(
                session_id, dump_path, caption, mime_type
            )
        except Exception as e:
            _logger.error("Failed to send dump file: %s", e, exc_info=True)
            # Clean up the dump file on failure
            try:
                os.remove(dump_path)
            except Exception:
                pass
            return f"Failed to send dump file: {e}"

        return f"Session dump sent as: dump-{agent_id}-{hash_part}.jsonl"

    command_registry.register(
        "dump",
        dump_handler,
        "Dump current session as JSONL file for download",
    )

# Register builtins at import time
_register_builtins()
