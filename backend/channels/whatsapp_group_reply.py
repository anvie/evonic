"""Decide whether an implicit WhatsApp group request needs an agent turn."""

import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from backend.agent_decisions import BUILTIN_DECISION_SPECS, PROFILE_VERSION, WHATSAPP_GROUP_REPLY
from backend.tools.lib.decision_models import DecisionCancellation, parse_schema
from backend.tools.lib.decision_runtime import (
    MAX_PAYLOAD_BYTES, DecisionRuntime, DecisionRuntimeError, DecisionRuntimeErrorCode, RuntimeRequest,
    redact_decision_text,
)

LEGACY_CHANNEL_RULE = 'group_require_mention_or_reply'
AGENT_GROUP_RULE = 'whatsapp_group_require_mention_or_reply'
_SPEC = BUILTIN_DECISION_SPECS[WHATSAPP_GROUP_REPLY]
_WINDOW = 10


class GroupMembers:
    """Recent display names learned locally per group, scoped to one channel."""

    def __init__(self):
        self._groups = OrderedDict()
        self._lock = threading.Lock()

    def remember(self, group, sender, name):
        name = ' '.join((name or '').split())[:64]
        if not sender or not any(c.isalpha() for c in name):
            return
        with self._lock:
            members = self._groups.setdefault(group, OrderedDict())
            self._groups.move_to_end(group)
            members[sender] = name
            members.move_to_end(sender)
            if len(members) > 256:
                members.popitem(last=False)
            if len(self._groups) > 128:
                self._groups.popitem(last=False)

    def names(self, group):
        with self._lock:
            return list(reversed(self._groups[group].values())) if group in self._groups else []


_SENDER = re.compile(r'^\[WhatsApp group.*? — message from (.*?) \(\d+\)\]\n')
_GREETING = re.compile(r'^(?:(?:hai|halo|hi|hey|pak|bu|mas|mbak|kak|bang)[,!.]?\s+)*', re.I)
_REQUEST = re.compile(r'^(?:$|[,!:?]|\s+(?:minta\s+)?(?:tolong|bantu|bisa|please|coba|mohon|cek)\b)')
_VOCATIVE = re.compile(r'(?:[,，\n]\s*|\b(?:ya|dong|please|pak|bu|mas|mbak|kak|bang)\s+)@?$')
_DIRECT_REQUEST = re.compile(r'^(?:tolong|bisa|boleh|bantu|mohon|coba|please|cek)\b')
_OBJECT = re.compile(r'\b(?:dari|untuk|ke|oleh|punya|milik|sama|dengan|tentang|from|for|by|to|with)\s+$')


def addresses_member(text, names, agent_name):
    """Match a salutation at either end, keeping references to other people intact."""
    body = _GREETING.sub('', text.strip(), count=1).casefold()
    if not body:
        return False
    agent = agent_name.strip().casefold()
    target = body.removeprefix('@')
    if agent and target.startswith(agent) and re.match(r'(?:$|[\s,!:?])', target[len(agent):]):
        return False
    if body.startswith('@'):
        # Plain typed @names can arrive without WhatsApp mention metadata.
        return bool(re.match(r'@\w+', body))
    tail = body.rstrip(' \t\n.,!?…。，！？')
    for name in names:
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip().casefold()
        first = name.split()[0]
        for alias in {name, first}:
            if alias == agent or (alias != name and len(alias) < 3):
                continue
            if body.startswith(alias) and _REQUEST.match(body[len(alias):]):
                return True
            if not tail.endswith(alias):
                continue
            prefix = tail[:-len(alias)]
            if not prefix or _VOCATIVE.search(prefix):
                return True
            if (prefix[-1].isspace() and _DIRECT_REQUEST.match(body)
                    and not _OBJECT.search(prefix)):
                return True
    return False


@dataclass(frozen=True)
class GroupReplyDecision:
    reply: bool
    warning: str | None = None
    runtime_failure: bool = False


def requires_group_mention(agent):
    return (agent or {}).get(AGENT_GROUP_RULE, 1) != 0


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


def group_reply_warning(db, last=None):
    # Recheck local settings so fixed configuration errors disappear immediately.
    warning = configuration_warning(db)
    if not warning and last and last.runtime_failure:
        warning = last.warning
    if warning:
        return warning + ' Messages without a mention or direct reply are stored silently.'


def add_group_reply_warnings(channels, db, manager):
    from models.mixins.channels import whatsapp_group_agent_ids

    if not any(ch.get('type') in ('whatsapp', 'whatsapp_shared') for ch in channels):
        return
    implicit = db.get_whatsapp_group_decision_agent_ids()
    for ch in channels:
        assigned = whatsapp_group_agent_ids(ch.get('type'), ch.get('agent_id'), ch.get('config'))
        if implicit.isdisjoint(assigned):
            continue
        instance = manager.get_channel_instance(ch['id'])
        warning = group_reply_warning(db, getattr(instance, 'last_group_decision', None))
        if warning:
            ch['group_reply_warning'] = warning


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
    content = re.sub(r'(?<!\w)@\d+\b', '@member', content)
    content = redact_decision_text(' '.join(content.split()))
    if len(content) > 1200:
        content = content[:600] + ' … ' + content[-600:]
    return {'role': role, 'content': content}


def _fit_messages(messages):
    # Ten long Unicode messages plus a burst can exceed the runtime's byte cap.
    # Keep every speaker and both ends of each long message. Reserve space for
    # the schema, role description, member names and runtime envelope.
    budget = MAX_PAYLOAD_BYTES - 12288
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


def decide_group_reply(db, agent, session_id, current, *, before_id=None, member_names=()) -> GroupReplyDecision:
    """Only a validated true starts a turn."""
    try:
        # Treat a burst as one request. Read history strictly before the
        # saved range so its fragments never appear twice in the decision.
        history = _group_history(db, agent['id'], session_id,
                                 _WINDOW if len(current) > 1 else _WINDOW - 1, before_id)
        names = list(member_names)
        messages = []
        for row in history:
            if row['role'] == 'user':
                sender = _SENDER.match(row['content'])
                if sender and sender[1].strip():
                    names.append(sender[1].strip()[:64])
            entry = _message(row['role'], row['content'])
            if row['role'] == 'user' and (row.get('metadata') or {}).get('whatsapp_group_direct') is True:
                entry['addressed_to_assistant'] = True
            elif (row.get('metadata') or {}).get('whatsapp_group_other'):
                entry['addressed_to_member'] = True
            messages.append(entry)
        agent_name = agent.get('name') or agent['id']
        # A buffered continuation such as "tolong cek" belongs to the same
        # addressee as the leading salutation. Explicit bot mentions bypass this.
        if any(addresses_member(text.partition('\n')[2], names, agent_name) for text in current):
            return GroupReplyDecision(False)
        warning = configuration_warning(db)
        if warning:
            return GroupReplyDecision(False, warning)
        content = '\n'.join(_message('user', text)['content'] for text in current)
        if len(current) > 1:
            content = redact_decision_text(content)
        if len(content) > 8000:
            content = content[:4000] + ' … ' + content[-4000:]
        messages.append({'role': 'user', 'content': content})
        _fit_messages(messages)
        # Share only relevant display names, never a directory of group members.
        dialogue = ' '.join(m['content'] for m in messages).casefold()
        participants = []
        for name in dict.fromkeys(names):
            folded = name.casefold()
            if folded in dialogue and re.search(r'(?<!\w)' + re.escape(folded) + r'(?!\w)', dialogue):
                participants.append(redact_decision_text(name)[:48])
                if len(participants) == _WINDOW:
                    break
        context = {'agent_name': redact_decision_text(agent_name)[:160],
                   'member_names': participants, 'messages': messages}
        description = ' '.join((agent.get('description') or '').split())
        if description:
            context['agent_description'] = redact_decision_text(description)[:500]
        result = DecisionRuntime(db).invoke(RuntimeRequest(
            profile_key=WHATSAPP_GROUP_REPLY, profile_version=PROFILE_VERSION,
            input_context=context,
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
