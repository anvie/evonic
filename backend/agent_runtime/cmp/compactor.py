"""
CMP compactor — interface-preserving path cards, deterministic layer.

Card prose is maintained incrementally by the per-turn single-pass op
(detector envelope → store.apply_card_delta), so suspension no longer needs
an LLM summarization call. What remains here is only deterministic:
mechanically filling gaps from the transcript, and token estimates. Node identity is immutable — finalization
never touches a path's title/action (renaming established map nodes was a
live bug of the LLM-card era).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from typing import Dict, Tuple

_logger = logging.getLogger(__name__)

# ── Per-text token cache ────────────────────────────────────────────────────
# A path estimate re-encodes the same entries on every rescan, and a session's
# paths overlap heavily, so the same text is encoded dozens of times per pass.
# tiktoken is the only expensive part, so memoize it per string content: an
# append-only chatlog then only pays for the entries it grew by.
_TOK_CACHE_MAX = 100_000
_tok_cache: Dict[Tuple[int, int], int] = {}
_tok_lock = threading.Lock()


def _cached_tokens(text: str) -> int:
    '''``estimate_tokens`` memoized by content (length + per-process hash).'''
    if not text:
        return 0
    key = (len(text), hash(text))
    with _tok_lock:
        hit = _tok_cache.get(key)
    if hit is not None:
        return hit
    from backend.llm_usage_events import estimate_tokens
    value = estimate_tokens(text)
    with _tok_lock:
        if len(_tok_cache) >= _TOK_CACHE_MAX:
            _tok_cache.clear()
        _tok_cache[key] = value
    return value


# (chatlog file, kind, segments) -> (file size, file mtime_ns, estimate).
# The Session State panel asks for every path's estimates on each poll, and
# each one rescans the chatlog and tokenizes it — seconds on a long session.
_ESTIMATE_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_ESTIMATE_CACHE_MAX = 512
_estimate_lock = threading.Lock()


def _memoized_estimate(kind: str, chatlog, path: dict, compute):
    """Return ``compute()``, reusing a prior result while it is still valid.

    The chatlog is append-only, so a path whose segments are all closed only
    contains old entries and stays valid as long as the file has not shrunk
    (``ChatLog.clear`` truncates it). An open segment reaches the end of the
    file, so it is valid only while the file is byte-for-byte unchanged in
    size and mtime. Chatlogs without a backing file are never cached.
    """
    log_path = getattr(chatlog, '_path', None)
    segments = path.get('segments') or []
    try:
        st = os.stat(log_path) if log_path else None
    except OSError:
        st = None
    if st is None:
        return compute()

    has_open = any(end is None for _, end in segments)
    key = (log_path, kind, tuple(tuple(seg) for seg in segments))
    with _estimate_lock:
        hit = _ESTIMATE_CACHE.get(key)
        if hit is not None:
            size, mtime_ns, value = hit
            if (size == st.st_size and mtime_ns == st.st_mtime_ns) if has_open \
                    else st.st_size >= size:
                _ESTIMATE_CACHE.move_to_end(key)
                return value
    # stat() came first: a write during compute() leaves a stale stamp, which
    # the next call sees as a change and recomputes.
    value = compute()
    with _estimate_lock:
        _ESTIMATE_CACHE[key] = (st.st_size, st.st_mtime_ns, value)
        _ESTIMATE_CACHE.move_to_end(key)
        while len(_ESTIMATE_CACHE) > _ESTIMATE_CACHE_MAX:
            _ESTIMATE_CACHE.popitem(last=False)
    return value


def collect_path_entries(chatlog, path: dict) -> list:
    """All chatlog entries belonging to the path's segments (ts ranges)."""
    entries = []
    for start, end in path.get('segments') or []:
        try:
            if end is None:
                entries.extend(chatlog.get_entries_after_ts(start))
            else:
                entries.extend(chatlog.get_entries_between_ts(start, end))
        except Exception:
            _logger.exception("CMP: failed reading chatlog segment [%s, %s]",
                              start, end)
    return entries


def path_token_estimate(chatlog, path: dict) -> int:
    """Estimated token size of a path's transcript (its chatlog segments) —
    what it costs / would cost in the context window. Best-effort, 0 on
    failure."""
    def compute():
        total = 0
        for entry in collect_path_entries(chatlog, path):
            total += _cached_tokens(str(entry.get('content') or ''))
            params = entry.get('params')
            if params:
                total += _cached_tokens(json.dumps(params, default=str))
        return total

    try:
        return _memoized_estimate('raw', chatlog, path, compute)
    except Exception:
        _logger.warning("CMP path token estimate failed", exc_info=True)
        return 0


def path_llm_token_estimate(chatlog, path: dict) -> int:
    """Token size of the path's transcript AS THE LLM ACTUALLY SEES IT —
    segment-scoped reconstruction with the same tool-output compaction and
    closed-segment tail trimming the assembler applies. The gap between this
    and path_token_estimate (the raw transcript) is what compaction saves.
    Best-effort, 0 on failure."""
    def compute():
        total = 0
        for msg in chatlog.get_entries_for_llm_segments(
                path.get('segments') or []):
            total += _cached_tokens(str(msg.get('content') or ''))
            for tc in msg.get('tool_calls') or []:
                total += _cached_tokens(
                    str((tc.get('function') or {}).get('arguments') or ''))
        return total

    try:
        return _memoized_estimate('llm', chatlog, path, compute)
    except Exception:
        _logger.warning("CMP path LLM token estimate failed", exc_info=True)
        return 0


# ── Poll layer (non-blocking /chat/state) ──────────────────────────────────────────────────────
# The Session State panel polls its state endpoint, and every poll re-estimated
# each path of the map by reading the session's chatlog twice (raw transcript
# plus the LLM-visible view). On a long session that is tens of MB of JSON and
# millions of tokens through tiktoken per poll, per open panel: it pinned a core
# and starved the GIL until even /api/health needed seconds to answer a query
# that costs 2ms.
#
# The numbers only feed a badge, so they are served from cache and refreshed in
# the background. Three rules keep the cost bounded:
#   * a value computed for an unchanged chatlog (same mtime/size) never expires;
#   * a chatlog that keeps growing is rescanned at most once per TTL;
#   * only one scan per key runs at a time — overlapping polls reuse the last
#     value instead of piling up full-file reads (that herd was the CPU burn).
_POLL_TTL_SECONDS = 15.0
_POLL_CACHE_MAX = 512
# key -> (computed_at, signature, (raw_tokens, llm_tokens))
_poll_cache: Dict[Tuple[str, str, str], Tuple[float, tuple, Tuple[int, int]]] = {}
_estimate_pending = set()
_estimate_queued = set()
_estimate_queue: deque = deque()
_worker_thread = None
_worker_lock = threading.Lock()
_estimate_wake = threading.Event()
_poll_lock = threading.Lock()


def _estimate_key(chatlog, path: dict) -> Tuple[str, str, str]:
    return (str(getattr(chatlog, '_path', '') or id(chatlog)),
            str(path.get('id')),
            json.dumps(path.get('segments') or [], default=str))


def _chatlog_signature(chatlog):
    '''Cheap fingerprint of the log: it only changes when the file does.'''
    try:
        st = os.stat(getattr(chatlog, '_path', ''))
    except (OSError, TypeError, ValueError):
        return None
    return (st.st_mtime_ns, st.st_size)


def _compute_estimates(key, chatlog, path, signature) -> Tuple[int, int]:
    try:
        value = (path_token_estimate(chatlog, path),
                 path_llm_token_estimate(chatlog, path))
        with _poll_lock:
            if len(_poll_cache) >= _POLL_CACHE_MAX:
                for stale in [k for k, (ts, _sig, _v) in _poll_cache.items()
                              if time.monotonic() - ts >= _POLL_TTL_SECONDS]:
                    _poll_cache.pop(stale, None)
                if len(_poll_cache) >= _POLL_CACHE_MAX:
                    _poll_cache.clear()
            _poll_cache[key] = (time.monotonic(), signature, value)
        return value
    except Exception:
        _logger.warning('CMP token estimate failed', exc_info=True)
        return (0, 0)
    finally:
        with _poll_lock:
            _estimate_pending.discard(key)


def path_token_estimates(chatlog, path: dict) -> Tuple[int, int]:
    '''``(raw transcript, LLM-visible)`` token estimates for one path.

    Never blocks: returns the last known value (or ``(0, 0)`` the first time) and
    queues a rescan. Only one rescan runs at a time, so overlapping polls reuse
    the cached value instead of stacking full-log reads.
    '''
    key = _estimate_key(chatlog, path)
    signature = _chatlog_signature(chatlog)
    with _poll_lock:
        cached = _poll_cache.get(key)
        if cached is not None:
            computed_at, cached_sig, value = cached
            unchanged = cached_sig is not None and cached_sig == signature
            if unchanged or time.monotonic() - computed_at < _POLL_TTL_SECONDS:
                return value
            stale = value
        else:
            stale = None
    _queue_refresh(key, chatlog, path, signature)
    return stale if stale is not None else (0, 0)


def _queue_refresh(key, chatlog, path, signature) -> None:
    global _worker_thread
    with _poll_lock:
        if key in _estimate_pending or key in _estimate_queued:
            return
        _estimate_queued.add(key)
        _estimate_queue.append((key, chatlog, path, signature))
    _estimate_wake.set()
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_thread = threading.Thread(target=_estimate_worker,
                                          name='cmp-token-estimates', daemon=True)
        _worker_thread.start()


def _estimate_worker() -> None:
    '''One scan at a time: a herd of poll threads was what pinned the core.'''
    while True:
        _estimate_wake.wait()
        with _poll_lock:
            if not _estimate_queue:
                _estimate_wake.clear()
                continue
            key, chatlog, path, signature = _estimate_queue.popleft()
            _estimate_queued.discard(key)
            if key in _estimate_pending:
                continue
            _estimate_pending.add(key)
        _compute_estimates(key, chatlog, path, signature)


def card_token_estimate(path: dict) -> int:
    """Estimated token size of a path's IPPC card — the compact structured
    summary that stays in the context window when the path is offloaded."""
    try:
        from backend.llm_usage_events import estimate_tokens
        parts = [path.get('title'), path.get('goal'), path.get('outcome')]
        parts.extend(path.get('key_facts') or [])
        parts.extend(path.get('artifacts') or [])
        return estimate_tokens('\n'.join(str(p) for p in parts if p))
    except Exception:
        return 0


def finalize_active_card(chatlog, cmp: dict, ms) -> None:
    """Deterministic finalization of the ACTIVE path's card before it is
    suspended (switch/branch). Card prose is kept fresh by the per-turn op;
    this only mechanically fills an empty outcome from the transcript. Never touches title/action (node identity is immutable
    after creation). Never raises."""
    try:
        from backend.agent_runtime.cmp.store import OUTCOME_MAX
        path = cmp['paths'][cmp['active_id']]
        if not path.get('card_stale', True):
            return
        if not path.get('outcome'):
            entries = collect_path_entries(chatlog, path)
            last_final = next((e.get('content', '') for e in reversed(entries)
                               if e.get('type') in ('final', 'intermediate')), '')
            path['outcome'] = str(last_final)[:OUTCOME_MAX]
        path['card_stale'] = False
    except Exception:
        _logger.exception("CMP finalize_active_card failed — switch proceeds")
