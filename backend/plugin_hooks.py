"""
Plugin Hooks — six hook registries for extending agent behavior.

Tool Guards, Message Interceptors, Turn Context Providers, Busy Message
Providers, Builtin Suppressors, and State Handlers — all live here as
module-level registries with register/unregister/dispatch functions.
"""

import logging
from typing import Dict, Optional, Callable

_logger = logging.getLogger(__name__)

# Generic synchronous short-circuit hooks. Context is trusted runtime data.
_turn_gates: list = []
_tool_result_gates: list = []

# Attachment-policy hooks run after send_file canonicalizes a path and before
# file metadata or bytes are exposed. Hooks receive (agent, canonical_path) and
# return None to allow or {"error": "..."} to reject the attachment.
_attachment_policies: list = []


def register_attachment_policy(fn: Callable) -> None:
    """Register a synchronous attachment policy hook."""
    if fn not in _attachment_policies:
        _attachment_policies.append(fn)


def unregister_attachment_policy(fn: Callable) -> None:
    """Remove a previously registered attachment policy hook."""
    if fn in _attachment_policies:
        _attachment_policies.remove(fn)


def check_attachment_policies(agent: dict, canonical_path: str) -> Optional[dict]:
    """Return the first rejection from attachment policy hooks."""
    for policy in list(_attachment_policies):
        try:
            result = policy(agent, canonical_path)
            if result:
                return result
        except Exception:
            _logger.exception("Plugin attachment policy failed")
    return None


def register_turn_gate(fn: Callable) -> None:
    if fn not in _turn_gates:
        _turn_gates.append(fn)


def unregister_turn_gate(fn: Callable) -> None:
    if fn in _turn_gates:
        _turn_gates.remove(fn)


def run_turn_gates(context: dict) -> Optional[dict]:
    directives = {}
    for gate in list(_turn_gates):
        try:
            result = gate(context)
            if not result:
                continue
            if result.get('handled'):
                return {**directives, **result}
            if result.get('suppress_intermediate'):
                directives['suppress_intermediate'] = True
            if result.get('required_tool'):
                directives['required_tool'] = str(result['required_tool'])
        except Exception:
            _logger.exception("Plugin turn gate failed")
    return directives or None


def register_tool_result_gate(fn: Callable) -> None:
    if fn not in _tool_result_gates:
        _tool_result_gates.append(fn)


def unregister_tool_result_gate(fn: Callable) -> None:
    if fn in _tool_result_gates:
        _tool_result_gates.remove(fn)


def run_tool_result_gates(context: dict, tool_name: str, args: dict,
                          result) -> Optional[dict]:
    for gate in list(_tool_result_gates):
        try:
            decision = gate(context, tool_name, args, result)
            if decision and decision.get('terminate_turn'):
                return decision
        except Exception:
            _logger.exception("Plugin tool-result gate failed")
    return None


# ═══════════════════════════════════════════════════════════════════
# Tool Guard Registry
# ═══════════════════════════════════════════════════════════════════
# A generic synchronous pre-execution hook that plugins can use to block
# specific tool calls. Guards are plain callables:
#   guard(agent_id: str, tool_name: str, args: dict) -> Optional[dict]
# Return {'block': True, 'error': '...'} to block, or None to allow.
# ``context`` carries trusted turn data, including ``turn_metadata``: the metadata of the
# message that started the turn (for example a plugin's notification).

_tool_guards: list = []
# Guards registered with required=True fail closed: if one raises, the call is blocked
# instead of being allowed (a guard that is a safety boundary must not fail open).
_required_tool_guards: list = []


def register_tool_guard(fn: Callable, required: bool = False) -> None:
    """Register a synchronous pre-execution tool guard."""
    if fn not in _tool_guards:
        _tool_guards.append(fn)
    if required and fn not in _required_tool_guards:
        _required_tool_guards.append(fn)


def unregister_tool_guard(fn: Callable) -> None:
    """Remove a previously registered tool guard."""
    if fn in _tool_guards:
        _tool_guards.remove(fn)
    if fn in _required_tool_guards:
        _required_tool_guards.remove(fn)


def check_tool_guards(agent_id: str, tool_name: str, args: dict,
                      context: dict = None) -> Optional[dict]:
    """Run guards, passing trusted context to guards that accept it."""
    for guard in list(_tool_guards):
        try:
            try:
                result = guard(agent_id, tool_name, args, context or {})
            except TypeError:
                result = guard(agent_id, tool_name, args)
            if result and (result.get('block') or result.get('level') == 'requires_approval'):
                return result
        except Exception:
            if guard in _required_tool_guards:
                _logger.exception("Required tool guard failed; blocking %s", tool_name)
                return {'block': True, 'error': 'Blocked: a required safety guard failed, so this call was not allowed.'}
    return None


# ═══════════════════════════════════════════════════════════════════
# Message Interceptor Registry
# ═══════════════════════════════════════════════════════════════════
# A generic synchronous hook that plugins can use to inject system messages into
# the LLM conversation after an intermediate agent response. Interceptors are
# called after tool execution and before the next LLM call (intermediate only).
#   interceptor(agent_id: str, content: str, messages: list) -> Optional[dict]
# Return None to pass, or {'inject': 'text'} / {'inject': [msg_dicts]} to inject.

_message_interceptors: list = []


def register_message_interceptor(fn: Callable) -> None:
    """Register a synchronous post-response message interceptor."""
    if fn not in _message_interceptors:
        _message_interceptors.append(fn)


def unregister_message_interceptor(fn: Callable) -> None:
    """Remove a previously registered message interceptor."""
    if fn in _message_interceptors:
        _message_interceptors.remove(fn)


def _accepts_session_id(fn: Callable) -> bool:
    """Return True if *fn* can take a ``session_id`` keyword argument.

    Lets hooks opt in to session scoping while legacy hooks that only know
    ``(agent_id, ...)`` keep working unchanged.
    """
    try:
        import inspect
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if 'session_id' in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _interceptor_id(fn: Callable) -> str:
    """Human-readable id for a registered interceptor (``module.function``)."""
    name = getattr(fn, '__name__', None) or repr(fn)
    module = getattr(fn, '__module__', '') or ''
    return f'{module}.{name}' if module else name


def run_message_interceptors(agent_id: str, content: str, messages: list,
                             session_id: Optional[str] = None,
                             with_sources: bool = False) -> list:
    """Run all registered interceptors. Returns a flat list of message dicts to inject.

    ``session_id`` is forwarded (as a keyword) to interceptors that accept it so
    they can scope their state to the session that is running the turn.

    ``with_sources`` switches the result to a list of ``(source_id, msg_dict)``
    pairs so the caller can attribute each injection to the interceptor that
    produced it (used to budget interceptor rejections per turn). ``source_id``
    is the interceptor's ``module.function`` name. It defaults to False, which
    keeps the historical return shape for every existing caller.
    """
    injections = []

    def _append(source_id, msg):
        if with_sources:
            injections.append((source_id, msg))
        else:
            injections.append(msg)

    for interceptor in list(_message_interceptors):
        try:
            if _accepts_session_id(interceptor):
                result = interceptor(agent_id, content, messages, session_id=session_id)
            else:
                result = interceptor(agent_id, content, messages)
            if not result:
                continue
            inject = result.get('inject')
            if not inject:
                continue
            _logger.debug("Interceptor injecting: %s", inject)
            source_id = _interceptor_id(interceptor)
            if isinstance(inject, str):
                _append(source_id, {"role": "user", "content": inject})
            elif isinstance(inject, list):
                for msg in inject:
                    _append(source_id, msg)
        except Exception:
            pass
    return injections


# ═══════════════════════════════════════════════════════════════════
# Turn Context Provider Registry
# ═══════════════════════════════════════════════════════════════════
# Plugins can supply tools + system messages that should be present at the start of
# each agent turn. Providers are called once per _run_tool_loop call.
#   provider(agent_id: str, session_id: str) -> Optional[dict]
# Return None to skip, or:
#   {"id": "x", "tools": [...tool_defs...], "system_md": "..."}

_turn_context_providers: list = []


def register_turn_context_provider(fn: Callable) -> None:
    """Register a turn context provider."""
    if fn not in _turn_context_providers:
        _turn_context_providers.append(fn)


def unregister_turn_context_provider(fn: Callable) -> None:
    """Remove a previously registered turn context provider."""
    if fn in _turn_context_providers:
        _turn_context_providers.remove(fn)


def get_turn_context(agent_id: str, session_id: str) -> list:
    """Run all registered turn context providers. Returns a list of context dicts."""
    results = []
    for provider in list(_turn_context_providers):
        try:
            ctx = provider(agent_id, session_id)
            if ctx:
                results.append(ctx)
        except Exception:
            pass
    return results


# ═══════════════════════════════════════════════════════════════════
# Builtin Tool Suppressor Registry
# ═══════════════════════════════════════════════════════════════════
# Plugins can register a suppressor that inspects a builtin/global tool and
# decides whether it should be hidden from a specific agent.
#   suppressor(agent_id: str, tool_name: str, builtin_tool_def: dict) -> bool
# Return True if the tool should be suppressed (hidden), False to keep it visible.

_builtin_suppressors: list = []


def register_builtin_suppressor(fn: Callable) -> None:
    """Register a builtin tool suppressor."""
    if fn not in _builtin_suppressors:
        _builtin_suppressors.append(fn)


def unregister_builtin_suppressor(fn: Callable) -> None:
    """Remove a previously registered builtin tool suppressor."""
    if fn in _builtin_suppressors:
        _builtin_suppressors.remove(fn)


def should_suppress_builtin(agent_id: str, tool_name: str, tool_def: dict) -> bool:
    """Return True if any suppressor votes to hide this builtin tool."""
    for suppressor in list(_builtin_suppressors):
        try:
            if suppressor(agent_id, tool_name, tool_def):
                return True
        except Exception:
            pass
    return False


# ══════════════════════════════════════════════════════════════════════════════
# Tool Suppressor Registry
# ══════════════════════════════════════════════════════════════════════════════
# A suppressor states a standing reason why a tool must not exist for an agent,
# as opposed to a tool guard, which blocks one individual call. Core consults it
# twice: while building the tool list (so the model never sees the tool) and
# immediately before the tool would run (so a list built earlier in the turn, or
# a prefetched one, cannot slip through).
#   suppressor(agent_id: str, tool_name: str) -> Optional[str]
# Return a short human-readable reason to hide the tool, or None to keep it.
# The first non-empty reason wins; a raising suppressor is logged and ignored so
# a broken optional hook never hides a working tool. The exception is a tool in
# _FAIL_CLOSED_TOOLS (ask_user): a crashed suppressor hides it, because a
# question nobody can answer blocks the run, whereas a hidden question only
# makes the agent decide for itself.

_tool_suppressors: list = []

_FAIL_CLOSED_TOOLS = frozenset({'ask_user'})
_FAIL_CLOSED_REASON = ('the interactive-question policy hook failed, so it is unknown '
                       'whether anyone can answer')


def register_tool_suppressor(fn: Callable) -> None:
    """Register a tool suppressor."""
    if fn not in _tool_suppressors:
        _tool_suppressors.append(fn)


def unregister_tool_suppressor(fn: Callable) -> None:
    """Remove a previously registered tool suppressor."""
    if fn in _tool_suppressors:
        _tool_suppressors.remove(fn)


def suppressed_tool_reason(agent_id: str, tool_name: str,
                           session_id: Optional[str] = None) -> Optional[str]:
    """Return the first reason a plugin gives for hiding *tool_name*.

    Suppressors run in registration order and the first non-empty reason wins,
    so a later plugin cannot widen access a safety-oriented plugin removed.
    ``session_id`` is forwarded to suppressors that accept it, so a standing
    reason can apply to one session of the agent without leaking to the rest.
    """
    for suppressor in list(_tool_suppressors):
        try:
            if _accepts_session_id(suppressor):
                reason = suppressor(agent_id, tool_name, session_id=session_id)
            else:
                reason = suppressor(agent_id, tool_name)
        except Exception:
            _logger.exception("Plugin tool suppressor failed for %s", tool_name)
            if tool_name in _FAIL_CLOSED_TOOLS:
                # A crashed suppressor cannot say whether nobody is watching, and
                # an unanswerable question card stalls the run indefinitely. Hide
                # the tool instead: the worst case is that the agent decides on
                # its own and keeps working.
                return _FAIL_CLOSED_REASON
            continue
        if reason:
            return str(reason)
    return None


# ═══════════════════════════════════════════════════════════════════
# State Handler Registry
# ═══════════════════════════════════════════════════════════════════
# Plugins (like the kanban board) register state handlers to intercept
# slash-command /state calls. The handler receives state transitions and
# can inspect or mutate the agent's workflow state.
#   handler(agent_id, session_id, agent_state, label, data) -> dict
# Return dict with at minimum: {success: bool, state: str, message: str}
# Optional fields: blocked_tools, allowed_tools, data (stored in the state slot).

_state_handlers: Dict[str, Callable] = {}  # namespace -> handler_fn


def register_state_handler(namespace: str, fn: Callable) -> None:
    """Register a state handler for a namespace. One handler per namespace."""
    _state_handlers[namespace] = fn


def unregister_state_handler(namespace: str) -> None:
    """Remove a state handler for a namespace."""
    _state_handlers.pop(namespace, None)


def _unload_plugin_state_handlers(plugin_id: str) -> None:
    """Remove all state handlers registered by a specific plugin.

    Reserved for future use when plugin hot-unload/reload is implemented.
    Identifies handlers by checking if their __module__ contains the plugin's package name.
    """
    prefix = f'plugin_pkg_{plugin_id}_'
    for ns in [ns for ns, fn in list(_state_handlers.items())
               if getattr(fn, '__module__', '').startswith(prefix)]:
        del _state_handlers[ns]


def dispatch_state(agent_id: str, session_id: str, agent_state,
                   label: str, data) -> dict:
    """Dispatch a state transition to the handler whose namespace matches the label prefix.

    Labels use 'namespace:action' format (e.g. 'kanban:pick'). Falls back to
    checking if any handler's namespace is a prefix of the label.
    Returns an error dict if no handler claims the label.
    """
    # Try exact namespace match first (label starts with "namespace:")
    for namespace, handler in list(_state_handlers.items()):
        if label == namespace or label.startswith(namespace + ':'):
            try:
                result = handler(agent_id, session_id, agent_state, label, data)
                if result is not None:
                    result['namespace'] = namespace
                    return result
            except Exception as e:
                return {"error": f"State handler error ({namespace}): {e}",
                        "namespace": namespace}
    return {
        "error": f"No state handler registered for label '{label}'. "
        f"Registered namespaces: {list(_state_handlers.keys())}. "
        "Call `use_skill({id: \"kanban\"})` for more detail."
    }


def get_state_summary(agent_state) -> dict:
    """Return a summary of all current state slots from the agent state."""
    if agent_state is None or not hasattr(agent_state, 'states'):
        return {"states": {}}
    return {
        "states": agent_state.states,
        "registered_namespaces": list(_state_handlers.keys()),
    }
