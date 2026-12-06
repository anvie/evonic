"""
CMP single-pass turn detector — decision-model-led routing, LLM fallback.

The `cmp.path_route` Decision Profile routes the turn first (route, target,
reference pin); the LLM is then only asked to name a new path. When the
profile is off, unconfigured or fails, the original single LLM pass below
decides everything.

LLM fallback pass: fully LLM-led routing plus card upkeep.

ONE LLM call per turn returns a structured op envelope: the 4-class boundary
route, a delta for the ACTIVE path's card (outcome/new facts/new artifacts)
and, on branches, the new path's name — replacing the former three separate
calls (boundary classification, switch-time card generation, path naming).
The envelope is applied by deterministic code (store.apply_card_delta and
the orchestrator); the LLM never rewrites established node ids, titles,
actions or edges. Keyword-based short-circuits proved unreliable twice in
live use (generic word overlap swallowing a new task; approval particles
like 'oke'/'ya' swallowing a return question), so there are none: situational
knowledge that guards used to encode is passed to the LLM as context instead
— the active path's plan-approval state, the just-delivered reply, and
task-graph progress.

What stays deterministic is only what cannot be a judgment call:
  - empty messages (nothing to classify),
  - validating the LLM's target against the live graph,
  - defaulting to `continue` on any LLM failure or unparseable verdict
    (precision-first: a false branch severs context; a missed branch
    only costs tokens).
"""
from __future__ import annotations

import logging
import re

from backend.agent_runtime.cmp import prompts

_logger = logging.getLogger(__name__)

# A message this short can't express a new task subject → never switch on it
# (retry/ack/continuation). Explicit path-id mentions bypass this rail.
# Kept at 2: three-word messages routinely carry a subject in Indonesian
# ("balik ke laporan", "cek invoice Intan") and must reach the LLM.
_SHORT_MSG_MAX_WORDS = 2

_ROUTES = {'continue', 'return', 'dep_branch', 'indep_branch'}

# Tolerate models fusing the target into the route ("return:A1").
_ROUTE_TARGET_RE = re.compile(r'^(return|dep_branch)[:\s]+([A-Za-z]+\d+)$')

_PID_RE = re.compile(r'\b[A-Z]+\d+\b')


def _render_cards_for_llm(cmp: dict, ms=None, recent_tail: str = '') -> tuple:
    """(map_text, active_card, other_cards) compact text views for the LLM.
    Prompt cost follows the lifecycle tiers: archived paths are title-only
    in the map and contribute no card. Map lines carry the path's
    parentage ("builds on A1") so the LLM can pick correct return /
    dep_branch targets and resolve "back to the parent"."""
    from backend.agent_runtime.cmp.store import path_status
    lines = []
    for pid in sorted(cmp['paths']):
        p = cmp['paths'][pid]
        deps = p.get('depends_on') or []
        dep_note = f", builds on {'+'.join(deps)}" if deps else ''
        if pid == cmp['active_id']:
            marker = f" (ACTIVE{dep_note})"
        elif path_status(p) == 'archived':
            tags = ', '.join((p.get('tags') or [])[:6])
            tag_note = f" · tags: {tags}" if tags else ''
            lines.append(f"- {pid}: {p.get('title')} (archived{dep_note}){tag_note}")
            continue
        else:
            marker = f" ({path_status(p)}{dep_note})"
        lines.append(f"- {pid}: {p.get('title')}{marker} — {p.get('outcome') or p.get('goal') or ''}")
    map_text = '\n'.join(lines)

    def card_text(p):
        parts = [f"{p['id']}: {p.get('title')}",
                 f"goal: {p.get('goal') or ''}",
                 f"outcome: {p.get('outcome') or ''}"]
        parts.extend(p.get('key_facts') or [])
        if p.get('artifacts'):
            parts.append('artifacts: ' + ', '.join(p['artifacts']))
        return '\n'.join(parts)

    active = card_text(cmp['paths'][cmp['active_id']])
    # Situational context the removed guards used to encode — the LLM needs
    # it to route approval replies and detect finished-deliverable branches.
    if ms is not None:
        if ms.mode == 'plan':
            active += ("\nstate: this path's plan is AWAITING USER APPROVAL — "
                       "approval or consent replies mean CONTINUE")
    if recent_tail:
        active += f"\nlast assistant reply (what was just delivered): {recent_tail}"
    others = '\n\n'.join(card_text(p) for pid, p in sorted(cmp['paths'].items())
                         if pid != cmp['active_id']
                         and path_status(p) != 'archived')
    return map_text, active, others or '(none)'


# Typographic quotes some models (e.g. Gemma) emit instead of ASCII quotes,
# which would otherwise make the JSON envelope unparseable.
_SMART_QUOTES = str.maketrans({'“': '"', '”': '"', '„': '"',
                               '‘': "'", '’': "'", '′': "'"})


def _parse_envelope(content: str) -> dict | None:
    """Normalize the LLM's JSON op envelope. Returns None when no usable
    object is present (caller falls back to continue).

    A truncated tail (reasoning burned the token budget mid-object) is
    repaired: the envelope orders route/target/new_path first precisely so
    they survive truncation — losing the card delta costs a turn of card
    freshness, losing the route would mis-file the whole turn."""
    from backend.agent_runtime.llm_json import (complete_truncated_json,
                                                extract_first_json)
    content = content.translate(_SMART_QUOTES)
    # Prefer the object that actually carries the route, so a distractor JSON
    # in the model's prose (an example, or a nested new_path/card object the
    # model emitted first) does not shadow the real envelope.
    env = extract_first_json(content, require_key='route')
    # No dict, or a dict without a route (a truncated envelope's first
    # COMPLETE object is a nested one, e.g. new_path) → try tail repair.
    if not isinstance(env, dict) or 'route' not in env:
        env = complete_truncated_json(content) or env
    if not isinstance(env, dict):
        return None
    route = str(env.get('route') or '').strip().lower()
    target = str(env.get('target') or '').strip().upper() or None
    fused = _ROUTE_TARGET_RE.match(route)
    if fused:
        route, target = fused.group(1), fused.group(2).upper()
    if route not in _ROUTES:
        return None
    new_path = env.get('new_path') if isinstance(env.get('new_path'), dict) else None
    card = env.get('card') if isinstance(env.get('card'), dict) else None
    pin_raw = env.get('pin') if isinstance(env.get('pin'), list) else []
    pin = [str(x).strip().upper() for x in pin_raw if str(x or '').strip()][:5]
    return {'route': route, 'target': target, 'new_path': new_path,
            'card_delta': card, 'pin': pin}


_MAX_ROUTE_CANDIDATES = 8


def _route_candidates(cmp: dict, text: str) -> list:
    """Up to _MAX_ROUTE_CANDIDATES non-active paths for the decision model,
    best first: lexical hits on the message, the active path's parents, then
    the most recently active. Each gets a `p<N>` slot — the profile schema is
    fixed, so it cannot name session-specific path ids."""
    from backend.agent_decisions import PATH_ROUTE_SLOTS
    from backend.agent_runtime.cmp import store
    paths = cmp['paths']
    order = [h['id'] for h in store.search_cmp_paths(cmp, text, limit=_MAX_ROUTE_CANDIDATES)]
    order += (paths[cmp['active_id']].get('depends_on') or [])
    order += sorted((pid for pid in paths if pid != cmp['active_id']),
                    key=lambda pid: paths[pid].get('last_active') or 0, reverse=True)
    picked = []
    for pid in order:
        if pid in paths and pid != cmp['active_id'] and pid not in picked:
            picked.append(pid)
    out = []
    for slot, pid in zip(PATH_ROUTE_SLOTS, picked[:_MAX_ROUTE_CANDIDATES]):
        p = paths[pid]
        out.append({'slot': slot, 'id': pid, 'title': p.get('title'),
                    'goal': p.get('goal') or p.get('outcome'),
                    'tags': p.get('tags') or [], 'builds_on': p.get('depends_on') or []})
    return out


def _validate_route(cmp: dict, decision: str, target):
    """Check a verdict's target against the live graph. Returns
    (decision, target, note); note is set when the verdict was downgraded."""
    if decision == 'return' and (target not in cmp['paths'] or target == cmp['active_id']):
        return 'continue', None, f'said return:{target} but target is invalid/active'
    if decision == 'dep_branch' and target not in cmp['paths']:
        return 'indep_branch', None, f'said dep_branch:{target} but target unknown — downgraded'
    return decision, target, None


def _name_path_llm(text: str, recent_dialogue: str, session_id: str = None,
                   agent_id: str = None) -> dict | None:
    """Name a new path — the one free-text output the decision model cannot
    give. Returns {'title','action'} or None (mechanical title stays)."""
    try:
        from backend.agent_runtime.llm_json import extract_first_json
        from backend.task_classifier import _get_classifier_client, classifier_chat
        dialogue_block = (f"## Recent conversation (for context)\n{recent_dialogue}\n\n"
                          if recent_dialogue else "")
        response = classifier_chat(
            _get_classifier_client('cmp_model_id'),
            [{"role": "system", "content": prompts.NAME_SYSTEM},
             {"role": "user", "content": prompts.NAME_USER.format(
                 dialogue_block=dialogue_block, user_text=text[:4000])}],
            max_tokens=512, log_label="CMP naming", source="cmp",
            archive_category="naming", session_id=session_id, agent_id=agent_id)
        if not response.get('success'):
            return None
        msg = ((response.get('response', {}).get('choices') or [{}])[0]).get('message', {})
        env = extract_first_json((msg.get('content') or msg.get('reasoning_content') or '')
                                 .translate(_SMART_QUOTES), require_key='title')
        if isinstance(env, dict) and str(env.get('title') or '').strip():
            return {'title': str(env['title']), 'action': str(env.get('action') or '')}
    except Exception:
        _logger.warning("CMP naming call failed — keeping the mechanical title", exc_info=True)
    return None


def _route_by_decision_model(cmp: dict, text: str, recent_dialogue: str):
    """Ask the cmp.path_route profile. Returns (decision, target, pin) with the
    target already mapped from its slot to a path id, or None when the profile
    gave no usable answer (the caller falls back to the LLM)."""
    from backend.agent_decisions import get_builtin_decision_runner, path_route_input
    candidates = _route_candidates(cmp, text)
    values = get_builtin_decision_runner().decide(
        'cmp.path_route',
        path_route_input(text, cmp['paths'][cmp['active_id']], candidates, recent_dialogue))
    if not values:
        return None
    by_slot = {c['slot']: c['id'] for c in candidates}
    target = values['target']
    target = cmp['active_id'] if target == 'active' else by_slot.get(target)
    ref = by_slot.get(values['reference'])
    return values['route'], target, [ref] if ref else []



def _call_turn_llm(cmp: dict, ms, text: str, recent_tail: str,
                   recent_dialogue: str, initializing: bool,
                   session_id: str = None, agent_id: str = None) -> dict | None:
    """The single per-turn LLM call. Returns the normalized envelope, or
    None on any failure (call error, no JSON, unknown route)."""
    from backend.task_classifier import _get_classifier_client, classifier_chat
    map_text, active_card, other_cards = _render_cards_for_llm(cmp, ms, recent_tail)
    dialogue_block = (f"## Recent conversation (for context)\n{recent_dialogue}\n\n"
                      if recent_dialogue else "")
    user_prompt = prompts.TURN_USER.format(
        map_text=map_text, active_card=active_card, other_cards=other_cards,
        dialogue_block=dialogue_block, user_text=text[:4000],
        init_note=prompts.TURN_INIT_NOTE if initializing else "")
    client = _get_classifier_client('cmp_model_id')
    # Assistant prefill: force the reply to begin with the envelope. Some
    # instruction-tuned models (e.g. Gemma) otherwise emit an unbounded
    # step-by-step CoT into reasoning_content and exhaust the token budget
    # before producing any JSON (finish_reason=length, empty content). The
    # prefill skips the CoT and constrains output to the op envelope; OpenAI-
    # compatible servers (llama.cpp) echo it back so parsing is unchanged.
    _PREFILL = '{"route":'
    messages = [{"role": "system", "content": prompts.TURN_SYSTEM},
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": _PREFILL}]
    import time as _time
    _t0 = _time.time()
    content = ''
    # Start at 2048 (the prefill keeps the envelope small, so this succeeds on
    # the first try in the common case — 1024 was too tight and forced frequent
    # length-truncation retries, spiking latency). One exponential retry at 2x
    # (4096) covers the rare over-long envelope; max 2 tries.
    for budget in (2048, 4096):
        response = classifier_chat(client, messages, max_tokens=budget,
                                   log_label="CMP turn",
                                   source="cmp", archive_category="turn",
                                   session_id=session_id, agent_id=agent_id)
        _dur = _time.time() - _t0
        if not response.get('success'):
            _logger.warning("CMP turn LLM call failed [%s] (model=%s, %.1fs) — "
                            "defaulting to continue",
                            response.get('error_type'),
                            getattr(client, 'model', None), _dur)
            return None
        choice = (response.get('response', {}).get('choices') or [{}])[0]
        msg = choice.get('message', {})
        content = (msg.get('content') or msg.get('reasoning_content') or '').strip()
        # If the server returns only the continuation (does not echo the
        # prefill), restore it so the envelope is complete for parsing.
        if content and not content.lstrip().startswith(('{', '```')) \
                and '"route"' not in content[:12]:
            content = _PREFILL + content
        env = _parse_envelope(content)
        if env is not None:
            _logger.info("CMP turn verdict: %s%s (model=%s, %.1fs, delta=%s, named=%s)",
                         env['route'], f" -> {env['target']}" if env['target'] else '',
                         getattr(client, 'model', None), _dur,
                         bool(env['card_delta']), bool(env['new_path']))
            return env
        if choice.get('finish_reason') != 'length' or budget == 4096:
            break
        _logger.info("CMP turn envelope truncated beyond repair at "
                     "max_tokens=%d — retrying with a doubled budget", budget)
    _logger.warning("CMP turn envelope unparseable (model=%s, %.1fs) — "
                    "defaulting to continue. Raw: %.120s",
                    getattr(client, 'model', None), _time.time() - _t0,
                    content or '(empty)')
    return None


def detect(cmp: dict, ms, user_text: str, recent_tail: str = '',
           recent_dialogue: str = '', initializing: bool = False,
           session_id: str = None, agent_id: str = None) -> dict:
    """Classify a user turn in one LLM pass. Returns {'decision', 'target',
    'layer', 'reason', 'new_path', 'card_delta'}.

    recent_tail: excerpt of the agent's latest reply — the just-delivered
    deliverable that raw (pre-switch) cards don't carry; also the substance
    for the card delta.
    recent_dialogue: the last few user↔agent turns, so terse messages
    ('coba lagi', 'yang itu aja') are grounded in what just happened.
    initializing: first message of the session — routing is moot (the only
    path was just created from this message); the call names it instead.
    Every decision — including `continue` — is logged with its reason, so
    'why didn't it branch?' is answerable from the log.
    """
    text = (user_text or '').strip()

    def _done(decision, target, layer, reason, new_path=None, card_delta=None, pin=None):
        _logger.info("CMP detect [%s]: %s%s — %s | active=%s | msg: %.80s",
                     layer, decision, f" -> {target}" if target else '',
                     reason, cmp.get('active_id'), text)
        return {'decision': decision, 'target': target, 'layer': layer,
                'reason': reason, 'new_path': new_path,
                'card_delta': card_delta, 'pin': pin or []}

    if not text:
        return _done('continue', None, 'guard', 'empty message')

    # Safety rail (NOT topic matching): a message this short with no explicit
    # path-id cannot express a new task subject, so it can only be a retry /
    # acknowledgement / continuation of the active work ("coba lagi", "ok",
    # "lanjut", "ulangi ya"). Switching paths is a high-cost, silent action —
    # never justify it on a near-zero-signal message. This prevents an
    # interrupted-turn retry from being misread as a return to another path
    # (live: 'coba lagi' during an active B3 turn switched to A3). Longer
    # messages — including 3-word switch commands like "balik ke laporan" —
    # go to the LLM.
    if (len(text.split()) <= _SHORT_MSG_MAX_WORDS
            and not _PID_RE.search(text) and not initializing):
        return _done('continue', None, 'guard',
                     f'short message (<= {_SHORT_MSG_MAX_WORDS} words), no path id — '
                     'insufficient signal to switch')

    # Decision model first: it routes without any LLM call. Any profile
    # failure (off, no model, timeout, low confidence, malformed) returns None
    # and the LLM pass below decides, exactly as before.
    if not initializing:
        try:
            routed = _route_by_decision_model(cmp, text, recent_dialogue)
        except Exception:
            _logger.debug('Decision Profile cmp.path_route unavailable; using the LLM', exc_info=True)
            routed = None
        if routed is not None:
            cmp.setdefault('stats', {})['detector_decision_calls'] = \
                cmp['stats'].get('detector_decision_calls', 0) + 1
            decision, target, pin = routed
            decision, target, note = _validate_route(cmp, decision, target)
            new_path = None
            if decision in ('dep_branch', 'indep_branch'):
                new_path = _name_path_llm(text, recent_dialogue,
                                          session_id=session_id, agent_id=agent_id)
            return _done(decision, target, 'DecisionModel',
                         f'decision model verdict{f" ({note})" if note else ""}',
                         new_path=new_path, pin=pin)

    try:
        env = _call_turn_llm(cmp, ms, text, recent_tail, recent_dialogue,
                             initializing, session_id=session_id,
                             agent_id=agent_id)
    except Exception:
        _logger.warning("CMP turn call raised — defaulting to continue",
                        exc_info=True)
        env = None
    cmp.setdefault('stats', {})['detector_llm_calls'] = \
        cmp['stats'].get('detector_llm_calls', 0) + 1
    if env is None:
        return _done('continue', None, 'LLM', 'LLM failure/unparseable — default')

    decision, target = env['route'], env['target']
    new_path, card_delta, pin = env['new_path'], env['card_delta'], env.get('pin')
    if initializing:
        # Routing is moot on the first message; only the naming is used.
        return _done('continue', None, 'LLM', 'init naming pass',
                     new_path=new_path, card_delta=None)

    # Validate targets against the live graph; anything off → continue.
    # The card delta stays valid either way (it describes the active path).
    decision, target, note = _validate_route(cmp, decision, target)
    if note:
        return _done(decision, target, 'LLM', f'LLM {note}',
                     new_path=new_path if decision == 'indep_branch' else None,
                     card_delta=card_delta)
    return _done(decision, target, 'LLM', 'LLM verdict',
                 new_path=new_path, card_delta=card_delta, pin=pin)
