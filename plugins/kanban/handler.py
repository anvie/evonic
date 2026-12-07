"""
Kanban Board Plugin — Event Handlers

Handles the full kanban workflow:
- State handler (kanban:pick, kanban:activate, kanban:finish)
- Tool guard (block tools while task is pending)
- Message interceptor (remind agent to update status / log progress)
- Builtin suppressor (hide builtin:update_tasks when kanban skill assigned)
- Scanner/notifier (periodic scan + agent notification via scheduler)
- on_tool_executed, on_kanban_task_created, on_kanban_task_updated, on_schedule_fired
"""
from __future__ import annotations

from typing import Optional

import json as _json
import os
import re
import logging
import threading
import time

from backend.slash_commands import command_registry

PLUGIN_ID = 'kanban'
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_SCHEDULE_NAME = 'kanban_scan'
_STALE_SCHEDULE_NAME = 'kanban_stale_scan'


def _get_owner_name():
    try:
        from models.db import db
        return db.get_setting('owner_name') or 'UI User'
    except Exception:
        return 'UI User'


def _is_autopilot(agent_id: str) -> bool:
    """Check autopilot for an agent via plugin agent settings (default: ON)."""
    try:
        from models.db import db as _db2
        # New pattern (plugin per-agent settings)
        val = _db2.get_setting(f'plugin_agent_setting:kanban:{agent_id}:autopilot')
        if val is not None:
            return val == '1'
        # Legacy fallback
        legacy = _db2.get_setting(f'autopilot:{agent_id}')
        if legacy is not None:
            return legacy == '1'
        # Default: ON
        return True
    except Exception:
        return True


# ─── Shared workflow state ─────────────────────────────────────────────────────

# Workflow state is SESSION-scoped: every map below is keyed by the tuple
# (agent_id, session_id) built with _k(). One agent can run several chat sessions
# at once, and a task picked in one session must never inject reminders, nudges,
# tool guards or ask_user suppression into another session of the same agent.
_pending_tasks: dict = {}            # (agent_id, session_id) -> task_id (acknowledged, not started)
_active_tasks: dict = {}             # (agent_id, session_id) -> task_id (in-progress)
_paused_tasks: dict = {}             # (agent_id, session_id) -> task_id (paused, waiting to resume)
_task_state_since: dict = {}         # (agent_id, session_id) -> float (time.time() when state last entered)
_progress_reminder_armed: dict = {}  # (agent_id, session_id) -> bool
_approval_granted: dict = {}         # (agent_id, session_id) -> task_id (user approved, autopilot=OFF)
_awaiting_approval: set = set()      # (agent_id, session_id) pairs that already presented the task, now waiting silently
_recently_completed: dict = {}       # (agent_id, session_id) -> task_id (just set to done, waiting for final answer)
_notifier_paused: bool = False       # global notifier pause flag (UI toggle)
_logger = logging.getLogger('kanban.handler')


def _k(agent_id: str, session_id) -> tuple:
    """Build the workflow-state key for one session of an agent.

    A missing session id maps to ``(agent_id, '')``, which no real session owns,
    so callers that cannot tell the session never match another session's state.
    """
    return (agent_id, session_id or '')


def _busy_task_nolock(agent_id: str, session_id=None):
    """Task an agent (or one of its sessions) is committed to, or None.

    With ``session_id`` only that session is consulted; without it every session
    of the agent counts (the scanner's agent-wide "is this agent free" check).
    The caller must hold ``_state_lock``.
    """
    for mapping in (_pending_tasks, _active_tasks, _paused_tasks):
        if session_id is not None:
            task = mapping.get(_k(agent_id, session_id))
            if task:
                return task
            continue
        for key, task in mapping.items():
            if key[0] == agent_id and task:
                return task
    return None


def _clear_task_state(agent_id: str, task_id, drop_approval: bool = True) -> None:
    """Drop pending/active entries of *agent_id* that point at *task_id*, in every session.

    The caller must hold ``_state_lock``.
    """
    for key in [k for k, v in _pending_tasks.items()
                if k[0] == agent_id and str(v) == str(task_id)]:
        _pending_tasks.pop(key, None)
        if drop_approval:
            _approval_granted.pop(key, None)
            _awaiting_approval.discard(key)
    for key in [k for k, v in _active_tasks.items()
                if k[0] == agent_id and str(v) == str(task_id)]:
        _active_tasks.pop(key, None)


def _release_pending(resolved: dict, task_id) -> None:
    """Undo the pending entry a notification registered when its delivery failed."""
    key = resolved.get('key')
    if not key:
        return
    with _state_lock:
        if _pending_tasks.get(key) == str(task_id):
            _pending_tasks.pop(key, None)
            _task_state_since.pop(key, None)


def _durable_task_for_session(agent_id: str, session_id) -> Optional[str]:
    """Kanban task a session works on according to its *persisted* state, or None.

    After a restart the in-memory maps are empty while the session still holds
    its kanban state slot. Reading that slot keeps session-scoped guards closed
    mid-task without consulting the agent-wide board row, which cannot say which
    session owns the task and would leak the task into every other session.
    """
    if not session_id:
        return None
    try:
        from models.db import db
        raw = db.get_session_state(session_id, agent_id=agent_id)
        data = _json.loads(raw) if raw else {}
        slot = ((data or {}).get('states') or {}).get('kanban') or {}
        if slot.get('state') not in ('active', 'pending'):
            return None
        task_id = (slot.get('data') or {}).get('task_id')
        if not task_id:
            return None
        from plugins.kanban.db import kanban_db
        task = kanban_db.get(str(task_id))
        if task and task.get('status') != 'done':
            return str(task_id)
    except Exception:
        pass
    return None


def _is_notifier_paused() -> bool:
    """Return whether all automatic Kanban delivery is suspended."""
    with _state_lock:
        return _notifier_paused


def _set_notifier_paused(paused: bool) -> bool:
    """Atomically set the scanner pause state and return the effective value."""
    global _notifier_paused
    with _state_lock:
        _notifier_paused = bool(paused)
        effective_state = _notifier_paused
    _log(f'Notifier {"paused" if effective_state else "resumed"} via UI toggle')
    return effective_state


def _skip_if_notifier_paused(scan_name: str, sdk=None) -> bool:
    """Prevent paused scanners from reading or delivering any work."""
    if not _is_notifier_paused():
        return False
    _log(f'Notifier is paused — skipping {scan_name}', 'info', sdk)
    return True

# ── Allowed tools while a task is pending (before activate) ──────────────────
KANBAN_ALLOWED_TOOLS = {
    'use_skill', 'unload_skill',
    'kanban_search_tasks', 'kanban_update_status', 'kanban_update_task',
    'kanban_add_comment',
    'kanban_get_task', 'kanban_get_comments',
    'set_mode', 'save_plan',
    'state',
}
KANBAN_ALLOWED_TOOLS_LIST = sorted(KANBAN_ALLOWED_TOOLS)

# Tools allowed while waiting for user approval (autopilot=OFF, pending state).
# Excludes kanban_update_status / kanban_update_task so the LLM cannot
# self-start work before the user has confirmed.
KANBAN_APPROVAL_PENDING_TOOLS = sorted(
    KANBAN_ALLOWED_TOOLS - {'kanban_update_status', 'kanban_update_task'}
)

# ── Message interceptor patterns ─────────────────────────────────────────────
RE_START = re.compile(
    r'(saya mulai|mari kita mulai|let\'?s (start|begin)|mulai mengerjakan|'
    r'saya akan (mulai|mengerjakan|memulai)|baik[,.]?\s*saya\s*(akan|mulai)|'
    r'oke[,.]?\s*saya\s*(akan|mulai)|i\'?ll (start|begin)|'
    r'starting now|let me (start|begin|work on)|i will (start|begin))',
    re.IGNORECASE,
)

RE_PROGRESS = re.compile(
    r'(sedang (mengerjakan|memproses|mencari|membuat|menyelesaikan)|'
    r'working on|in progress|step \d|langkah \d|checkpoint|'
    r'sudah (selesai\s+)?(sebagian|beberapa)|partially (done|complete)|'
    r'halfway|progress update|berhasil (menemukan|mengambil|membuat|menyelesaikan)|'
    r'telah (berhasil|selesai|mengambil|membuat)|i (have|\'ve) (completed|finished|done|found|created|retrieved))',
    re.IGNORECASE,
)

# ── DONE detection ───────────────────────────────────────────────────────────
# A bare completion keyword is not proof that the work finished: agents also
# write "menunggu build selesai", "saya akan lanjut begitu selesai" and
# "task belum selesai". Matching those told the agent to close a task it was
# still waiting on and produced a 68-injection polling loop (task #1010).
# Only a plain statement of fact matches now; is_done_statement() rejects
# waits, future plans, negations and "mark task done" instructions.

# Completion keywords, Indonesian + English. "complete" only counts as an
# adjective on task/work ("task is complete"), never as a bare verb, so plans
# like "next step is to complete the migration" stay silent.
RE_DONE = re.compile(
    r'(?<!\w)(?:selesai|beres|done|completed|finished)(?!\w)'
    r'|\b(?:task|work|pekerjaan)\s+(?:is\s+|has\s+been\s+|sudah\s+)?complete\b',
    re.IGNORECASE,
)

# Wait / future / conditional context. When one of these words appears in the
# same clause *before* the keyword, the sentence is still waiting for a result.
RE_DONE_WAIT_CONTEXT = re.compile(
    r'\b(?:menunggu|tunggu|begitu|setelah|sambil|sampai|hingga|sebelum|belum|masih|'
    r'akan|nanti|kalau|jika|waiting\s+for|until|once|after|will|not\s+yet)\b',
    re.IGNORECASE,
)

# The text names an action that still has to be taken ("tandai selesai",
# "mark task done", "update status ke done"), not a result that exists.
RE_DONE_ACTION_PENDING = re.compile(
    r'\b(?:tandai|menandai|mark|marking|update|ubah|mengubah)\b'
    r'[^.!?;\n]{0,30}?\b(?:done|selesai|complete|completed)\b'
    r'|\bset\b[^.!?;\n]{0,20}?\b(?:status|task)\b'
    r'[^.!?;\n]{0,20}?\b(?:done|selesai|complete|completed)\b',
    re.IGNORECASE,
)

# Explicit negation: "task belum selesai", "not done", "gate belum hijau".
RE_DONE_NEGATION = re.compile(
    r'\b(?:belum|tidak|bukan|not|never|isn\'t|aren\'t|wasn\'t)\b'
    r'[^.!?;\n]{0,30}?\b(?:selesai|beres|done|complete|completed|finished|hijau|green)\b',
    re.IGNORECASE,
)

_DONE_CLAUSE_BOUNDARY = re.compile(r'[.!?;\n]')
_DONE_CONTEXT_WINDOW = 80   # chars of preceding text inspected per keyword


def is_done_statement(text: str) -> bool:
    """True only when *text* plainly states that the work is finished.

    Guards (see the patterns above):
      * explicit negation ("task belum selesai", "not done");
      * descriptions of an action still to take ("mark task done");
      * wait/future/conditional context in the same clause before the keyword
        ("menunggu ... selesai", "akan ... selesai", "once ... done").

    A keyword that fails its clause guard does not veto the whole text: a later
    clause may still state completion plainly. This is deliberately
    conservative — a missed reminder only costs one extra turn, while a false
    reminder makes the agent argue with the plugin in a loop.
    """
    if not text:
        return False
    try:
        text = str(text)
    except Exception:
        return False
    if RE_DONE_NEGATION.search(text) or RE_DONE_ACTION_PENDING.search(text):
        return False
    for match in RE_DONE.finditer(text):
        prefix = text[max(0, match.start() - _DONE_CONTEXT_WINDOW):match.start()]
        clause_start = 0
        for boundary in _DONE_CLAUSE_BOUNDARY.finditer(prefix):
            clause_start = boundary.end()
        if RE_DONE_WAIT_CONTEXT.search(prefix[clause_start:]):
            continue
        return True
    return False


# Patterns that indicate the agent is generating a plan or requesting approval
RE_PLAN = re.compile(
    r'(rencana|plan|rencanakan|save_plan|set_mode|'
    r'Boleh saya mulai|present.*plan|approval|'
    r'switch(ing)? to execute|mode.*plan|'
    r'wait(ing)? for (user )?approval|'
    r'I\'ll (create|make|write|draft) a plan|'
    r'saya akan (buat|rencanakan|susun)|'
    r'step-by-step plan|let me outline|'
    r'before I (start|begin)'
    r')',
    re.IGNORECASE,
)


# ─── Approval classifier ─────────────────────────────────────────────────────

def _classify_approval(agent_message: str, user_message: str) -> bool:
    """Use LLM as a yes/no classifier: did the user approve the agent's request?

    Makes a minimal call (max_tokens=20, temperature=0, no thinking) so latency
    is low.  Returns False on any error so the gate stays closed.
    """
    print(f'[kanban/classifier] ENTER user={user_message!r:.60}')
    try:
        from backend.llm_client import llm_client
        # Feed agent+user exchange as a conversation pair and ask the model to classify
        messages = [
            {"role": "assistant", "content": agent_message[:500]},
            {"role": "user",      "content": user_message[:200]},
            {"role": "user",      "content": "Did I just approve the agent to start working on the task? Reply with only 'yes' or 'no'."},
        ]
        print(f'[kanban/classifier] calling LLM...')
        result = llm_client.chat_completion(
            messages=messages,
            temperature=0,
            max_tokens=2048,
            enable_thinking=False,
        )
        print(f'[kanban/classifier] LLM result success={result.get("success")} keys={list(result.keys())}')
        text = ''
        choices = (result.get('response') or {}).get('choices') or []
        print(f'[kanban/classifier] choices count={len(choices)}')
        if choices:
            msg = choices[0].get('message') or {}
            text = msg.get('content', '') or ''
            reasoning = (msg.get('reasoning_content') or msg.get('reasoning') or '').strip()
            print(f'[kanban/classifier] raw content={text!r:.80} reasoning_tail={repr(reasoning[-60:]) if reasoning else ""}')
            from backend.llm_client import strip_thinking_tags
            text, _ = strip_thinking_tags(text)
            if not text.strip() and reasoning:
                last_line = reasoning.rsplit('\n', 1)[-1].lower().strip()
                if last_line.startswith('yes'):
                    text = 'yes'
                elif last_line.startswith('no'):
                    text = 'no'
        approved = text.strip().lower().startswith('yes')
        print(f'[kanban/classifier] final text={text!r} approved={approved}')
        return approved
    except Exception as e:
        import traceback
        print(f'[kanban/classifier] EXCEPTION: {e}\n{traceback.format_exc()}')
        return False


def _classify_followup(comment_content: str, prior_comment: str = None) -> Optional[bool]:
    """Use LLM as a yes/no classifier: does this comment require the agent to do follow-up work?

    Args:
        comment_content: The new comment(s) to classify. If multiple new comments
            were posted, they should be merged into one string before calling this.
        prior_comment: Optional — the last comment that existed before the new ones,
            included as context so the LLM can interpret replies/references correctly.

    Returns True if the comment asks the agent to fix, revise, correct, or do
    additional work on the task.  Returns False on any error (safe default — no
    false re-opens).  Returns None when the classifier itself could not run
    (LLM failure or an empty reply), which tells the caller to retry the
    comment on the next scan instead of treating it as a "no".
    """
    print(f'[kanban/followup-classifier] ENTER comment={comment_content!r:.80}')
    try:
        from backend.llm_client import llm_client
        context_block = ''
        if prior_comment:
            context_block = (
                f'For context, the last comment before these new ones was:\n'
                f'"{prior_comment[:1000]}"\n\n'
            )
        messages = [
            {
                "role": "user",
                "content": (
                    "A task has been marked as done. The following new comment(s) were left on it:\n\n"
                    f'"{comment_content[:2500]}"\n\n'
                    f'{context_block}'
                    "Does this comment request the agent to fix, revise, correct, or do additional "
                    "work on the task? Reply with only 'yes' or 'no'."
                ),
            },
        ]
        result = llm_client.chat_completion(
            messages=messages,
            temperature=0,
            max_tokens=4096,
            enable_thinking=False,
        )
        if not result.get('success'):
            print(
                '[kanban/followup-classifier] LLM call failed '
                f"({result.get('error_type')}), deferring classification"
            )
            return None
        text = ''
        choices = (result.get('response') or {}).get('choices') or []
        if choices:
            msg = choices[0].get('message') or {}
            text = msg.get('content', '') or ''
            reasoning = (msg.get('reasoning_content') or msg.get('reasoning') or '').strip()
            from backend.llm_client import strip_thinking_tags
            text, _ = strip_thinking_tags(text)
            if not text.strip() and reasoning:
                last_line = reasoning.rsplit('\n', 1)[-1].lower().strip()
                if last_line.startswith('yes'):
                    text = 'yes'
                elif last_line.startswith('no'):
                    text = 'no'
        if not text.strip():
            print(
                '[kanban/followup-classifier] empty LLM reply, '
                'deferring classification'
            )
            return None
        needs_followup = text.strip().lower().startswith('yes')
        print(f'[kanban/followup-classifier] result={text!r} needs_followup={needs_followup}')
        return needs_followup
    except Exception as e:
        import traceback
        print(f'[kanban/followup-classifier] EXCEPTION: {e}\n{traceback.format_exc()}')
        return None


# ━━━ Dashboard card handler ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def dashboard_todo_tasks_card(sdk):
    """Return todo tasks for the dashboard card."""
    try:
        from plugins.kanban.db import kanban_db
        all_tasks = [t for t in kanban_db.get_all() if not t.get('archived_at')]
        todo_tasks = [
            {
                'id': t.get('id'),
                'title': t.get('title', ''),
                'description': t.get('description', ''),
                'created_at': t.get('created_at', ''),
            }
            for t in all_tasks
            if t.get('status') == 'todo'
        ]
        in_progress = sum(1 for t in all_tasks if t.get('status') == 'in-progress')
        todo = sum(1 for t in all_tasks if t.get('status') == 'todo')
        done = sum(1 for t in all_tasks if t.get('status') == 'done')
        return {
            'id': 'kanban_todo_tasks',
            'title': 'Todo Tasks',
            'link': '/board/kanban',
            'items': todo_tasks[:10],
            'count': len(todo_tasks),
            'feature_card': {
                'count': len(all_tasks),
                'detail': f'{in_progress} active · {todo} todo · {done} done',
                'border_color': 'rose',
                'bg_color': 'rose',
                'icon_color': 'rose',
            },
        }
    except Exception:
        return None



# ─── Scanner state ────────────────────────────────────────────────────────────

_scanner_schedule_id: str | None = None
_stale_scanner_schedule_id: str | None = None
_state_lock = threading.RLock()
_pending_scan_timer: threading.Timer | None = None
_classified_comments: set = set()  # comment IDs already classified (avoids re-LLM per scan)


# ─── Logging ──────────────────────────────────────────────────────────────────

def _log(message: str, level: str = 'info', sdk=None):
    if sdk is not None:
        sdk.log(message, level)
    else:
        try:
            from backend.plugin_manager import plugin_manager
            plugin_manager.add_log(PLUGIN_ID, level, message)
        except Exception:
            pass


# ─── Config ───────────────────────────────────────────────────────────────────

def _load_config() -> dict:
    from backend.plugin_manager import plugin_manager
    return plugin_manager.get_plugin_config(PLUGIN_ID)


def _get_kanban_skill_agents() -> list:
    """Return agent IDs that have the kanban skill (or are super agent).

    Replaces the old ELIGIBLE_AGENTS config-driven filter.  Agents are
    eligible to receive kanban notifications if and only if they have
    the kanban skill assigned (or are the super agent).
    """
    try:
        from models.db import db
        from backend.skills_manager import skills_manager

        if not skills_manager.is_skill_enabled('kanban'):
            return []

        agents = db.get_agents()
        result = []
        for agent in agents:
            agent_id = agent['id']
            if agent.get('is_super'):
                result.append(agent_id)
                continue
            try:
                if 'kanban' in db.get_agent_skills(agent_id):
                    result.append(agent_id)
            except Exception:
                # Per-agent skill lookup failed — don't crash the whole list
                import traceback
                traceback.print_exc()
        return result
    except Exception:
        import traceback
        traceback.print_exc()
        return []


# ─── Task helpers ─────────────────────────────────────────────────────────────

def _load_tasks():
    try:
        from plugins.kanban.db import kanban_db
        return kanban_db.get_all()
    except Exception:
        return []


def _assign_task(task_id: str, agent_id: str) -> bool:
    try:
        from plugins.kanban.db import kanban_db
        task = kanban_db.assign(task_id, agent_id)
        if task:
            try:
                from backend.event_stream import event_stream
                event_stream.emit('kanban_task_updated', {'task': task})
            except Exception:
                pass
            return True
        return False
    except Exception:
        return False


# ─── Agent helpers ────────────────────────────────────────────────────────────

def _agent_has_kanban_skill(agent_id: str) -> bool:
    try:
        from backend.skills_manager import skills_manager
        if not skills_manager.is_skill_enabled('kanban'):
            return False
        from models.db import db
        agent = db.get_agent(agent_id)
        if agent and agent.get('is_super'):
            return True
        return 'kanban' in db.get_agent_skills(agent_id)
    except Exception:
        import traceback
        traceback.print_exc()
        return False



def _notify_agent(agent_id: str, task: dict, channel_type: str, sdk=None, force: bool = False, force_delay: bool = False) -> dict:
    """Send a trigger message to the agent about a kanban task.

    Returns:
        {'success': True} on success, or {'success': False, 'reason': <str>} on failure.
        Reasons: 'busy' (agent working on another task), 'no_skill' (missing kanban skill),
                 'no_session' (no active channel session), 'deduplicated' (duplicate notification),
                  'delayed' (task created within delay window), 'paused' (board-wide pause),
                  or the notifier's own reason ('no_route', 'error', ...) when delivery fails.

    Args:
        force: If True, bypass the busy guard and override any pending task state.
               Use for manual user-triggered notifications so the agent always
               receives the full [System/Task] message instead of only the
               [SYSTEM REMINDER] injected by the message interceptor.
        force_delay: If True, bypass the TASK_DELAY_SECONDS setting and notify
                     the agent immediately regardless of how recently the task
                     was created. This is used when the user clicks the
                     "Trigger Agents" button to force immediate delivery.
    """

    # A board-wide pause stops every agent trigger, including manual routes that
    # otherwise use force/force_delay to bypass scheduling safeguards.
    if _skip_if_notifier_paused('agent notification', sdk):
        return {'success': False, 'reason': 'paused'}

    # Task delay check — bypassed when force_delay=True (e.g. user clicked Trigger Agents)
    if not force_delay:
        if _is_task_delayed(task, _load_config()):
            _log(
                f'Task {task["id"]} created within delay window, skipping for agent {agent_id}',
                'info', sdk,
            )
            return {'success': False, 'reason': 'delayed'}

    with _state_lock:
        # Agent-wide on purpose: the scanner hands out one task at a time per agent.
        busy_task_id = _busy_task_nolock(agent_id)
        if not force and busy_task_id:
            _log(
                f'Agent {agent_id} is busy with task {busy_task_id}, '
                f'deferring task "{task["title"]}" until current task is done',
                'info', sdk,
            )
            return {'success': False, 'reason': 'busy'}

    # DB-level guard: block if the agent has any in-progress task in the database.
    # Catches cases where _active_tasks is stale (e.g. after a process restart or
    # when the agent was interrupted before clearing in-memory state).
    if not force:
        try:
            from plugins.kanban.db import kanban_db
            active = kanban_db.get_active_task_for_agent(agent_id)
            if active:
                # The durable row cannot say which session owns the task, so no
                # in-memory state is restored here; this DB check alone keeps
                # the agent busy.
                _log(
                    f'Agent {agent_id} has in-progress task {active["id"]} in DB, '
                    f'deferring task "{task["title"]}"',
                    'info', sdk,
                )
                return {'success': False, 'reason': 'busy'}
        except Exception:
            pass

    if force:
        with _state_lock:
            for _key in [k for k in _pending_tasks if k[0] == agent_id]:
                _pending_tasks.pop(_key, None)

    if not _agent_has_kanban_skill(agent_id):
        _log(f'Agent {agent_id} does not have kanban skill assigned, skipping', 'warn', sdk)
        return {'success': False, 'reason': 'no_skill'}

    task_id = task['id']
    task_ref = f'#{task_id}'
    title = task['title']
    priority = task.get('priority', 'low')
    description = task.get('description', '')

    body = (
        f'A task has been assigned to you.\n\n'
        f"<task>\n"
        f'**Task:** {task_ref} — {title}\n'
        f'**Priority:** {priority}\n'
    )
    if description:
        body += f'**Description:** {description}\n'

    try:
        from plugins.kanban.db import kanban_db
        attachment_references = _format_attachment_references(task_id, kanban_db.get_attachments(task_id))
        if attachment_references:
            body += f'{attachment_references}\n'
    except Exception as exc:
        _log(f'Failed to load attachments for task {task_id}: {exc}', 'warn', sdk)

    body += f"</task>\n"

    # State the autopilot policy here so the agent never has to infer it from the
    # result of state(): an erroring state() call says nothing about the policy.
    if _is_autopilot(agent_id):
        body += (
            '\n**Autopilot: ON** — no human approval is needed and nobody is watching '
            'the chat. Do not ask the user questions; decide with your best judgement. '
            'If state() returns an error, this value still holds: continue with the steps.\n'
        )
    else:
        body += (
            '\n**Autopilot: OFF** — present the task to the user and wait for approval '
            'before starting. If state() returns an error, this value still holds.\n'
        )

    body += (
        f'\nPlease follow these steps:\n'
        f'1. Call `state("kanban:pick", {{"task_id": "{task_id}"}})` to acknowledge this task — '
        f'the result will tell you whether autopilot is ON or OFF\n'
        f'2. Call `use_skill("kanban")` to load your kanban tools\n'
        f'3. If autopilot is ON: briefly inform the user you were assigned task {task_ref} and will start immediately, '
        f'then call `kanban_update_status(task_id="{task_id}", status="in-progress")`, '
        f'then call `state("kanban:activate", {{"task_id": "{task_id}"}})`\n'
        f'4. If autopilot is OFF: present the task to the user and ask for confirmation before starting — '
        f'status-changing tools are blocked until the user approves\n'
        f'5. Once the user approves (autopilot=OFF): call `state("kanban:activate", {{"task_id": "{task_id}"}})` — '
        f'this automatically sets status to in-progress and unlocks all tools. '
        f'Do NOT call kanban_update_status manually in this case.\n'
        f'6. Complete the task using your tools\n'
        f'7. When done, call `kanban_update_status(task_id="{task_id}", status="done")`\n'
        f'8. Call `state("kanban:finish", {{"task_id": "{task_id}"}})` to close the task\n'
        f'9. Send a completion report starting with "{task_ref} selesai:" followed by a brief summary\n'
        "\nStart by calling state(\"kanban:pick\", ...) now."
    )

    # Clear session context before sending the notification so the task message
    # arrives as the first (and only) message in a clean session, rather than
    # being deleted later when the agent calls state('kanban:activate').
    _clear_cfg = _load_config().get('CLEAR_CONTEXT_ON_NEW_TASK', True)
    if _clear_cfg:
        try:
            from backend.agent_runtime.notifier import _resolve_agent_target
            from models.db import db as _db_clr
            _ext_uid, _ch_id = _resolve_agent_target(agent_id, channel_type)
            if not _ext_uid:
                _ext_uid = f'__system__{agent_id}'
                _ch_id = None
            _clr_session_id = _db_clr.get_or_create_session(agent_id, _ext_uid, _ch_id)
            _db_clr.clear_session(_clr_session_id, agent_id=agent_id)
            try:
                from backend.agent_runtime import agent_runtime
                # Reset the runtime's live context too: invalidate the turn
                # prefetcher, drop cached session skills, and bump the context
                # epoch so a still-running LLM loop discards its pre-clear
                # in-memory message history instead of continuing with it.
                agent_runtime.reset_session_context(_clr_session_id)
            except Exception:
                pass
            _log(f'Cleared session context for agent {agent_id} before task notification', 'info', sdk)
        except Exception as _clr_exc:
            _log(f'Failed to pre-clear session for agent {agent_id}: {_clr_exc}', 'warn', sdk)

    # Autopilot ON pre-sets execute mode, but only on the session that will really
    # receive the notification, so other sessions of this agent keep their own mode.
    resolved: dict = {}

    def _on_session_resolved(sid):
        key = _k(agent_id, sid)
        resolved['key'] = key
        _pre_set_execute_mode(agent_id, task, sdk, session_id=sid)
        with _state_lock:
            _pending_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()

    from backend.agent_runtime.notifier import notify_agent
    result = notify_agent(
        agent_id=agent_id,
        tag='System/Task',
        message=body,
        channel_type=channel_type,
        dedup=True,
        on_session_resolved=_on_session_resolved,
    )
    if result['success']:
        _log(f'Notified agent {agent_id} about task "{task["title"]}"', 'info', sdk)
        return {'success': True}
    elif result.get('reason') == 'deduplicated':
        _log(f'Skipped duplicate notification for agent {agent_id} task "{task["title"]}"', 'info', sdk)
        return {'success': False, 'reason': 'deduplicated'}
    else:
        _release_pending(resolved, task_id)
        # Report the reason the notifier gave (e.g. 'no_route' while shutting down)
        # instead of flattening every failure to 'no_session': callers such as the
        # batch-assign route need to tell a deferred delivery from a dead one.
        failure_reason = result.get('reason') or 'no_session'
        _log(f'Failed to notify agent {agent_id}: {failure_reason}', 'error', sdk)
        return {'success': False, 'reason': failure_reason}

def _pre_set_execute_mode(agent_id: str, task: dict, sdk=None,
                          session_id: Optional[str] = None) -> bool:
    """When autopilot is ON, pre-set the session to execute mode with a task plan file.

    The mode is written to the *session* state of ``session_id`` only. The
    agent-wide state is merged into every session of the agent on restore, so
    writing there would make unrelated sessions inherit execute mode.

    Prevents the runtime from resetting to plan mode when it sees a [System/Task]
    notification. Returns True if state was set, False if autopilot is OFF or error.
    """
    autopilot = _is_autopilot(agent_id)
    if not autopilot:
        return False
    if not session_id:
        return False  # no target session: never fall back to agent-wide state

    task_id = task['id']
    title = task['title']
    description = task.get('description', '')

    # @FIXME(maintainer): we need to make the agent state in execution mode directly without this workaround.
    # Create a plan file for the task so set_mode('execute') won't reject
    plan_dir = os.path.join(PLUGIN_DIR, '..', '..', 'plan')
    os.makedirs(plan_dir, exist_ok=True)
    plan_path = os.path.join(plan_dir, f'kanban-task-{task_id}.md')
    try:
        with open(plan_path, 'w', encoding='utf-8') as f:
            f.write(f'# Task #{task_id}: {title}\n\n{description}\n')
    except Exception:
        pass  # Plan file is optional; state can still work without it

    # Persist execute mode + plan file in this session's state, keeping its other keys
    try:
        from models.db import db as _db2
        raw = _db2.get_session_state(session_id, agent_id=agent_id)
        try:
            data = _json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data['mode'] = 'execute'
        data['plan_file'] = f'plan/kanban-task-{task_id}.md'
        _db2.upsert_session_state(session_id, _json.dumps(data), agent_id=agent_id)
        _log(
            f'Pre-set agent {agent_id} session {session_id} to execute mode '
            f'for task #{task_id} (autopilot ON)',
            'info', sdk,
        )
        return True
    except Exception as e:
        _log(f'Failed to pre-set execute mode for agent {agent_id}: {e}', 'warn', sdk)
        return False



def _format_attachment_references(task_id: str | int, attachments: list) -> str:
    """Render actionable attachment metadata shared by all task notifications."""
    if not attachments:
        return ''

    from plugins.kanban.db import ATTACHMENTS_DIR

    lines = ['Attachments:']
    for attachment in attachments:
        attachment_id = attachment.get('id')
        filename = attachment.get('filename') or 'unnamed attachment'
        mime_type = attachment.get('mime_type') or 'application/octet-stream'
        stored_name = attachment.get('stored_name')
        attachment_task_id = attachment.get('task_id') or task_id
        path = (
            os.path.join(ATTACHMENTS_DIR, f'task_{attachment_task_id}', stored_name)
            if attachment_task_id and stored_name else None
        )
        url = f'/api/kanban/attachments/{attachment_id}/file' if attachment_id else None
        reference = ', '.join(part for part in (
            f'name={filename}', f'mime_type={mime_type}',
            f'path={path}' if path else None,
            f'url={url}' if url else None,
        ) if part)
        lines.append(f'- [{reference}]')
        if mime_type.lower().startswith('image/') and path:
            lines.append(
                f'  Analyze this image with `describe_image` using path `{path}` '
                'before acting on visual annotations or feedback.'
            )
    return '\n'.join(lines)


def _format_followup_comment(comment: dict, attachments: list) -> str:
    """Render a follow-up comment with actionable references to its attachments."""
    content = (comment.get('content') or '').strip()
    attachment_references = _format_attachment_references(comment.get('task_id'), attachments)
    if not attachment_references:
        return content
    return '\n'.join(part for part in (content, attachment_references) if part)


def _busy_task_for(agent_id: str) -> str | None:
    """Task the agent is already committed to, or None if it can take work."""
    with _state_lock:
        return _busy_task_nolock(agent_id)


# ─── Task title flash (Kanban board realtime push) ───────────────────────────

_FLASH_CONFIG_TTL = 10.0
_flash_config_cache: dict = {'at': 0.0, 'enabled': True, 'decay': 1}
_flash_last_emit: dict = {}        # task_id -> time.time() of last activity emit
_flash_agent_tasks: dict = {}      # (agent_id, session_id) -> task_id last flashed
_FLASH_MIN_EMIT_INTERVAL = 0.25


def _as_bool(value) -> bool:
    """Coerce a plugin config value (bool/str/number) to a boolean."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _flash_settings() -> tuple:
    """Return (enabled, decay_seconds) for the task flash, cached briefly."""
    now = time.time()
    if now - _flash_config_cache['at'] < _FLASH_CONFIG_TTL:
        return _flash_config_cache['enabled'], _flash_config_cache['decay']
    enabled, decay = True, 1
    try:
        cfg = _load_config()
        enabled = _as_bool(cfg.get('TASK_FLASH_ENABLED', True))
        decay = int(float(cfg.get('TASK_FLASH_DECAY_SECONDS', 1) or 1))
    except Exception:
        pass
    decay = max(1, min(decay, 3600))
    _flash_config_cache.update({'at': now, 'enabled': enabled, 'decay': decay})
    return enabled, decay


def _publish_task_flash(task_id, agent_id: str, event_name: str, extra: dict) -> None:
    """Publish a kanban task-activity event to the realtime journal."""
    from backend.realtime_store import realtime_store
    payload = {
        'task_id': str(task_id),
        'agent_id': agent_id or '',
        'timestamp': int(time.time() * 1000),
    }
    payload.update(extra or {})
    realtime_store.publish('kanban', event_name, payload)


def _emit_task_activity(agent_id: str, tool_name: str = '', task_id=None,
                        session_id=None) -> None:
    """Flash the active task title on the board; throttled to 4 events/second."""
    if not agent_id:
        return
    if task_id is None:
        with _state_lock:
            task_id = _active_tasks.get(_k(agent_id, session_id))
    if not task_id:
        return
    enabled, decay = _flash_settings()
    if not enabled:
        return
    key = str(task_id)
    now = time.time()
    if now - _flash_last_emit.get(key, 0.0) < _FLASH_MIN_EMIT_INTERVAL:
        return
    _flash_last_emit[key] = now
    _flash_agent_tasks[_k(agent_id, session_id)] = key
    try:
        _publish_task_flash(key, agent_id, 'kanban_task_activity', {
            'tool_name': tool_name or '',
            'decay_seconds': decay,
        })
    except Exception as exc:
        _log(f'Failed to publish kanban task activity for #{key}: {exc}', 'error')


def _emit_task_idle(agent_id: str, grace_seconds: int = 3, session_id=None) -> None:
    """Tell the board to end the flash shortly after the agent stops working."""
    if not agent_id:
        return
    task_id = _flash_agent_tasks.pop(_k(agent_id, session_id), None)
    if not task_id:
        return
    _flash_last_emit.pop(str(task_id), None)
    enabled, _decay = _flash_settings()
    if not enabled:
        return
    try:
        _publish_task_flash(str(task_id), agent_id, 'kanban_task_idle', {
            'grace_seconds': int(grace_seconds),
        })
    except Exception as exc:
        _log(f'Failed to publish kanban task idle for #{task_id}: {exc}', 'error')


def _notify_agent_followup(agent_id: str, task: dict, merged_content: str,
                           channel_type: str, sdk=None,
                           prior_content: str = None, comment_author: str = None) -> bool:
    if _skip_if_notifier_paused('comment follow-up notification', sdk):
        return False
    if comment_author is None:
        comment_author = _get_owner_name()
    """Notify an agent that a completed task needs follow-up based on user comment(s).

    Respects the busy guard — if the agent is already working on another task,
    the notification is skipped and the follow-up will be picked up next scan.
    """
    busy_task_id = _busy_task_for(agent_id)
    if busy_task_id:
        _log(
            f'Agent {agent_id} is busy with task {busy_task_id}, '
            f'deferring follow-up for task "{task["title"]}" until current task is done',
            'info', sdk,
        )
        return False

    if not _agent_has_kanban_skill(agent_id):
        _log(f'Agent {agent_id} does not have kanban skill, skipping follow-up', 'warn', sdk)
        return False

    task_id = task['id']
    task_ref = f'#{task_id}'
    title = task['title']
    priority = task.get('priority', 'low')
    description = task.get('description', '')

    body = (
        f'A completed task has a new comment that requires your attention.\n\n'
        f'<task>\n'
        f'**Task:** {task_ref} — {title}\n'
        f'**Priority:** {priority}\n'
    )
    #if description:
    #    body += f'**Description:** {description}\n'
    body += f'</task>\n\n'
    if prior_content:
        body += f'**Previous comment (for context):**\n> {prior_content}\n\n'
    body += (
        f'**Comment from {comment_author}:**\n'
        f'> {merged_content}\n\n'
        f'The task has been moved back to in-progress. Please follow these steps:\n'
        f'1. Call `use_skill("kanban")` to load your kanban tools\n'
        f'2. Call `kanban_get_task({{"task_id":{"task_id"}}})` to get the task detail\n'
        f'3. Call `state("kanban:pick", {{"task_id": "{task_id}"}})` to acknowledge the task\n'
        f'4. Call `state("kanban:activate", {{"task_id": "{task_id}"}})` to begin work\n'
        f'5. Address the follow-up comment\n'
        f'6. When done, call `kanban_update_status(task_id="{task_id}", status="done")`\n'
        f'7. Call `state("kanban:finish", {{"task_id": "{task_id}"}})` to close the task\n'
        f'\nStart by calling state("kanban:pick", ...) now.'
    )

    # Autopilot ON pre-sets execute mode, but only on the session that will really
    # receive the notification, so other sessions of this agent keep their own mode.
    resolved: dict = {}

    def _on_session_resolved(sid):
        key = _k(agent_id, sid)
        resolved['key'] = key
        _pre_set_execute_mode(agent_id, task, sdk, session_id=sid)
        with _state_lock:
            _pending_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()

    from backend.agent_runtime.notifier import notify_agent
    result = notify_agent(
        agent_id=agent_id,
        tag='System/Task Follow-up',
        message=body,
        channel_type=channel_type,
        dedup=True,
        on_session_resolved=_on_session_resolved,
    )
    if result['success']:
        _log(f'Notified agent {agent_id} about follow-up on task "{task["title"]}"', 'info', sdk)
        return True
    elif result.get('reason') == 'deduplicated':
        _log(f'Skipped duplicate follow-up notification for agent {agent_id} task "{task["title"]}"', 'info', sdk)
        return False
    else:
        _release_pending(resolved, task_id)
        _log(f'Failed to notify agent {agent_id} about follow-up: {result.get("reason")}', 'error', sdk)
        return False



# ─────────────────────────────────────────────────────────────────────────────
# Task delay filter
# ─────────────────────────────────────────────────────────────────────────────

def _is_task_delayed(task: dict, config: dict) -> bool:
    """Return True if the task was created within the delay window.

    The task must exist for TASK_DELAY_SECONDS before it is eligible for
    notification.  This gives the task creator time to correct or modify
    the task after creation.
    """
    created_at = task.get('created_at')
    if not created_at:
        return False  # no timestamp -> notify immediately
    try:
        from datetime import datetime, timezone, timedelta
        created = datetime.fromisoformat(created_at)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        delay = config.get('TASK_DELAY_SECONDS', 300)
        now = datetime.now(timezone.utc)
        return (now - created) < timedelta(seconds=delay)
    except Exception:
        return False  # parse error -> notify immediately


# ─── Scanner ──────────────────────────────────────────────────────────────────

def _notify_stale_task(agent_id: str, task: dict, channel_type: str, sdk=None):
    """Resume a stale in-progress task the agent lost track of.

    Bypasses pick/approve since the task is already in-progress in the DB.
    Sets _active_tasks directly so tool guards work correctly.
    """
    if _skip_if_notifier_paused('stale-task notification', sdk):
        return

    task_id = task['id']
    task_ref = f'#{task_id}'
    title = task['title']
    description = task.get('description', '')

    body = (
        f'You have a stale in-progress task that was not properly closed.\n\n'
        f'<task>\n'
        f'**Task:** {task_ref} — {title}\n'
        f'**Status:** in-progress (stale)\n'
    )
    if description:
        body += f'**Description:** {description}\n'

    try:
        from plugins.kanban.db import kanban_db
        attachment_references = _format_attachment_references(task_id, kanban_db.get_attachments(task_id))
        if attachment_references:
            body += f'{attachment_references}\n'
    except Exception as exc:
        _log(f'Failed to load attachments for stale task {task_id}: {exc}', 'warn', sdk)

    body += (
        f'</task>\n\n'
        f'Please resume or close this task:\n'
        f'1. Call `use_skill("kanban")` to load your kanban tools\n'
        f'2. Review the task and either continue working on it, or if it is already done:\n'
        f'   - Call `kanban_update_status(task_id="{task_id}", status="done")`\n'
        f'   - Call `state("kanban:finish", {{"task_id": "{task_id}"}})`\n'
        f'3. Send a completion report starting with "{task_ref} selesai:" followed by a brief summary\n'
    )

    # Guard: skip if agent is currently processing an LLM turn
    try:
        from backend.agent_runtime import agent_runtime as _ar
        if _ar.is_agent_busy(agent_id):
            #_log(f'Agent {agent_id} is busy (LLM turn), deferring stale task reminder for {task_id}', 'info', sdk)
            return
    except Exception:
        pass

    # The reminder lands in whichever session the notifier resolves, so the
    # reservation is made per session once that session is known (callback below).
    # Whatever it overwrites is snapshotted so a delivery that does not actually
    # resume the task can be rolled back cleanly. Without this a deduplicated or
    # merely-injected reminder would strand the session's active entry (blocking
    # every later stale scan) and clobber its persisted mode/plan.
    reserved: dict = {}

    def _reserve(sid):
        key = _k(agent_id, sid)
        prev_state_content = None
        try:
            from models.db import db as _mdb_state
            prev_state_content = _mdb_state.get_session_state(sid, agent_id=agent_id)
        except Exception:
            pass
        with _state_lock:
            reserved.update(
                sid=sid, key=key,
                prev_active=_active_tasks.get(key),
                prev_since=_task_state_since.get(key),
                prev_pending=_pending_tasks.get(key),
                prev_paused=_paused_tasks.get(key),
                prev_state_content=prev_state_content,
            )
            # Mark as active directly: task is already in-progress, skip pick/approve
            _active_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()
            _pending_tasks.pop(key, None)
            _paused_tasks.pop(key, None)
        # Pre-set the session to execute mode when autopilot is ON
        reserved['mode_preset'] = _pre_set_execute_mode(agent_id, task, sdk, session_id=sid)

    def _rollback_reservation():
        key = reserved.get('key')
        if key is None:
            return
        with _state_lock:
            if reserved['prev_active'] is None:
                _active_tasks.pop(key, None)
            else:
                _active_tasks[key] = reserved['prev_active']
            if reserved['prev_since'] is None:
                _task_state_since.pop(key, None)
            else:
                _task_state_since[key] = reserved['prev_since']
            if reserved['prev_pending'] is not None:
                _pending_tasks[key] = reserved['prev_pending']
            if reserved['prev_paused'] is not None:
                _paused_tasks[key] = reserved['prev_paused']
        if reserved.get('mode_preset'):
            try:
                from models.db import db as _mdb_state
                _mdb_state.upsert_session_state(
                    reserved['sid'], reserved['prev_state_content'] or '{}',
                    agent_id=agent_id)
            except Exception:
                pass

    try:
        dedup_max_age = int(_load_config().get(
            'STALE_REMINDER_DEDUP_MAX_AGE_SECONDS', 300))
    except Exception:
        dedup_max_age = 300

    from backend.agent_runtime.notifier import notify_agent
    result = notify_agent(
        agent_id=agent_id,
        tag='System/Task',
        message=body,
        channel_type=channel_type,
        dedup=True,
        dedup_max_age_seconds=dedup_max_age,
        on_session_resolved=_reserve,
    )
    # A reminder only counts as delivered when the runtime actually processed the
    # turn. A deduplicated send, a failure, or a bare hand-off to a live loop
    # (injected/buffered/async) leaves the task unresolved, so release the
    # reservation and let a later scan retry instead of pinning the agent active.
    if result.get('success') and result.get('delivery') == 'runtime':
        _log(f'Sent stale task reminder to agent {agent_id} for task {task_id}', 'info', sdk)
        return
    if result.get('success'):
        _log(
            f'Stale task reminder for agent {agent_id} task {task_id} was only '
            f'queued (delivery={result.get("delivery")!r}) without a confirmed '
            f'resume — releasing reservation to retry',
            'warn', sdk,
        )
    elif result.get('reason') == 'deduplicated':
        _log(f'Skipped duplicate stale reminder for agent {agent_id} task {task_id}', 'info', sdk)
    else:
        _log(f'Failed to send stale task reminder to agent {agent_id}: {result.get("reason")}', 'error', sdk)
    _rollback_reservation()


def _scan_stale_tasks(sdk=None):
    """Scan for in-progress tasks the agent is no longer tracking and re-notify."""
    if _skip_if_notifier_paused('stale-task scan', sdk):
        return

    config = _load_config()
    eligible = _get_kanban_skill_agents()
    if not eligible:
        return
    channel_type = config.get('CHANNEL_TYPE', 'telegram')
    stale_timeout = int(config.get('STALE_PENDING_TIMEOUT_SECONDS', 300))
    try:
        from plugins.kanban.db import kanban_db
        try:
            from backend.agent_runtime import agent_runtime as _ar
        except Exception:
            _ar = None

        # ── Check 1: agents NOT in any dict but with in-progress task in DB ─────
        for agent_id in eligible:
            with _state_lock:
                is_in_dict = _busy_task_nolock(agent_id) is not None
            if is_in_dict:
                continue
            if _ar is not None and _ar.is_agent_busy(agent_id):
                _log(f'Agent {agent_id} is busy (LLM turn in progress), skipping stale scan', 'info', sdk)
                continue
            stale = kanban_db.get_active_task_for_agent(agent_id)
            if stale:
                _log(f'Detected stale in-progress task {stale["id"]} for agent {agent_id}', 'warn', sdk)
                _notify_stale_task(agent_id, stale, channel_type, sdk)

        # ── Check 2: agents IN pending/active dict but NOT runtime-busy too long ─
        # This catches the case where the LLM turn ended (or never started due to
        # concurrency gate blocking) without completing the kanban workflow, leaving
        # stale entries in _pending_tasks / _active_tasks.
        now = time.time()
        for agent_id in list(eligible):
            with _state_lock:
                candidates = [
                    (k, _pending_tasks.get(k) or _active_tasks.get(k), _task_state_since.get(k))
                    for k in set(_pending_tasks) | set(_active_tasks)
                    if k[0] == agent_id
                ]
            candidates = [c for c in candidates if c[1]]  # paused is intentional, skip
            if not candidates:
                continue
            if _ar is not None and _ar.is_agent_busy(agent_id):
                continue  # actively running an LLM turn - not stuck
            for key, stuck_task_id, since in candidates:
                if since is None or (now - since) < stale_timeout:
                    continue  # within grace period
                _log(
                    f'Agent {agent_id} session {key[1] or "-"} stuck in kanban state for '
                    f'{int(now - since)}s with task {stuck_task_id} but no active LLM turn '
                    f'- clearing stale state',
                    'warn', sdk,
                )
                with _state_lock:
                    _pending_tasks.pop(key, None)
                    _active_tasks.pop(key, None)
                    _task_state_since.pop(key, None)
                    _progress_reminder_armed.pop(key, None)
                    _approval_granted.pop(key, None)
                    _awaiting_approval.discard(key)
    except Exception:
        pass


def _scan_and_notify(sdk=None) -> dict:
    """Scan todo tasks and notify their assigned eligible agents.

    Returns a dict with result details so callers (esp. the UI) can show
    which agents were notified and which were skipped and why.
    """
    results = {'notified': 0, 'failed': 0, 'details': []}
    if _skip_if_notifier_paused('new-task scan', sdk):
        results['paused'] = True
        return results

    config = _load_config()
    eligible = _get_kanban_skill_agents()
    if not eligible:
        return results

    channel_type = config.get('CHANNEL_TYPE', 'telegram')
    tasks = _load_tasks()

    # Sort tasks by priority: high > medium > low, then by id (smallest first) within same priority
    priority_order = {'high': 0, 'medium': 1, 'low': 2}
    tasks.sort(key=lambda t: (priority_order.get(t.get('priority', 'low'), 3), t.get('id', 0)))

    # One delivery attempt per agent per pass. A successful notification makes the
    # agent busy, but a *failed* one releases its pending state, so without this
    # set a single pass could push several [System/Task] messages at the same agent.
    attempted_agents: set = set()

    for task in tasks:
        if task.get('status') != 'todo':
            continue

        assignee = task.get('assignee')
        task_id = task['id']
        title = task['title']

        if not assignee:
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': None,
                'success': False,
                'reason': 'no_assignee',
            })
            continue

        if assignee not in eligible:
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': False,
                'reason': 'not_eligible',
            })
            continue

        if _is_task_delayed(task, config):
            _log(
                f'Skipping task {task_id} (created within delay window {config.get("TASK_DELAY_SECONDS", 300)}s)',
                'info', sdk,
            )
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': False,
                'reason': 'delayed',
            })
            continue

        try:
            from plugins.kanban.db import kanban_db as _kdb_dep
            if _kdb_dep.has_unmet_dependencies(task_id):
                _log(f'Skipping task {task_id} (has unmet dependencies)', 'info', sdk)
                results['details'].append({
                    'task_id': task_id,
                    'title': title,
                    'agent_id': assignee,
                    'success': False,
                    'reason': 'blocked_by_dependency',
                })
                continue
        except Exception as dep_exc:
            _log(f'Dependency check failed for task {task_id}: {dep_exc} — treating as blocked', 'error', sdk)
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': False,
                'reason': 'blocked_by_dependency',
            })
            continue

        if assignee in attempted_agents:
            # Already tried this agent in this pass; the next scan retries it.
            _log(
                f'Task {task_id}: agent {assignee} was already notified/attempted in '
                f'this scan, deferring until the next one',
                'info', sdk,
            )
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': False,
                'reason': 'agent_already_notified',
            })
            continue

        attempted_agents.add(assignee)
        notify_result = _notify_agent(assignee, task, channel_type, sdk)
        if notify_result.get('success'):
            results['notified'] += 1
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': True,
            })
        else:
            results['failed'] += 1
            results['details'].append({
                'task_id': task_id,
                'title': title,
                'agent_id': assignee,
                'success': False,
                'reason': notify_result.get('reason', 'unknown'),
            })

    return results


def _scan_comments_for_followup(sdk=None):
    """Check done tasks for new user comments that require follow-up work.

    For each done (non-archived) task assigned to an eligible agent, fetches
    comments posted after completion.  Runs each unclassified comment through an
    LLM classifier; if a comment requests corrections or additional work the task
    is reopened to in-progress and the agent is notified.
    """
    if _skip_if_notifier_paused('new-comment scan', sdk):
        return

    config = _load_config()
    eligible = _get_kanban_skill_agents()
    if not eligible:
        return

    channel_type = config.get('CHANNEL_TYPE', 'telegram')
    tasks = _load_tasks()

    try:
        from plugins.kanban.db import kanban_db
    except Exception:
        return

    # Agents whose follow-up delivery already failed in this pass; a later task of
    # the same agent would fail the same way, so leave it to the next scan.
    failed_agents: set = set()

    for task in tasks:
        if task.get('status') != 'done':
            continue
        if task.get('archived_at'):
            continue
        assignee = task.get('assignee')
        if not assignee or assignee not in eligible:
            continue
        completed_at = task.get('completed_at')
        if not completed_at:
            continue

        task_id = task['id']

        try:
            new_comments = kanban_db.get_comments_since(
                task_id, completed_at, exclude_authors=[assignee]
            )
        except Exception:
            continue

        # Filter out already-classified comments
        unclassified = [c for c in new_comments if c.get('id') not in _classified_comments]
        if not unclassified:
            continue

        # Nothing below here is retryable — classifying consumes the comment and
        # notifying reopens the task — so check the busy guard before consuming
        # anything.  A busy agent means "try again next scan", not "drop it".
        busy_task_id = _busy_task_for(assignee)
        if busy_task_id:
            _log(
                f'Agent {assignee} is busy with task {busy_task_id}, '
                f'deferring comment follow-up on task {task_id} until it is free',
                'info', sdk,
            )
            continue

        if assignee in failed_agents:
            _log(
                f'Agent {assignee} could not be notified earlier in this scan, '
                f'deferring comment follow-up on task {task_id} to the next one',
                'info', sdk,
            )
            continue

        # Mark all as classified upfront to avoid re-processing on next scan
        comment_ids = [c.get('id') for c in unclassified]
        for comment_id in comment_ids:
            _classified_comments.add(comment_id)

        # Merge multiple new comments into one string for a single LLM call
        parts = []
        for i, comment in enumerate(unclassified, 1):
            attachments = kanban_db.get_attachments_for_comment(comment['id'])
            body = _format_followup_comment(comment, attachments)
            if len(unclassified) > 1:
                author = comment.get('author') or 'unknown'
                body = f'[Comment {i} by {author}]: {body}'
            parts.append(body)
        merged_content = '\n\n'.join(part for part in parts if part)

        if not merged_content:
            continue

        # Fetch the last comment before completed_at as context for the LLM
        try:
            prior = kanban_db.get_last_comment_before(task_id, completed_at)
            prior_content = prior.get('content', '').strip() if prior else None
        except Exception:
            prior_content = None

        ids_preview = [str(c.get('id')) for c in unclassified]
        needs_followup = _classify_followup(merged_content, prior_comment=prior_content)
        _log(
            f'Task {task_id}: classified {len(unclassified)} comment(s) '
            f'(ids={ids_preview}) needs_followup={needs_followup} '
            f'preview={merged_content[:60]!r}',
            'info', sdk,
        )

        if needs_followup is None:
            # The classifier could not run (LLM failure or an empty reply).
            # That is not a "no": un-consume the comments so the next scan
            # retries them instead of dropping the follow-up silently.
            for comment_id in comment_ids:
                _classified_comments.discard(comment_id)
            _log(
                f'Task {task_id}: follow-up classification unavailable '
                f'({len(comment_ids)} comment(s)), will retry on the next scan',
                'warning', sdk,
            )
            continue

        if not needs_followup:
            continue

        # Reopen the task
        try:
            old_status = task.get('status', 'done')
            kanban_db.update(task_id, {'status': 'in-progress', 'completed_at': None})
            kanban_db.log_task_status_change(task_id, old_status, 'in-progress')
            try:
                from backend.event_stream import event_stream
                updated_task = kanban_db.get(task_id)
                event_stream.emit('kanban_task_updated', {'task': updated_task})
            except Exception:
                pass
            # Use updated task dict for notification
            task = kanban_db.get(task_id) or task
        except Exception as exc:
            _log(f'Failed to reopen task {task_id} for follow-up: {exc}', 'error', sdk)
            continue

        # Determine author label for the notification
        if len(unclassified) == 1:
            notify_author = unclassified[0].get('author') or _get_owner_name()
        else:
            authors = list(dict.fromkeys(
                c.get('author') for c in unclassified if c.get('author')
            ))
            notify_author = ', '.join(authors) if authors else _get_owner_name()

        notified = _notify_agent_followup(
            assignee, task, merged_content, channel_type, sdk,
            prior_content=prior_content, comment_author=notify_author,
        )
        if not notified:
            # Un-consume the comments so a later scan can retry.  The task stays
            # reopened on purpose: an in-progress task whose agent was never
            # notified is what the stale-task scan exists to pick up.
            failed_agents.add(assignee)
            for comment_id in comment_ids:
                _classified_comments.discard(comment_id)


_scheduler_setup_lock = threading.Lock()
_scheduler_setup_done = False


def _scheduler_is_running(scheduler) -> bool:
    """True only when the host APScheduler instance is actually running."""
    try:
        if not getattr(scheduler, '_started', False):
            return False
        from apscheduler.schedulers.base import STATE_RUNNING
        return getattr(scheduler._scheduler, 'state', None) == STATE_RUNNING
    except Exception:
        return False


def _interval_seconds(trigger_config) -> 'int | None':
    """Extract the interval in seconds from a persisted trigger config."""
    try:
        if isinstance(trigger_config, dict):
            return int(trigger_config.get('seconds'))
    except (TypeError, ValueError):
        pass
    return None


def _ensure_schedule(name: str, interval: int, event_name: str, sdk=None):
    """Register or refresh one plugin schedule without disturbing live jobs.

    Safety rules:

    * non-destructive -- an existing schedule row is never cancelled/deleted;
    * idempotent -- a row that already has the right interval is reused as-is,
      so its id, run_count and schedule_logs are preserved;
    * running-only -- rows are only mutated when the host scheduler is running,
      so a short-lived process cannot disarm the live server.

    Returns the schedule id, or None when nothing could be resolved.
    """
    try:
        from backend.scheduler import scheduler
    except Exception as exc:
        _log(f'Scheduler unavailable, skipping {name} setup: {exc}', 'warn', sdk)
        return None

    running = _scheduler_is_running(scheduler)

    existing = None
    try:
        for s in scheduler.list_schedules(owner_type='plugin', owner_id=PLUGIN_ID):
            if s.get('name') == name:
                existing = s
                break
    except Exception as exc:
        _log(f'Failed to list schedules for {name}: {exc}', 'error', sdk)
        return None

    if existing is not None:
        schedule_id = existing['id']
        current = _interval_seconds(existing.get('trigger_config'))
        if current != interval:
            if running:
                # In-place update: keeps the schedule id, run_count and logs.
                scheduler.update_schedule(schedule_id, trigger_config={'seconds': interval})
            else:
                # Not our scheduler to drive: persist the new interval only, so
                # the next start picks it up from the DB. Never touch live jobs.
                from models.db import db as _db
                _db.update_schedule(schedule_id, trigger_config={'seconds': interval})
            _log(
                f'Schedule {name} interval updated ({current}s -> {interval}s, id: {schedule_id})',
                'info', sdk,
            )
        elif not running:
            _log(
                f'Scheduler not running -- leaving schedule {name} ({schedule_id}) untouched',
                'info', sdk,
            )
        if running and not existing.get('enabled'):
            scheduler.toggle_schedule(schedule_id)
            _log(f'Schedule {name} re-enabled (id: {schedule_id})', 'info', sdk)
    else:
        sched = scheduler.create_schedule(
            name=name,
            owner_type='plugin',
            owner_id=PLUGIN_ID,
            trigger_type='interval',
            trigger_config={'seconds': interval},
            action_type='emit_event',
            action_config={'event_name': event_name, 'payload': {}},
        )
        schedule_id = sched['id']
        _log(f'Scheduler job registered (interval: {interval}s, id: {schedule_id})', 'info', sdk)

    if running:
        # Verify the job really landed in the live scheduler instead of
        # silently no-oping (the failure mode this guard exists to prevent).
        try:
            if scheduler._scheduler.get_job(schedule_id) is None:
                _log(
                    f'Schedule {name} ({schedule_id}) is missing from the running scheduler',
                    'error', sdk,
                )
        except Exception:
            pass
    return schedule_id


def _setup_scheduler(sdk=None):
    """Ensure the periodic todo-task scanner schedule exists."""
    global _scanner_schedule_id
    config = _load_config()
    interval = int(config.get('SCAN_INTERVAL_SECONDS', 300))
    schedule_id = _ensure_schedule(_SCHEDULE_NAME, interval, 'kanban_scan', sdk)
    if schedule_id:
        _scanner_schedule_id = schedule_id


def _setup_stale_scheduler(sdk=None):
    """Ensure the stale in-progress task scanner schedule exists."""
    global _stale_scanner_schedule_id
    config = _load_config()
    interval = int(config.get('STALE_SCAN_INTERVAL_SECONDS', 60))
    schedule_id = _ensure_schedule(_STALE_SCHEDULE_NAME, interval, 'kanban_stale_scan', sdk)
    if schedule_id:
        _stale_scanner_schedule_id = schedule_id


def on_enable(sdk=None):
    """Lifecycle hook: register the scanner schedules once the host app is up.

    Deliberately NOT executed at import time. Most processes that construct a
    PluginManager (including read-only CLI commands) import this handler, and a
    module-level cancel+recreate used to delete the schedule rows tracked by the
    live server: its APScheduler kept firing jobs for the deleted ids, every
    call was a no-op, and the auto-trigger stayed dead until the next restart.
    """
    global _scheduler_setup_done
    with _scheduler_setup_lock:
        if _scheduler_setup_done:
            return
        _scheduler_setup_done = True
    try:
        _setup_scheduler(sdk)
        _setup_stale_scheduler(sdk)
    except Exception as exc:
        _log(f'Failed to set up kanban schedules: {exc}', 'error', sdk)


# ─── Autopilot slash command ──────────────────────────────────────────────────

def _autopilot_handler(
    session_id: str,
    agent_id: str,
    external_user_id: str,
    channel_id: str | None,
    args: str,
) -> str:
    from models.db import db

    arg = args.strip().lower() if args else ""
    if not arg:
        state = "enabled" if _is_autopilot(agent_id) else "disabled"
        return f"Autopilot mode is currently {state}."
    if arg not in ("on", "off"):
        return "Usage: `/autopilot on` or `/autopilot off`"

    db.set_setting(f'plugin_agent_setting:kanban:{agent_id}:autopilot', '1' if arg == 'on' else '0')
    status = "enabled" if arg == "on" else "disabled"
    agent_name = agent_id
    try:
        from models.db import db as _db2
        agent_data = _db2.get_agent(agent_id)
        if agent_data:
            agent_name = agent_data.get("name", agent_id)
    except Exception:
        pass
    return f"Autopilot {status} for agent {agent_name}."


command_registry.register(
    "autopilot",
    _autopilot_handler,
    "Enable/disable autopilot mode for automatic task processing",
    [{
        "name": "state",
        "required": False,
        "description": "New autopilot state; omit to show current state",
        "options": ["on", "off"],
    }],
)




# ─── State handler ────────────────────────────────────────────────────────────

def _state_handler(agent_id: str, session_id: str, agent_state, label: str, data):
    """Handle kanban workflow state transitions via the state() built-in tool."""

    raw = data.get('task_id') if isinstance(data, dict) else data
    task_id = str(raw) if raw is not None else None
    key = _k(agent_id, session_id)

    # ── kanban:pick ───────────────────────────────────────────────────────────
    if label == 'kanban:pick':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:pick', {'task_id': '<id>'}).",
            }
        with _state_lock:
            existing_active = _active_tasks.get(key)
        if existing_active and existing_active != task_id:
            return {
                'result': 'error',
                'message': (
                    f"You cannot pick task '{task_id}' — you are still active on task "
                    f"'{existing_active}'. Call state('kanban:finish', {{'task_id': '{existing_active}'}}) "
                    f"to complete it first."
                ),
            }
        # Block pick if task has unmet dependencies
        try:
            from plugins.kanban.db import kanban_db as _kdb_pick
            unmet = _kdb_pick.get_unmet_dependencies(task_id)
            if unmet:
                blocking = ', '.join(f"#{t['id']} '{t['title']}'" for t in unmet)
                return {
                    'result': 'error',
                    'message': (
                        f"Cannot pick task #{task_id} — it has unmet dependencies. "
                        f"The following tasks must be completed first: {blocking}. "
                        f"Please work on those tasks first."
                    ),
                }
        except Exception as dep_exc:
            _log(f'Dependency check failed for task {task_id} during pick: {dep_exc}', 'error')
            return {
                'result': 'error',
                'message': (
                    f"Cannot pick task #{task_id} — dependency check failed. "
                    f"The system could not verify whether dependencies are met. "
                    f"Please try again later or contact an administrator if the issue persists."
                ),
            }
        with _state_lock:
            _pending_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()
            _awaiting_approval.discard(key)
        autopilot = _is_autopilot(agent_id)
        if autopilot:
            return {
                'result': 'success',
                'state': 'pending',
                'data': {'task_id': task_id, 'autopilot': True},
                'message': (
                    f"Kanban task '{task_id}' acknowledged — state set to pending. "
                    f"Autopilot is ON — skip user approval, call kanban_update_status(in-progress) immediately.\n"
                    f"Next steps:\n"
                    f"1. Call kanban_update_status(task_id='{task_id}', status='in-progress')\n"
                    f"2. Then call state('kanban:activate', {{'task_id': '{task_id}'}}) to unlock all tools"
                ),
            }
        else:
            return {
                'result': 'success',
                'state': 'pending',
                'data': {'task_id': task_id, 'autopilot': False},
                'allowed_tools': KANBAN_APPROVAL_PENDING_TOOLS,
                'message': (
                    f"Kanban task '{task_id}' acknowledged — state set to pending. "
                    f"Autopilot is OFF — present the task to the user and wait for approval.\n"
                    f"Status-changing tools are blocked until the user approves.\n"
                    f"Next steps:\n"
                    f"1. Present the task details to the user and ask for confirmation\n"
                    f"2. Once the user approves, call state('kanban:activate', {{'task_id': '{task_id}'}}) "
                    f"to update status to in-progress and unlock all tools"
                ),
            }

    # ── kanban:activate ───────────────────────────────────────────────────────
    if label == 'kanban:activate':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:activate', {'task_id': '<id>'}).",
            }
        # Block activate if task has unmet dependencies
        try:
            from plugins.kanban.db import kanban_db as _kdb_act
            unmet = _kdb_act.get_unmet_dependencies(task_id)
            if unmet:
                blocking = ', '.join(f"#{t['id']} '{t['title']}'" for t in unmet)
                return {
                    'result': 'error',
                    'message': (
                        f"Cannot activate task #{task_id} — it has unmet dependencies. "
                        f"The following tasks must be completed first: {blocking}. "
                        f"Please work on those tasks first."
                    ),
                }
        except Exception as dep_exc:
            _log(f'Dependency check failed for task {task_id} during activate: {dep_exc}', 'error')
            return {
                'result': 'error',
                'message': (
                    f"Cannot activate task #{task_id} — dependency check failed. "
                    f"The system could not verify whether dependencies are met. "
                    f"Please try again later or contact an administrator if the issue persists."
                ),
            }
        # Gate: autopilot=OFF requires explicit user approval before activation
        autopilot = _is_autopilot(agent_id)
        with _state_lock:
            granted_task = _approval_granted.get(key)
        if not autopilot and str(granted_task) != task_id:
            # Inline fallback: if approval wasn't pre-set (e.g. model called activate
            # without waiting for the SYSTEM REMINDER), check the DB conversation now.
            try:
                from models.db import db as _db2
                recent = _db2.get_session_messages(session_id, limit=10, agent_id=agent_id)
                last_user_msg = None
                last_agent_msg = None
                for msg in reversed(recent):
                    role = msg.get('role', '')
                    if role == 'user' and last_user_msg is None:
                        text = msg.get('content', '') or ''
                        if not text.startswith('[System') and not text.startswith('[SYSTEM'):
                            last_user_msg = text
                    elif role == 'assistant' and last_agent_msg is None:
                        text = msg.get('content', '') or ''
                        if text:
                            last_agent_msg = text
                    if last_user_msg and last_agent_msg:
                        break
                if last_user_msg and last_agent_msg:
                    if _classify_approval(last_agent_msg, last_user_msg):
                        with _state_lock:
                            _approval_granted[key] = task_id  # task_id is already string
            except Exception:
                pass
        with _state_lock:
            granted_task = _approval_granted.get(key)
        if not autopilot and str(granted_task) != task_id:
            return {
                'result': 'error',
                'message': (
                    f"Cannot activate task '{task_id}' — user has not approved yet. "
                    f"Present the task to the user and wait for their explicit confirmation before calling activate."
                ),
            }
        # Clear approval flag and waiting state now that activation is proceeding
        with _state_lock:
            _approval_granted.pop(key, None)
            _awaiting_approval.discard(key)
        # Validate task existence and archive status before activation
        try:
            from plugins.kanban.db import kanban_db
            task = kanban_db.get(task_id)
            if task is None:
                return {
                    'result': 'error',
                    'message': f"Cannot activate task '{task_id}' — task does not exist.",
                }
            if task.get('archived_at'):
                return {
                    'result': 'error',
                    'message': f"Cannot activate task '{task_id}' — task is archived.",
                }
            if not task.get('assignee'):
                return {
                    'result': 'error',
                    'message': f"Cannot activate task '{task_id}' — assign it before starting it.",
                }
            if task.get('status') not in ('in-progress', 'done'):
                # Auto-promote to in-progress on activation (no separate kanban_update_status call needed)
                old_status = task.get('status', 'todo')
                kanban_db.update(task_id, {'status': 'in-progress'})
                kanban_db.log_task_status_change(task_id, old_status, 'in-progress')
                try:
                    from backend.event_stream import event_stream
                    updated_task = kanban_db.get(task_id)
                    event_stream.emit('kanban_task_updated', {'task': updated_task})
                except Exception:
                    pass
        except Exception:
            pass  # DB unavailable — allow activation
        with _state_lock:
            _pending_tasks.pop(key, None)
            _active_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()
            _progress_reminder_armed[key] = False
        # Build task detail snippet for the activation message (used after context clear)
        _task_detail = ''
        try:
            from plugins.kanban.db import kanban_db as _kdb2
            _t = _kdb2.get(task_id)
            if _t:
                _task_detail = (
                    f'\n\n<task>\n'
                    f'**Task:** #{task_id} — {_t["title"]}\n'
                    f'**Priority:** {_t.get("priority", "low")}\n'
                )
                if _t.get('description'):
                    _task_detail += f'**Description:** {_t["description"]}\n'
                _task_detail += '</task>'
        except Exception:
            pass
        # Context was already cleared in _notify_agent before the task notification
        # was sent — nothing to do here.
        _ctx_cleared = False
        _ctx_note = (
            '\n\n**Note:** Chat history has been cleared for a fresh start. '
            'Call `use_skill("kanban")` to reload your kanban tools.'
            if _ctx_cleared else ''
        )
        return {
            'result': 'success',
            'state': 'active',
            'data': {'task_id': task_id},
            #'allowed_tools': None,
            'blocked_tools': None,
            'message': (
                f"Task '{task_id}' is now active. All tools are unlocked — proceed with the work."
                f"{_task_detail}"
                f"{_ctx_note}\n"
                f"When finished, call state('kanban:finish', {{'task_id': '{task_id}'}})."
            ),
        }

    # ── kanban:finish ─────────────────────────────────────────────────────────
    if label == 'kanban:finish':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:finish', {'task_id': '<id>'}).",
            }
        try:
            from plugins.kanban.db import kanban_db
            task = kanban_db.get(task_id)
            if task and task.get('status') != 'done':
                current_status = task.get('status', 'unknown')
                return {
                    'result': 'error',
                    'state': 'active',
                    'data': {'task_id': task_id},
                    'message': (
                        f"Cannot finish — task '{task_id}' status is '{current_status}', not 'done'. "
                        f"Call kanban_update_status(task_id='{task_id}', status='done') first."
                    ),
                }
        except Exception:
            pass  # DB unavailable — allow finish

        # --- Process Recorder: save full agent execution before state clear ---
        # Must happen BEFORE _active_tasks.pop so the agent is still marked busy,
        # preventing race with next task assignment (which may clear the session).
        try:
            config = _load_config()
            if config.get('ENABLE_PROCESS_RECORDER', False):
                from plugins.kanban.db import kanban_db as _kdb
                from models.db import db as _main_db
                session_id = agent_state.session_id if agent_state else None
                if session_id:
                    messages = _main_db.get_session_messages(session_id, limit=9999, agent_id=agent_id)
                    if messages:
                        _kdb.save_process_log(task_id, agent_id, session_id, messages)
        except Exception:
            pass  # Never block task completion on recorder failure

        # --- Session Archiver: save byte-exact LLM trace on task completion ---
        # Must happen BEFORE state is cleared so we capture the full task
        # execution. Clears the LLM trace afterward so the next clear_session()
        # (e.g. when next kanban task triggers) finds zero records and skips
        # gracefully instead of double-archiving.
        try:
            import config as _cfg
            if bool(_cfg.SESSION_ARCHIVE):
                _sid = agent_state.session_id if agent_state else None
                if _sid:
                    from models.session_archive import SessionArchiver
                    SessionArchiver.archive_session(agent_id, _sid)
                    from models.llm_trace import llm_trace_manager
                    llm_trace_manager.get(agent_id, _sid).clear()
                    llm_trace_manager.evict(agent_id, _sid)
        except Exception:
            pass  # Never block task completion on archive failure

        with _state_lock:
            _active_tasks.pop(key, None)
            _pending_tasks.pop(key, None)
            _paused_tasks.pop(key, None)
            _task_state_since.pop(key, None)
            _progress_reminder_armed.pop(key, None)
            _approval_granted.pop(key, None)
            _awaiting_approval.discard(key)
        finish_reminder = _load_config().get('FINISH_REMINDER', '').strip()
        msg = f"Task '{task_id}' completed. State cleared — ready for the next task."
        if finish_reminder:
            msg += f"\n\n**IMPORTANT!** {finish_reminder}"
        return {
            'result': 'success',
            'state': '',  # empty → executor calls clear_state
            'message': msg,
        }

    # \u2500\u2500 kanban:pause \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    if label == 'kanban:pause':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:pause', {'task_id': '<id>'}).",
            }
        if _active_tasks.get(key) != task_id:
            return {
                'result': 'error',
                'message': (
                    f"Cannot pause task '{task_id}' \u2014 it is not currently active for this agent. "
                    f"Only the agent working on the task can pause it."
                ),
            }
        # Pause the task: move from active to paused, set status to 'paused'
        with _state_lock:
            _active_tasks.pop(key, None)
            _paused_tasks[key] = task_id
            _task_state_since[key] = time.time()
        try:
            from plugins.kanban.db import kanban_db
            task = kanban_db.get(task_id)
            if task and task.get('status') == 'in-progress':
                old_status = task.get('status', 'in-progress')
                kanban_db.update(task_id, {'status': 'paused'})
                kanban_db.log_task_status_change(task_id, old_status, 'paused')
                try:
                    from backend.event_stream import event_stream
                    updated_task = kanban_db.get(task_id)
                    event_stream.emit('kanban_task_updated', {'task': updated_task})
                except Exception:
                    pass
        except Exception:
            pass  # DB unavailable \u2014 allow pause in memory
        return {
            'result': 'success',
            'state': 'paused',
            'data': {'task_id': task_id},
            'blocked_tools': KANBAN_ALLOWED_TOOLS_LIST,
            'message': (
                f"Task '{task_id}' paused. The task status is now 'paused'. "
                f"Tools are locked until you resume. "
                f"When ready to continue, call state('kanban:resume', {{'task_id': '{task_id}'}})."
            ),
        }

    # \u2500\u2500 kanban:resume \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    if label == 'kanban:resume':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:resume', {'task_id': '<id>'}).",
            }
        if _paused_tasks.get(key) != task_id:
            return {
                'result': 'error',
                'message': (
                    f"Cannot resume task '{task_id}' \u2014 it is not paused for this agent. "
                    f"Only the agent that paused the task can resume it."
                ),
            }
        # Resume the task: move from paused to active, set status back to 'in-progress'
        with _state_lock:
            _paused_tasks.pop(key, None)
            _active_tasks[key] = str(task_id)
            _task_state_since[key] = time.time()
            _progress_reminder_armed[key] = False
        try:
            from plugins.kanban.db import kanban_db
            task = kanban_db.get(task_id)
            if task and task.get('status') == 'paused':
                old_status = task.get('status', 'paused')
                kanban_db.update(task_id, {'status': 'in-progress'})
                kanban_db.log_task_status_change(task_id, old_status, 'in-progress')
                try:
                    from backend.event_stream import event_stream
                    updated_task = kanban_db.get(task_id)
                    event_stream.emit('kanban_task_updated', {'task': updated_task})
                except Exception:
                    pass
        except Exception:
            pass  # DB unavailable \u2014 allow resume in memory
        return {
            'result': 'success',
            'state': 'active',
            'data': {'task_id': task_id},
            'blocked_tools': None,
            'message': (
                f"Task '{task_id}' resumed. Back to active \u2014 continue working. "
                f"When finished, call kanban_update_status(task_id='{task_id}', status='done'), "
                f"then call state('kanban:finish', {{'task_id': '{task_id}'}})."
            ),
        }

    # \u2500\u2500 kanban:postpone \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    if label == 'kanban:postpone':
        if not task_id:
            return {
                'result': 'error',
                'message': "Missing task_id. Call state('kanban:postpone', {'task_id': '<id>'}).",
            }
        # Only allow postponing a task that is pending (not yet activated)
        if _pending_tasks.get(key) != task_id:
            return {
                'result': 'error',
                'message': (
                    f"Cannot postpone task '{task_id}' — it is not in pending state for this agent. "
                    f"Only a pending (not yet activated) task can be postponed."
                ),
            }
        # Clear pending state — task stays in 'todo' so scanner will re-notify later
        _pending_tasks.pop(key, None)
        _approval_granted.pop(key, None)
        _awaiting_approval.discard(key)
        return {
            'result': 'success',
            'state': '',
            'data': {'task_id': task_id},
            'blocked_tools': None,
            'message': (
                f"Task '{task_id}' postponed. The task status remains 'todo' and will be "
                f"re-notified by the scanner later. You can continue your current work."
            ),
        }

    return None  # label not handled


# ─── Interactive-question suppressor ──────────────────────────────────────────

def _ask_user_suppressor(agent_id: str, tool_name: str,
                         session_id: Optional[str] = None) -> Optional[str]:
    """Hide ``ask_user`` while autopilot works a task with nobody watching.

    Autopilot means the agent starts and runs a task on its own. An open question
    card has no timeout, so the run would stall until somebody happens to look at
    the chat. The tool is therefore suppressed while the agent has an active or
    pending task, and only when autopilot is ON: with autopilot OFF the human is
    present and approving the task, so asking a question is legitimate.
    """
    if tool_name != 'ask_user':
        return None
    if not _is_autopilot(agent_id):
        return None

    key = _k(agent_id, session_id)
    with _state_lock:
        task_id = _active_tasks.get(key) or _pending_tasks.get(key)
    if not task_id:
        # After a restart the in-memory maps are empty while the session still
        # holds its kanban state slot. Fall back to that durable per-session
        # slot (never the agent-wide board row, which would leak the task into
        # every other session of the agent) so the hole cannot reopen mid-task.
        task_id = _durable_task_for_session(agent_id, session_id)
    if not task_id:
        return None
    return (f'autopilot is working on kanban task #{task_id} without a human '
            'watching, so no one can answer a question')


# ─── Tool guard ───────────────────────────────────────────────────────────────

def _tool_guard(agent_id: str, tool_name: str, args: dict,
                context: Optional[dict] = None) -> Optional[dict]:
    """Block tools for agents with a pending or paused task.

    Pending: Autopilot=ON allows KANBAN_ALLOWED_TOOLS. Autopilot=OFF allows
             KANBAN_APPROVAL_PENDING_TOOLS (excludes update_status/update_task).
    Paused:  Only allow state(kanban:resume) and minimal kanban read tools.
    """
    key = _k(agent_id, (context or {}).get('session_id'))
    # \u2500\u2500 Paused guard \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    with _state_lock:
        paused_task_id = _paused_tasks.get(key)
    if paused_task_id:
        # Allow only state (to resume) and kanban read tools
        if tool_name in ('state', 'kanban_search_tasks', 'kanban_get_task', 'kanban_add_comment'):
            return None
        msg = (
            f"Tool '{tool_name}' is blocked — task '{paused_task_id}' is paused. "
            f"Call state('kanban:resume', {{'task_id': '{paused_task_id}'}}) to resume work."
        )
        return {'block': True, 'error': msg}

    with _state_lock:
        task_id = _pending_tasks.get(key)
    if not task_id:
        return None

    # Determine autopilot setting — governs which tools are allowed in pending state
    autopilot = _is_autopilot(agent_id)

    allowed = KANBAN_ALLOWED_TOOLS if autopilot else KANBAN_APPROVAL_PENDING_TOOLS
    if tool_name in allowed:
        return None

    # Self-heal: verify task is still pending on disk
    try:
        from plugins.kanban.db import kanban_db
        task = kanban_db.get(task_id)
        if task is None or task.get('status') in ('done', 'in-progress'):
            with _state_lock:
                _pending_tasks.pop(key, None)
            return None
        # Clear if task is no longer assigned to this agent
        if task.get('assignee') and task.get('assignee') != agent_id:
            with _state_lock:
                _pending_tasks.pop(key, None)
            return None
    except Exception as e:
        import logging
        logging.getLogger('kanban.tool_guard').warning(
            'Self-heal DB check failed for agent %s task %s: %s', agent_id, task_id, e
        )

    if autopilot:
        msg = (
            f"Tool '{tool_name}' is blocked — you have a pending kanban task '{task_id}'. "
            f"Call state('kanban:activate', {{'task_id': '{task_id}'}}) to start it first."
        )
    else:
        msg = (
            f"Tool '{tool_name}' is blocked — task '{task_id}' is waiting for user approval. "
            f"Present the task to the user and wait for their explicit confirmation. "
            f"Do NOT start working until the user says yes. "
            f"Once they approve, call state('kanban:activate', {{'task_id': '{task_id}'}}) to begin."
        )
    return {'block': True, 'error': msg}


# ─── Message interceptor ──────────────────────────────────────────────────────

def _build_injection(agent_id: str, content: str, messages: list,
                     session_id: Optional[str] = None):
    """Inject kanban reminders based on workflow state.

    on_tool_executed updates state asynchronously via the event stream, so we
    cannot rely on _pending_tasks/_active_tasks/_progress_reminder_armed being
    up-to-date by the time this runs. Instead we derive the current-iteration
    tool calls and results directly from the messages list, which is already
    populated synchronously before this function is called.
    """
    key = _k(agent_id, session_id)
    # ── derive what tools were called+succeeded in this LLM iteration ──────────
    # Walk messages in reverse: collect tool results, stop at assistant message.
    just_called: dict = {}   # fn_name -> {'args': dict, 'result': dict}
    tool_results_by_id: dict = {}

    for msg in reversed(messages):
        role = msg.get('role', '')
        if role == 'tool':
            tc_id = msg.get('tool_call_id', '')
            try:
                tool_results_by_id[tc_id] = _json.loads(msg.get('content', '{}'))
            except Exception:
                tool_results_by_id[tc_id] = {}
        elif role == 'assistant':
            for tc in (msg.get('tool_calls') or []):
                fn = tc.get('function', {}).get('name', '')
                try:
                    args = _json.loads(tc.get('function', {}).get('arguments', '{}'))
                except Exception:
                    args = {}
                just_called[fn] = {
                    'args': args,
                    'result': tool_results_by_id.get(tc.get('id', ''), {}),
                }
            break   # only inspect the most recent assistant turn

    # ── sync _progress_reminder_armed from just_called (compensate for async) ──
    with _state_lock:
        if key in _active_tasks:
            if just_called:
                if any(fn not in KANBAN_ALLOWED_TOOLS for fn in just_called):
                    _progress_reminder_armed[key] = True
                else:
                    _progress_reminder_armed[key] = False

    # ── pending: agent picked task but hasn't started it yet ────────────────────
    with _state_lock:
        pending_task_id = _pending_tasks.get(key)
    if pending_task_id:
        task_id = pending_task_id

        # Skip if kanban:activate or kanban_update_status(in-progress) was just called this turn
        # (on_tool_executed hasn't cleared _pending_tasks yet — it's async)
        ku = just_called.get('kanban_update_status', {})
        if ku.get('args', {}).get('status') == 'in-progress':
            return None
        st = just_called.get('state', {})
        if st.get('args', {}).get('label') == 'kanban:activate':
            # Only skip when activation actually succeeded; if it failed (e.g. approval
            # gate rejected it), fall through so the classifier can run this turn.
            if st.get('result', {}).get('result') == 'success':
                return None

        # ── autopilot=OFF: check if user just approved via LLM classifier ────
        autopilot = _is_autopilot(agent_id)

        print(f'[kanban/interceptor] pending agent={agent_id} task={task_id} '
              f'autopilot={autopilot} granted={_approval_granted.get(key)!r} '
              f'awaiting={key in _awaiting_approval}')
        with _state_lock:
            granted_task = _approval_granted.get(key)
        if not autopilot and str(granted_task) != task_id:
            # Find last real user message and last agent text (for classifier context)
            last_user_msg = None
            last_agent_msg = None
            for msg in reversed(messages):
                role = msg.get('role', '')
                if role == 'user' and last_user_msg is None:
                    text = msg.get('content', '') or ''
                    # Skip system-injected messages
                    if not text.startswith('[System') and not text.startswith('[SYSTEM'):
                        last_user_msg = text
                elif role == 'assistant' and last_agent_msg is None:
                    text = msg.get('content', '') or ''
                    if text:
                        last_agent_msg = text
                if last_user_msg is not None and last_agent_msg is not None:
                    break

            print(f'[kanban/interceptor] last_user={last_user_msg!r:.60} has_agent_msg={bool(last_agent_msg)}')
            if last_user_msg and last_agent_msg:
                approved = _classify_approval(last_agent_msg, last_user_msg)
                if approved:
                    with _state_lock:
                        _approval_granted[key] = task_id
                    _log(f'Approval granted for agent {agent_id} on task {task_id} '
                         f'(user: {last_user_msg!r:.60})')

        with _state_lock:
            granted_task = _approval_granted.get(key)
            is_awaiting = key in _awaiting_approval
        if not autopilot and str(granted_task) != task_id:
            if not is_awaiting:
                # First time in this pending state — tell agent to present the task
                with _state_lock:
                    _awaiting_approval.add(key)
                _present_reminder = (
                    f"[SYSTEM REMINDER] You have acknowledged task '{task_id}'. "
                    f"Present the task to the user and ask for their confirmation. "
                    f"Once they approve, call state('kanban:activate', {{'task_id': '{task_id}'}})."
                )
                # Dedup: skip if already in recent messages
                _tail = messages[-6:]
                if any(m.get('role') == 'user' and m.get('content') == _present_reminder
                       for m in _tail):
                    return None
                return {'inject': _present_reminder}
            # Already presented — stay silent. Tool guard blocks unauthorized work.
            # Agent just needs to wait; injecting a reminder here causes re-present loops.
            return None

        # ── autopilot=ON pending: detect plan generation and nudge ──
        if autopilot and content and RE_PLAN.search(content):
            _plan_nudge = (
                f"[SYSTEM REMINDER] Autopilot is ON — no plan or approval needed. "
#                f"Call kanban_update_status(task_id='{task_id}', status='in-progress') "
#                f"and state('kanban:activate', {{'task_id': '{task_id}'}}) NOW."
            )
            if not any(m.get('role') == 'user' and m.get('content') == _plan_nudge
                       for m in messages):
                return {'inject': _plan_nudge}

        _approved_reminder = (
            f"[SYSTEM] User approved task '{task_id}'. "
#            f"Call state('kanban:activate', {{'task_id': '{task_id}'}}) NOW. "
#            f"Do NOT respond with text first — make the tool call immediately."
        )
        # Dedup: skip if the same reminder was already injected anywhere in messages.
        # Using only messages[-6:] caused infinite loops when each iteration added
        # messages that pushed the original injection out of the window.
        if any(m.get('role') == 'user' and m.get('content') == _approved_reminder
               for m in messages):
            return None
        return {'inject': _approved_reminder}

    with _state_lock:
        active_task_id = _active_tasks.get(key)
    if not active_task_id:
        return None

    task_id = active_task_id

    # ── active: skip if kanban_update_status(done) was just called this turn ───
    ku = just_called.get('kanban_update_status', {})
    if ku.get('args', {}).get('status') == 'done':
        return None

    # ── done reminder: LLM text is a genuine completion statement (task #1010) ───────────────────
    if content and is_done_statement(content):
        done_reminder = (
            f"[SYSTEM REMINDER] You indicated the work is done. You MUST:\n"
            f"1. Call kanban_update_status(task_id='{task_id}', status='done')\n"
            f"2. Call state('kanban:finish', {{'task_id': '{task_id}'}})\n"
            f"Do this NOW before sending your final response."
        )
        # Dedup: inject the DONE reminder at most once per turn. Injected
        # reminders live only in this turn's ``messages`` list (they are never
        # persisted to chat_messages), so an exact-content hit means this turn
        # was already nudged. Same pattern as the approval reminder above.
        if any(m.get('role') == 'user' and m.get('content') == done_reminder
               for m in messages):
            return None
        return {'inject': done_reminder}

    # ── autopilot=ON active: detect plan generation and nudge ──
    _autopilot_active = _is_autopilot(agent_id)
    if _autopilot_active and content and RE_PLAN.search(content):
        _active_plan_nudge = (
            f"[SYSTEM REMINDER] You are in autopilot mode. "
            f"Execute directly — skip plan generation. "
            f"Your task is #{task_id} — work on it now."
        )
        if not any(m.get('role') == 'user' and m.get('content') == _active_plan_nudge
                   for m in messages):
            return {'inject': _active_plan_nudge}

    # ── progress reminder: agent used a real tool, time to log progress ─────
    with _state_lock:
        is_armed = _progress_reminder_armed.get(key, False)
        if is_armed:
            _progress_reminder_armed[key] = False
    if is_armed:
        return {
            'inject': (
                f"[SYSTEM REMINDER] If You just made progress on task '{task_id}'. "
                f"Please call kanban_add_comment(task_id='{task_id}', content='<brief progress summary>') "
                f"to log this update on the kanban board."
            )
        }

    return None


def _message_interceptor(agent_id: str, content: str, messages: list,
                         session_id: Optional[str] = None):
    """Session-scoped message interceptor; audit-logs every injected reminder.

    Injected reminders are not stored in chat_messages, so a debug log line with
    agent, session and task is the only trace for auditing which session got what.
    """
    result = _build_injection(agent_id, content, messages, session_id=session_id)
    if result and _logger.isEnabledFor(logging.DEBUG):
        try:
            key = _k(agent_id, session_id)
            with _state_lock:
                task_id = (_active_tasks.get(key) or _pending_tasks.get(key)
                           or _paused_tasks.get(key))
            inject = result.get('inject')
            if isinstance(inject, list):
                inject = ' | '.join(str(m.get('content', '')) if isinstance(m, dict) else str(m)
                                    for m in inject)
            _logger.debug(
                'kanban reminder injected agent=%s session=%s task=%s text=%.120s',
                agent_id, session_id or '-', task_id or '-', str(inject).replace('\n', ' '))
        except Exception:
            pass
    return result


# ─── Builtin suppressor ───────────────────────────────────────────────────────

def _builtin_suppressor(agent_id: str, builtin_id: str) -> bool:
    """Hide builtin:update_tasks when the agent has kanban skill assigned."""
    if builtin_id != 'builtin:update_tasks':
        return False
    try:
        from models.db import db
        return 'kanban' in (db.get_agent_skills(agent_id) or [])
    except Exception:
        return False


# ─── Event handlers ───────────────────────────────────────────────────────────

def on_kanban_task_created(event, sdk):
    """Task created — notification is handled by the periodic scanner, not here."""
    pass


def on_kanban_task_updated(event, sdk):
    """Clear workflow state when a task status changes."""
    task = event.get('task', {})
    if not task:
        return

    task_id = task.get('id', '')
    status = task.get('status', '')
    assignee = task.get('assignee', '')

    if status in ('todo', 'done', 'paused'):
        # Clear agent's pending/active state for this task so the next scan
        # can re-notify them (handles agent stopped mid-workflow, task reset, etc.)
        # The event carries no session, so clear the entry in whichever session
        # of the assignee holds this task (only that session's state is touched).
        with _state_lock:
            if assignee:
                _tid = str(task_id)
                for _key in [k for k, v in _pending_tasks.items()
                             if k[0] == assignee and str(v) == _tid]:
                    _pending_tasks.pop(_key, None)
                    _approval_granted.pop(_key, None)
                    _awaiting_approval.discard(_key)
                for _key in [k for k, v in _active_tasks.items()
                             if k[0] == assignee and str(v) == _tid]:
                    _active_tasks.pop(_key, None)
                # _paused_tasks: a task manually changed to 'paused' from outside
                # (not via state) is already tracked correctly.


def on_schedule_fired(event, sdk):
    """Route scheduled events to the appropriate scan function."""
    if event.get('owner_type') != 'plugin' or event.get('owner_id') != PLUGIN_ID:
        return
    if _skip_if_notifier_paused('scheduled scan', sdk):
        return
    if event.get('name') == _STALE_SCHEDULE_NAME:
        _scan_stale_tasks(sdk)
    else:
        _scan_and_notify(sdk)
        _scan_comments_for_followup(sdk)


def on_tool_executed(event, sdk):
    """Update workflow state on kanban tool calls; arm progress reminder on work."""
    tool_name = event.get('tool_name', '')
    agent_id = event.get('agent_id', '')
    if not agent_id:
        return
    session_id = event.get('session_id')
    key = _k(agent_id, session_id)

    # Flash the title of the task this session is working on (throttled inside).
    _emit_task_activity(agent_id, tool_name, session_id=session_id)

    # ── kanban_add_comment: discharge progress reminder ───────────────────────
    # A successful comment IS the acknowledgement the reminder asks for, so it
    # must clear the flag, never re-arm it. Re-arming here made every comment
    # the fuel for another reminder and kept the agent looping (task #1013).
    # The early return also keeps comments out of the generic arming path below.
    if tool_name == 'kanban_add_comment':
        result = event.get('tool_result', {})
        if isinstance(result, str):
            try:
                result = _json.loads(result)
            except Exception:
                pass
        if isinstance(result, dict) and result.get('status') == 'success':
            with _state_lock:
                _progress_reminder_armed[key] = False
        return

    # ── kanban_update_status: update workflow state ───────────────────────────
    if tool_name in ('kanban_update_status', 'kanban_update_task'):
        result = event.get('tool_result', {})
        if isinstance(result, str):
            try:
                result = _json.loads(result)
            except Exception:
                return
        task = result.get('task', {})
        task_status = task.get('status')

        if task_status == 'in-progress':
            task_id = task.get('id', '')
            with _state_lock:
                _pending_tasks.pop(key, None)
                if task_id:
                    _active_tasks[key] = str(task_id)
                    _task_state_since[key] = time.time()
                _progress_reminder_armed[key] = False
            # Flash the newly activated task on the board right away.
            _emit_task_activity(agent_id, tool_name, task_id=task_id, session_id=session_id)
            _log(f'Guard cleared for agent {agent_id} — task activated', 'info', sdk)

        elif task_status == 'paused':
            task_id = task.get('id', '')
            with _state_lock:
                _pending_tasks.pop(key, None)
                if task_id:
                    _active_tasks.pop(key, None)
                    _paused_tasks[key] = str(task_id)
                    _task_state_since[key] = time.time()
                _progress_reminder_armed.pop(key, None)
            _log(f'Task paused for agent {agent_id} — task {task_id}', 'info', sdk)

        elif task_status == 'done':
            with _state_lock:
                _pending_tasks.pop(key, None)
                _active_tasks.pop(key, None)
                _paused_tasks.pop(key, None)
                _task_state_since.pop(key, None)
                _progress_reminder_armed.pop(key, None)
                task_id = task.get('id', '')
                if task_id:
                    _recently_completed[key] = str(task_id)
            _log(f'Agent {agent_id} marked task done -- will auto-comment on final answer', 'info', sdk)
            _log(f'Guard cleared for agent {agent_id} — task done, triggering scan in 10s', 'info', sdk)
            global _pending_scan_timer
            with _state_lock:
                if _pending_scan_timer is not None:
                    _pending_scan_timer.cancel()
                def _scan_all(sdk=sdk):
                    _scan_and_notify(sdk)
                    _scan_comments_for_followup(sdk)
                _pending_scan_timer = threading.Timer(20.0, _scan_all)
                _pending_scan_timer.daemon = True
                _pending_scan_timer.start()
        return

    # ── Any other non-kanban tool: arm the progress reminder ──────────────────
    # Only arm if tool succeeded — don't trigger reminder for blocked/errored calls
    with _state_lock:
        is_active = key in _active_tasks
    if tool_name not in KANBAN_ALLOWED_TOOLS and is_active:
        if not event.get('has_error', False):
            with _state_lock:
                _progress_reminder_armed[key] = True


def on_tool_call_started(event, sdk):
    """Start the task-title flash on the board the moment a tool is invoked."""
    agent_id = event.get('agent_id', '')
    if not agent_id:
        return
    _emit_task_activity(agent_id, event.get('tool_name', ''),
                        session_id=event.get('session_id'))


def on_turn_complete(event, sdk):
    """End the task-title flash when the agent finishes its turn."""
    agent_id = event.get('agent_id', '')
    if not agent_id:
        return
    _emit_task_idle(agent_id, session_id=event.get('session_id'))



# --- Final answer auto-comment ---


def _on_final_answer(data: dict):
    """Auto-post the agent's final answer as a comment if the agent
    just marked a kanban task as done. Skip if answer is empty/error/short."""
    agent_id = data.get('agent_id', '')
    if not agent_id:
        return
    with _state_lock:
        task_id = _recently_completed.pop(_k(agent_id, data.get('session_id')), None)
    if not task_id:
        return
    answer = data.get('answer', '') or ''
    if not answer or len(answer) <= 60:
        return
    if data.get('loop_terminated') or data.get('is_error'):
        return
    try:
        from plugins.kanban.db import kanban_db
        task = kanban_db.get(task_id)
        if not task or task.get('status') != 'done':
            return
        kanban_db.add_comment(task_id, answer, author=agent_id)
        _log(f'Agent {agent_id} final answer auto-posted as comment on task #{task_id}', 'info')
    except Exception as e:
        _log(f'Failed to auto-comment final answer on task #{task_id}: {e}', 'error')


# ─── One-time migration: kanban_agent → kanban skill ID ──────────────────────

def _migrate_skill_id():
    """Rename legacy 'kanban_agent' skill ID references in the DB to 'kanban'."""
    try:
        from models.db import db
        conn = db._connect()
        with conn:
            conn.execute(
                "UPDATE settings SET key = 'skill_enabled:kanban' WHERE key = 'skill_enabled:kanban_agent'"
            )
            conn.execute(
                "UPDATE settings SET key = REPLACE(key, 'skill_config:kanban_agent:', 'skill_config:kanban:')"
                " WHERE key LIKE 'skill_config:kanban_agent:%'"
            )
            conn.execute(
                "UPDATE agent_skills SET skill_id = 'kanban' WHERE skill_id = 'kanban_agent'"
            )
    except Exception:
        pass

_migrate_skill_id()

# ─── Register handlers ────────────────────────────────────────────────────────

try:
    from backend.plugin_manager import (
        register_state_handler,
        register_tool_guard,
        register_tool_suppressor,
        register_message_interceptor,
        register_builtin_suppressor,
    )
    register_state_handler('kanban', _state_handler)
    register_tool_guard(_tool_guard)
    register_tool_suppressor(_ask_user_suppressor)
    register_message_interceptor(_message_interceptor)
    register_builtin_suppressor(_builtin_suppressor)
    # Subscribe to final_answer event for auto-comment on completed tasks
    from backend.event_stream import event_stream
    event_stream.on('final_answer', _on_final_answer)

except Exception:
    pass

# ─── Register scheduler jobs when module is loaded ───────────────────────────
# Scheduler jobs are registered from the on_enable() lifecycle hook below,
# never at import time (see the safety note on _ensure_schedule).

# ─── CLI Command Handlers ──────────────────────────────────────────────────────

def cli_kanban_add_task(title, description=None, priority=None, assignee=None):
    """Create a new kanban task via CLI."""
    from plugins.kanban.db import kanban_db
    from datetime import datetime, timezone
    import sys

    if priority is None:
        priority = 'low'
    if priority not in ('low', 'medium', 'high'):
        print(f"Error: Invalid priority '{priority}'. Must be low, medium, or high.")
        sys.exit(1)

    now = datetime.now(timezone.utc).isoformat()
    task = kanban_db.create({
        "title": title,
        "description": description or "",
        "status": "todo",
        "priority": priority,
        "assignee": assignee,
        "completed_at": None,
        "created_at": now,
        "updated_at": now,
    })
    print(f"Task created: #{task['id']} \"{task['title']}\" (priority: {task['priority']}, assignee: {task['assignee'] or 'none'})")


def cli_kanban_rm_task(task_id):
    """Delete a kanban task by ID."""
    from plugins.kanban.db import kanban_db
    import sys

    if not task_id.isdigit():
        print(f"Error: Invalid task ID '{task_id}'. Must be a number.")
        sys.exit(1)

    tid = int(task_id)
    task = kanban_db.get(tid)
    if not task:
        print(f"Error: Task #{tid} not found.")
        sys.exit(1)

    kanban_db.delete(tid)
    print(f"Task #{tid} \"{task['title']}\" deleted.")


def cli_kanban_update_task(task_id, title=None, description=None, status=None, priority=None, assignee=None):
    """Update a kanban task field by ID."""
    from plugins.kanban.db import kanban_db
    from datetime import datetime, timezone
    import sys

    if not task_id.isdigit():
        print(f"Error: Invalid task ID '{task_id}'. Must be a number.")
        sys.exit(1)

    tid = int(task_id)
    task = kanban_db.get(tid)
    if not task:
        print(f"Error: Task #{tid} not found.")
        sys.exit(1)

    # Guard: prevent assignee changes on done or archived tasks
    if assignee is not None:
        if task.get('status') == 'done' or task.get('archived_at'):
            print("Error: Cannot change assignee on a completed or archived task.")
            sys.exit(1)

    fields = {}
    if title is not None:
        fields['title'] = title
    if description is not None:
        fields['description'] = description
    if status is not None:
        fields['status'] = status
    if priority is not None:
        if priority not in ('low', 'medium', 'high'):
            print(f"Error: Invalid priority '{priority}'. Must be low, medium, or high.")
            sys.exit(1)
        fields['priority'] = priority
    if assignee is not None:
        fields['assignee'] = assignee if assignee.lower() not in ('none', 'null', '') else None

    if not fields:
        print("Error: No fields to update. Specify at least one of: --title, --description, --status, --priority, --assignee")
        sys.exit(1)

    # Auto-set completed_at when status changes to done
    if status == 'done' and not task.get('completed_at'):
        fields['completed_at'] = datetime.now(timezone.utc).isoformat()

    updated = kanban_db.update(tid, fields)
    if not updated:
        print(f"Error: Failed to update task #{tid}.")
        sys.exit(1)

    parts_out = []
    for k, v in fields.items():
        if k == 'completed_at':
            continue
        parts_out.append(f"{k}={v or 'none'}")
    print(f"Task #{tid} updated: {', '.join(parts_out)}")
