"""Tests for the CMP compactor (deterministic card finalization — card prose
upkeep moved to the per-turn single-pass op, see test_cmp_detector)."""

from backend.agent_runtime.cmp import store
from backend.agent_runtime.cmp.compactor import finalize_active_card
from backend.agent_state import AgentState


class FakeChatlog:
    def __init__(self, entries):
        self.entries = sorted(entries, key=lambda e: e['ts'])

    def get_entries_between_ts(self, after_ts, up_to_ts):
        return [e for e in self.entries if after_ts < e['ts'] <= up_to_ts]

    def get_entries_after_ts(self, after_ts):
        return [e for e in self.entries if e['ts'] > after_ts]


ENTRIES = [
    {'type': 'user', 'ts': 1100, 'content': 'build a company profile site for client A'},
    {'type': 'final', 'ts': 1200, 'content': 'Site scaffolded with SvelteKit; deploy failed.'},
]

def _ms(title='client A site'):
    ms = AgentState(mode='execute')
    ms.cmp = store.new_cmp(ms, title=title, now_ts=1000)
    return ms


# ── finalize_active_card (deterministic, no LLM) ─────────────────────────────

def test_finalize_fills_outcome_gap():
    ms = _ms()
    finalize_active_card(FakeChatlog(ENTRIES), ms.cmp, ms)
    p1 = ms.cmp['paths']['A1']
    assert 'deploy failed' in p1['outcome'].lower()      # last final reply
    assert p1['card_stale'] is False


def test_finalize_never_renames_the_node():
    """Regression for the live map bug: finalization used to overwrite the
    path's title/action with LLM card output, renaming established map nodes
    and their edge labels. Node identity is immutable after creation."""
    ms = _ms()
    p1 = ms.cmp['paths']['A1']
    p1['action'] = 'build site'
    finalize_active_card(FakeChatlog(ENTRIES), ms.cmp, ms)
    assert p1['title'] == 'client A site'
    assert p1['action'] == 'build site'


def test_finalize_preserves_incremental_card_content():
    """Facts/outcome accumulated by the per-turn delta op survive
    finalization — nothing is replaced."""
    ms = _ms()
    p1 = ms.cmp['paths']['A1']
    store.apply_card_delta(p1, {'outcome': 'homepage reviewed by user',
                                'new_facts': ['user wants dark theme']})
    finalize_active_card(FakeChatlog(ENTRIES), ms.cmp, ms)
    assert 'user wants dark theme' in p1['key_facts']
    assert p1['outcome'] == 'homepage reviewed by user'  # not overwritten


def test_finalize_skips_when_card_fresh():
    ms = _ms()
    p1 = ms.cmp['paths']['A1']
    p1['card_stale'] = False
    finalize_active_card(FakeChatlog(ENTRIES), ms.cmp, ms)
    assert p1['key_facts'] == [] and p1['outcome'] == ''


def test_finalize_never_raises():
    class ExplodingChatlog:
        def get_entries_between_ts(self, a, b):
            raise RuntimeError('boom')

        def get_entries_after_ts(self, a):
            raise RuntimeError('boom')

    ms = _ms()
    finalize_active_card(ExplodingChatlog(), ms.cmp, ms)  # must not raise
    assert ms.cmp['paths']['A1']['card_stale'] is False


# ── token estimates ──────────────────────────────────────────────────────────

def test_path_and_card_token_estimates():
    from backend.agent_runtime.cmp.compactor import (
        card_token_estimate, path_token_estimate)

    entries = [
        {'type': 'user', 'ts': 1100, 'content': 'buatkan laporan invoice ' * 40},
        {'type': 'tool_call', 'ts': 1200, 'function': 'bash',
         'params': {'script': 'ls -la ' * 30}},
        {'type': 'tool_output', 'ts': 1300, 'content': 'X' * 4000},
        {'type': 'final', 'ts': 1400, 'content': 'laporan selesai'},
    ]
    path = {'id': 'A1', 'segments': [[1000, None]],
            'title': 'Laporan invoice', 'goal': 'buat laporan',
            'outcome': 'selesai', 'key_facts': ['fakta a', 'fakta b'],
            'artifacts': ['/out/report.pdf']}

    transcript_tokens = path_token_estimate(FakeChatlog(entries), path)
    card_tokens = card_token_estimate(path)

    # transcript (tool dumps + prose) dwarfs the compact card
    assert transcript_tokens > 500
    assert 0 < card_tokens < 100
    assert transcript_tokens > card_tokens * 5

    # empty path → 0, never raises
    assert path_token_estimate(FakeChatlog([]), {'id': 'x', 'segments': []}) == 0
    assert card_token_estimate({'id': 'x'}) == 0


def test_path_llm_token_estimate_reflects_compacted_view():
    """Actual (llm view) must sit far below the raw estimate when a path
    carries an oversized tool output: reconstruction compacts what the raw
    chatlog stores in full."""
    from backend.agent_runtime.cmp.compactor import (path_llm_token_estimate,
                                                     path_token_estimate)
    from models.chatlog import chatlog_manager
    log = chatlog_manager.get('cmp_compactor_est_agent', 'sess-est')
    log.append({'type': 'user', 'ts': 1100, 'content': 'jalankan explorer',
                'session_id': 's'})
    log.append({'type': 'tool_call', 'ts': 1200, 'function': 'Explore',
                'params': {'query': 'x'}, 'id': 'c1', 'session_id': 's'})
    log.append({'type': 'tool_output', 'ts': 1300, 'session_id': 's',
                'content': 'hasil scan: baris temuan panjang\n' * 8000,
                'tool_call_id': 'c1', 'function': 'Explore'})
    log.append({'type': 'final', 'ts': 1400, 'content': 'selesai',
                'session_id': 's'})
    path = {'id': 'A1', 'segments': [[1000, None]]}
    raw = path_token_estimate(log, path)
    actual = path_llm_token_estimate(log, path)
    assert 0 < actual < raw / 5      # the compaction gap is visible
    # a chatlog without segment support degrades to 0, never raises
    assert path_llm_token_estimate(FakeChatlog([]), path) == 0


def test_path_token_estimates_never_blocks_the_request():
    """The state poll must answer immediately; estimates arrive from the worker.

    A cold key used to scan the whole chatlog inline — on a long session that is
    seconds per path, times every path in the map, inside the request that the
    Session State panel polls.
    """
    import time
    from backend.agent_runtime.cmp import compactor
    from models.chatlog import chatlog_manager

    log = chatlog_manager.get('cmp_est_async_agent', 'sess-async')
    log.append({'type': 'user', 'ts': 100, 'content': 'halo ' * 50,
                'session_id': 'sess-async'})
    log.append({'type': 'final', 'ts': 200, 'content': 'selesai',
                'session_id': 'sess-async'})
    path = {'id': 'A1', 'segments': [[0, None]]}

    started = time.monotonic()
    first = compactor.path_token_estimates(log, path)
    assert time.monotonic() - started < 1.0
    assert first == (0, 0)          # cold: badge shows 0, scan is queued

    value = first
    for _ in range(200):
        value = compactor.path_token_estimates(log, path)
        if value != (0, 0):
            break
        time.sleep(0.02)
    assert value == compactor.path_token_estimates(log, path)
    raw, llm = value
    assert raw > 0 and llm > 0
    assert raw >= llm


def test_cached_tokens_memoizes_by_content():
    from backend.agent_runtime.cmp.compactor import _cached_tokens
    assert _cached_tokens('') == 0
    a = _cached_tokens('lorem ipsum dolor sit amet')
    assert a > 0
    assert _cached_tokens('lorem ipsum dolor sit amet') == a
    assert _cached_tokens('lorem ipsum dolor sit amet!') != a


# ── memoized token estimates (/chat/state re-asks them on every poll) ───────

class CountingChatlog(FakeChatlog):
    """FakeChatlog backed by a real file so the cache can stat it."""

    def __init__(self, entries, path):
        super().__init__(entries)
        self._path = str(path)
        self.reads = 0
        self.touch()

    def touch(self):
        with open(self._path, 'a') as f:
            f.write('x\n')

    def get_entries_between_ts(self, after_ts, up_to_ts):
        self.reads += 1
        return super().get_entries_between_ts(after_ts, up_to_ts)

    def get_entries_after_ts(self, after_ts):
        self.reads += 1
        return super().get_entries_after_ts(after_ts)


def _clear_estimate_cache():
    from backend.agent_runtime.cmp import compactor
    compactor._ESTIMATE_CACHE.clear()


def test_closed_segment_estimate_is_not_recomputed(tmp_path):
    from backend.agent_runtime.cmp.compactor import path_token_estimate
    _clear_estimate_cache()
    log = CountingChatlog(ENTRIES, tmp_path / 'closed.jsonl')
    path = {'id': 'A1', 'segments': [[1000, 1200]]}

    first = path_token_estimate(log, path)
    log.touch()                      # chatlog grows elsewhere (append-only)
    second = path_token_estimate(log, path)

    assert first > 0 and second == first
    assert log.reads == 1


def test_open_segment_estimate_refreshes_when_chatlog_grows(tmp_path):
    from backend.agent_runtime.cmp.compactor import path_token_estimate
    _clear_estimate_cache()
    log = CountingChatlog(ENTRIES, tmp_path / 'open.jsonl')
    path = {'id': 'A1', 'segments': [[1000, None]]}

    before = path_token_estimate(log, path)
    assert path_token_estimate(log, path) == before
    assert log.reads == 1            # unchanged file -> served from cache

    log.entries.append({'type': 'user', 'ts': 1300, 'content': 'now add a contact form ' * 20})
    log.touch()
    assert path_token_estimate(log, path) > before
    assert log.reads == 2


def test_estimate_cache_drops_entry_when_chatlog_shrinks(tmp_path):
    from backend.agent_runtime.cmp.compactor import path_token_estimate
    _clear_estimate_cache()
    log = CountingChatlog(ENTRIES, tmp_path / 'shrink.jsonl')
    path = {'id': 'A1', 'segments': [[1000, 1200]]}
    path_token_estimate(log, path)

    open(log._path, 'w').close()     # ChatLog.clear() truncates the file
    path_token_estimate(log, path)

    assert log.reads == 2
