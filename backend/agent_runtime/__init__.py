"""
Agent Runtime package.

Public API (unchanged from the old single-file module):
  - AgentRuntime   — the runtime class
  - agent_runtime  — the global singleton instance
  - DEFAULT_SUMMARIZE_PROMPT — the default summarization prompt template
"""

import logging
import threading

from backend.agent_runtime.runtime import AgentRuntime
from backend.agent_runtime.summarizer import DEFAULT_SUMMARIZE_PROMPT

log = logging.getLogger(__name__)

# Global singleton — started once at import time (workers launched in __init__)
agent_runtime = AgentRuntime()


def _on_summary_updated(event):
    """After summarization, run the single knowledge pipeline in background.

    Calls ``process_knowledge()`` which extracts entities, inserts inline
    wiki-links into existing KB docs, and emits ``doc_updated``.
    """
    # event_stream.emit() delivers the data dict FLAT (no 'payload' wrapper), so
    # read fields off the event directly. (Falling back to a 'payload' key keeps
    # this resilient if an emitter ever wraps.)
    payload = event.get('payload') or event
    agent_id = payload.get('agent_id')
    session_id = payload.get('session_id')
    summary = payload.get('summary')
    # Latest turns not yet folded into the summary — handed to the Knowledge
    # Organizer as conversation context so freshly-mentioned info isn't lost.
    tail_messages = payload.get('tail_messages') or []
    if not (agent_id and session_id and summary):
        return

    import threading
    from backend.agent_runtime.memory_manager import process_knowledge
    from backend.llm_usage_events import usage_context
    from models.db import db

    agent = db.get_agent(agent_id)
    if not agent:
        return

    # A one-shot question (agent_oneshot) is a task, not a conversation: it must not become knowledge.
    try:
        from backend.agent_oneshot import is_oneshot_external_id
        from backend.ephemeral_sessions import is_memory_blocked
        session = db.get_session_with_details(session_id) or {}
        if is_oneshot_external_id(session.get('external_user_id')) or is_memory_blocked(session_id):
            log.info("[summary_updated] session %s is not to be remembered; no knowledge extraction", session_id)
            return
    except Exception:
        pass

    def _run_extract():
        with usage_context('memory', agent_id, agent.get('name'), session_id):
            process_knowledge(agent, session_id, summary,
                              AgentRuntime._llm_serializer._llm_lock,
                              recent_messages=tail_messages)

    threading.Thread(target=_run_extract, daemon=True).start()


def _on_doc_updated(event):
    """When KB docs are modified, trigger an evomem sync.

    The evomem binary scans the updated markdown files, parses inline wiki-links,
    and rebuilds the graph database (.evomem.db).
    """
    payload = event.get('payload', {})
    agent_id = payload.get('agent_id')
    modified_slugs = payload.get('modified_slugs', [])
    if not agent_id:
        return
    log.info("[doc_updated] agent=%s modified=%d slug(s) -- running sync",
             agent_id, len(modified_slugs))
    from backend.agent_runtime.evomem_client import sync as evomem_sync
    try:
        evomem_sync(agent_id)
    except Exception as e:
        log.warning("[doc_updated] sync failed for %s: %s", agent_id, e)


# Register event listeners
try:
    from backend.event_stream import event_stream
    event_stream.on('summary_updated', _on_summary_updated)
    event_stream.on('doc_updated', _on_doc_updated)
    from backend.agent_runtime.skill_learner import on_turn_complete as _learn_skills
    event_stream.on('turn_complete', _learn_skills)
    from backend.agent_runtime.path_memory import on_tool_executed as _record_dirs
    event_stream.on('tool_executed', _record_dirs)
    # Auto-forward sub-agent/inter-agent replies to the originating agent's session.
    # Must be registered here (not lazily in agent_messaging.py) so it fires
    # regardless of whether agent_messaging tools have been loaded yet.
    from backend.tools.agent_messaging import _on_final_answer
    event_stream.on('final_answer', _on_final_answer)
except Exception:
    pass


# Periodic orphan sweeper for abandoned agent-template simulations.  Runs once
# at start (covering a crash since the previous boot) then on an interval,
# reaping stray /tmp/evonic_agent_template_simulation/* trees.
try:
    from backend.agent_runtime.simulation_runtime import start_orphan_sweeper
    start_orphan_sweeper()
except Exception:
    log.warning("simulation orphan sweeper failed to start", exc_info=True)


# Knowledge-base docs with an `expires` date are deleted once it has passed (docs without one are never touched).
try:
    from backend.kb_expiry import start as start_kb_expiry
    start_kb_expiry()
except Exception:
    log.warning("kb expiry sweep failed to start", exc_info=True)


__all__ = ['AgentRuntime', 'agent_runtime', 'DEFAULT_SUMMARIZE_PROMPT']
