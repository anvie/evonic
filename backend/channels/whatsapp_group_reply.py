"""Decide whether an implicit WhatsApp group request needs an agent turn."""

import json
import re
import time
from dataclasses import dataclass

from backend.agent_decisions import BUILTIN_DECISION_SPECS, PROFILE_VERSION, WHATSAPP_GROUP_REPLY
from backend.tools.lib.decision_models import DecisionCancellation, parse_schema
from backend.tools.lib.decision_runtime import (
    MAX_PAYLOAD_BYTES, DecisionRuntime, DecisionRuntimeError, DecisionRuntimeErrorCode, RuntimeRequest,
    redact_decision_text,
)

GROUP_REQUIRE_MENTION_OR_REPLY = 'group_require_mention_or_reply'
_SPEC = BUILTIN_DECISION_SPECS[WHATSAPP_GROUP_REPLY]
_WINDOW = 10


@dataclass(frozen=True)
class GroupReplyDecision:
    reply: bool
    warning: str | None = None
    runtime_failure: bool = False


def configuration_warning(db):
    """Check local configuration without contacting a provider from the settings UI."""
    try:
        profile = db.get_decision_profile(WHATSAPP_GROUP_REPLY)
        if not profile:
            return 'The WhatsApp Group Reply profile is missing.'
        if not profile['enabled'] or profile['mode'] != 'enforce':
            return 'Enable WhatsApp Group Reply in Enforce mode.'
        if (profile['policy_version'] != PROFILE_VERSION
                or parse_schema(profile['schema']) != parse_schema(_SPEC.schema)):
            return 'The WhatsApp Group Reply profile is invalid.'
        primary = profile.get('primary_model_id')
        ids = ([primary, *profile['fallback_model_ids']] if primary
               else db.get_default_decision_model_ids())
        if not any((db.get_model_by_id(mid) or {}).get('enabled') for mid in ids):
            return 'Configure an enabled decision model for WhatsApp Group Reply.'
        db.validate_decision_profile(profile, existing=profile)
    except Exception:
        return 'Check the WhatsApp Group Reply profile and its model settings.'
    return None


def add_group_reply_warning(channel, db, manager):
    if (channel.get('type') in ('whatsapp', 'whatsapp_shared')
            and (channel.get('config') or {}).get(GROUP_REQUIRE_MENTION_OR_REPLY) is False):
        instance = manager.get_channel_instance(channel['id'])
        # Recheck local settings so fixed configuration errors disappear immediately.
        last = getattr(instance, 'last_group_decision', None)
        warning = configuration_warning(db)
        if not warning and last and last.runtime_failure:
            warning = last.warning
        if warning:
            channel['group_reply_warning'] = (
                warning + ' Messages without a mention or direct reply are stored silently.'
            )


def _failure_warning(reason):
    # The credential gate refuses the request before any provider is contacted, so
    # pointing at Decision Models and provider connectivity would misdirect the fix.
    if reason == DecisionRuntimeErrorCode.SECRET_DETECTED.value:
        return ('WhatsApp Group Reply skipped a recent group message that looks like a credential '
                f'({reason}); no decision model was asked. A mention or a direct reply still reaches the agent.')
    return f'WhatsApp Group Reply failed ({reason}). Check Decision Models and provider connectivity.'


def _message(role, content):
    # Keep speaker names and quotes, omit attachment paths and group routing metadata.
    content = content.split('\n[Attached:', 1)[0]
    if role == 'user':
        content = re.sub(r'^\[WhatsApp group.*? — message from (.*?)\]', r'\1:', content, count=1)
        content = re.sub(r' \(\d+\):\n', ':\n', content, count=1)
    # Mask before clipping: otherwise the tail can expose part of a long
    # credential after the assignment label has been cropped away.
    content = redact_decision_text(' '.join(content.split()))
    if len(content) > 1200:
        content = content[:600] + ' … ' + content[-600:]
    return {'role': role, 'content': content}


def _fit_messages(messages):
    # Ten long Unicode messages plus a burst can exceed the runtime's byte cap.
    # Keep every speaker and both ends of each long message. Reserve space for
    # the schema, agent name and runtime envelope.
    budget = MAX_PAYLOAD_BYTES - 8192
    while len(json.dumps(messages, ensure_ascii=False).encode('utf-8')) > budget:
        longest = max(messages, key=lambda entry: len(entry['content']))
        text = longest['content']
        keep = len(text) // 4
        if keep < 2:
            break
        longest['content'] = text[:keep] + ' … ' + text[-keep:]


def _group_history(db, agent_id, session_id, limit, before_id):
    """The notifier stores internal prompts as user messages in the same session."""
    history = []
    # Backfill skipped rows, bounding work even in a monitor-heavy session.
    for _ in range(5):
        rows, more = db.get_session_messages_full(
            session_id, agent_id=agent_id, limit=limit, before_id=before_id)
        for row in reversed(rows):
            meta = row.get('metadata') or {}
            if row['role'] == 'user' and (
                meta.get('monitor_id') or meta.get('monitor_state')
                or row['content'].lstrip().startswith(('[SYSTEM/', '[SYSTEM]', '[MONITOR]'))
            ):
                continue
            history.append(row)
            if len(history) == limit:
                break
        if len(history) == limit or not rows or not more:
            break
        before_id = rows[0]['id']
    return reversed(history)


def decide_group_reply(db, agent, session_id, current, *, before_id=None) -> GroupReplyDecision:
    """Only a validated true starts a turn."""
    warning = configuration_warning(db)
    if warning:
        return GroupReplyDecision(False, warning)
    try:
        # Treat a burst as one request. Read history strictly before the
        # saved range so its fragments never appear twice in the decision.
        history = _group_history(db, agent['id'], session_id,
                                 _WINDOW if len(current) > 1 else _WINDOW - 1, before_id)
        messages = []
        for row in history:
            entry = _message(row['role'], row['content'])
            if row['role'] == 'user' and (row.get('metadata') or {}).get('whatsapp_group_direct') is True:
                entry['addressed_to_assistant'] = True
            messages.append(entry)
        content = '\n'.join(_message('user', text)['content'] for text in current)
        if len(current) > 1:
            content = redact_decision_text(content)
        if len(content) > 8000:
            content = content[:4000] + ' … ' + content[-4000:]
        messages.append({'role': 'user', 'content': content})
        _fit_messages(messages)
        agent_name = redact_decision_text(agent.get('name') or agent['id'])[:160]
        result = DecisionRuntime(db).invoke(RuntimeRequest(
            profile_key=WHATSAPP_GROUP_REPLY, profile_version=PROFILE_VERSION,
            input_context={'agent_name': agent_name, 'messages': messages},
            channel='whatsapp', rate_limit_key=WHATSAPP_GROUP_REPLY,
            cancellation=DecisionCancellation(deadline_unix_ms=int(time.time() * 1000) + 3000),
        ))
        if result.error:
            reason = result.error.code.value
        elif (len(result.fields) == 1 and result.fields[0].key == 'reply'
              and isinstance(result.fields[0].value, bool)):
            return GroupReplyDecision(result.fields[0].value)
        else:
            reason = 'invalid_result'
    except DecisionRuntimeError as exc:
        reason = exc.code.value
    except Exception:
        reason = 'runtime_error'
    return GroupReplyDecision(False, _failure_warning(reason), runtime_failure=True)
