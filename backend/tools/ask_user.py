"""
ask_user.py — pause the agent loop and ask the user multiple-choice questions.

Registers the question (the agent page's web UI polls /api/ask_user/pending
and renders it as a card above the chat input; on Telegram the channel shows it as
inline-keyboard buttons on ``ask_user_required``), then blocks until one of:

* the user submits the card or taps the last button → status 'answered'
* the user closes the card or taps Cancel → status 'dismissed'
* the user sends a normal chat message instead → status 'replied_in_chat'
* the user presses Stop → status 'cancelled'
* the agent's ask_user_enabled setting is turned off while waiting → status 'disabled'

There is deliberately no timeout: the card stays open until the user acts.
``question_required`` / ``question_resolved`` are also journaled on the
session's chat stream for any client that wants them.
"""

from __future__ import annotations

import logging
import time
from typing import Any

_logger = logging.getLogger(__name__)

# The active turn is reaped as stale after 15 minutes without journal activity;
# journal a small heartbeat event well inside that window while we wait.
_HEARTBEAT_SECONDS = 60
_POLL_SECONDS = 0.5

_NO_HUMAN_USERS = ('__agent__', '__scheduler__', 'api:')


# External channel types that can show the question (as inline-keyboard buttons).
_SUPPORTED_CHANNEL_TYPES = ('telegram',)


def _enabled_for(agent: dict) -> bool:
    """Read the agent's ``ask_user_enabled`` setting live, so turning it off
    closes a question that is already open."""
    from models.db import db
    row = db.get_agent(agent.get('_db_agent_id') or agent.get('id') or '') or {}
    return bool(row.get('ask_user_enabled', 1))


def _unavailable_reason(agent: dict) -> str | None:
    if agent.get('is_simulation'):
        return 'simulation runs have no user to answer'
    channel_id = agent.get('channel_id')
    if channel_id:
        from models.db import db
        channel = db.get_channel(channel_id) or {}
        if channel.get('type') not in _SUPPORTED_CHANNEL_TYPES:
            return 'this conversation is on a channel that cannot show interactive questions'
    user_id = str(agent.get('user_id') or '')
    # Temporary: `evonic chat` sessions (cli_<os-user>) cannot render the question
    # card yet, so a question would block the turn forever.
    if user_id.startswith('cli_'):
        return 'the terminal chat cannot show interactive questions yet'
    if user_id.startswith(_NO_HUMAN_USERS) or agent.get('from_agent_id'):
        return 'this turn was not started by a human user'
    if not agent.get('session_id'):
        return 'no chat session is attached to this turn'
    return None


def _peek_chat_reply(session_id: str) -> str | None:
    """Return a message the user typed while the question was open, if any.

    The message is left in the session's inject queue: the agent loop drains
    it right after this tool returns, so it lands in the conversation as a
    normal user message (and the web UI clears its "Queued" badge)."""
    from backend.agent_runtime import agent_runtime
    get_queue = getattr(agent_runtime, '_get_inject_queue', None)
    if get_queue is None:
        return None
    inject_queue = get_queue(session_id)
    with inject_queue.mutex:
        if not inject_queue.queue:
            return None
        item = inject_queue.queue[0]
    content = item.get('content') if isinstance(item, dict) else item
    return str(content or '').strip() or '[empty message]'


def execute(agent: dict, args: dict) -> Any:
    if not _enabled_for(agent):
        return {'error': "Ask User Question is disabled for this agent. Enable it in the agent's settings."}

    # A plugin may suppress this tool while the agent runs unattended (the kanban
    # plugin does so while autopilot works a task). build_tools() already hides it,
    # but a tool list built before that condition became true — or one reused from
    # prefetch — can still reach us, so refuse before registering a question that
    # nothing would answer.
    from backend.plugin_manager import suppressed_tool_reason

    suppressed = suppressed_tool_reason(
        agent.get('_db_agent_id') or agent.get('id') or '', 'ask_user',
        session_id=agent.get('session_id'))
    if suppressed:
        return {
            'status': 'unavailable',
            'error': f'Interactive questions are unavailable: {suppressed}. '
                     'Decide using your best judgement and continue the task; '
                     'do not call ask_user again in this conversation.',
        }

    from backend.ask_user_store import browser_notice, build_result, normalize_questions, question_registry

    questions, error = normalize_questions((args or {}).get('questions'))
    if error:
        return {'error': error}

    reason = _unavailable_reason(agent)
    if reason:
        return {
            'status': 'unavailable',
            'error': f'Interactive questions are unavailable: {reason}. '
                     'Do not call ask_user again in this conversation; '
                     'ask the user in plain text instead.',
        }

    from backend.agent_runtime import agent_runtime
    try:
        from backend.realtime_store import realtime_store
    except ImportError:
        # Evonic builds without the realtime journal have no stale-turn reaper
        # either, so the tool works without journaling.
        realtime_store = None

    session_id = agent['session_id']
    agent_id = agent.get('id') or ''
    if agent_runtime.is_stop_requested(session_id):
        return build_result('cancelled', questions)

    turn_id = realtime_store.current_turn_id(session_id) if realtime_store else None
    pending = question_registry.create(session_id, agent_id, questions)

    def publish(event_type: str, payload: dict) -> None:
        # Journal writes with the turn id also refresh the turn's liveness.
        if realtime_store is None:
            return
        try:
            realtime_store.publish('chat', event_type, payload, agent_id=agent_id,
                                   session_id=session_id, turn_id=turn_id)
        except Exception:
            _logger.exception('ask_user: failed to journal %s', event_type)

    def notify_browsers(event_type: str, payload: dict) -> None:
        # Global (not per-session) channel so any open Evonic tab can show a
        # browser notification. No turn id: it expires with the normal retention.
        if realtime_store is None:
            return
        try:
            realtime_store.publish('questions', event_type, payload,
                                   agent_id=agent_id, session_id=session_id)
        except Exception:
            _logger.exception('ask_user: failed to publish %s', event_type)

    def notify_channel(event_name: str, payload: dict) -> None:
        # External channels (Telegram) render the question from event_stream.
        if not agent.get('channel_id'):
            return
        try:
            from backend.event_stream import event_stream
            event_stream.emit(event_name, {
                'question_id': pending.question_id,
                'channel_id': agent['channel_id'],
                'external_user_id': agent.get('user_id'),
                'session_id': session_id,
                **payload,
            })
        except Exception:
            _logger.exception('ask_user: failed to emit %s', event_name)

    publish('question_required', {
        'question_id': pending.question_id,
        'questions': questions,
    })
    notify_channel('ask_user_required', {'questions': questions})
    notify_browsers('question_required', browser_notice(pending, agent.get('name', '')))

    status, chat_reply = 'cancelled', None
    last_heartbeat = time.monotonic()
    try:
        while not pending.event.wait(timeout=_POLL_SECONDS):
            if agent_runtime.is_stop_requested(session_id):
                break
            if not _enabled_for(agent):
                status = 'disabled'
                break
            chat_reply = _peek_chat_reply(session_id)
            if chat_reply is not None:
                status = 'replied_in_chat'
                break
            if turn_id and time.monotonic() - last_heartbeat >= _HEARTBEAT_SECONDS:
                publish('ask_user_waiting', {'question_id': pending.question_id})
                last_heartbeat = time.monotonic()
        if pending.answers is not None:
            # The card won the race; any typed message still reaches the loop.
            status, chat_reply = 'answered', None
        elif pending.dismissed:
            status, chat_reply = 'dismissed', None
    finally:
        question_registry.remove(pending.question_id, status)

    result = build_result(status, questions, pending.answers, chat_reply)
    publish('question_resolved', {
        'question_id': pending.question_id,
        'status': status,
        'answers': pending.answers or [],
        'reply': chat_reply,
    })
    notify_channel('ask_user_resolved', {'status': status, 'answers': pending.answers or []})
    notify_browsers('question_resolved', {'question_id': pending.question_id, 'status': status})
    return result
