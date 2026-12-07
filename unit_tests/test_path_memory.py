"""Directories an agent's tools touch are recorded and recallable via mode='paths'.

The write path is exercised through a real EventStream (emit -> thread pool ->
listener) with the flat payload shape that backend/agent_runtime/llm_loop.py
actually sends, so a regression like #1033 (listener reading a nonexistent
'payload' envelope) fails here.
"""

import os
import sys
import threading
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.db import db
from backend.agent_runtime.path_memory import extract_dirs, on_tool_executed
from backend.event_stream import EventStream
from backend.tools.registry import _builtin_recall_factory


@pytest.fixture
def agent_id(tmp_path):
    aid = f"test_agent_{uuid.uuid4().hex[:8]}"
    original_path = db.db_path
    db.db_path = str(tmp_path / f"{aid}_db.sqlite")
    db._tls.conn = None
    db._init_tables()
    db.create_agent({'id': aid, 'name': 'Test Agent', 'system_prompt': 'test',
                     'workspace': '/work/proj'})
    yield aid
    db._tls.conn = None
    db.db_path = original_path


def _emit_via_bus(aid, tool, args, has_error=False):
    """Emit a flat tool_executed event through a real EventStream and wait.

    Listeners run on the bus's ThreadPoolExecutor, so we wrap the handler with
    a threading.Event to make the assertion deterministic instead of polling.
    """
    bus = EventStream()
    done = threading.Event()

    def _cb(data):
        try:
            on_tool_executed(data)
        finally:
            done.set()

    bus.on('tool_executed', _cb)
    # Flat shape — exactly what event_stream.emit() delivers (plus _seq/_event).
    bus.emit('tool_executed', {'agent_id': aid, 'session_id': 's1',
                               'tool_name': tool, 'tool_args': args,
                               'has_error': has_error})
    assert done.wait(timeout=5), 'path_memory listener never ran'


def test_extract_file_tools():
    assert extract_dirs('read_file', {'file_path': '/a/b/c.py'}, '/ws') == {'/a/b'}
    assert extract_dirs('write_file', {'file_path': 'src/x.py'}, '/ws') == {'/ws/src'}
    assert extract_dirs('patch', {'file_path': 'x.py'}, '/ws') == {'/ws'}


def test_extract_dir_tools():
    assert extract_dirs('tree', {'path': '/a/b/'}, '/ws') == {'/a/b'}
    assert extract_dirs('stats', {'path': 'sub'}, '/ws') == {'/ws/sub'}


def test_extract_bash_cd():
    script = 'cd "/a/b" && make; cd ../c\ncd $HOME; cd ~/x; cd -'
    assert extract_dirs('bash', {'script': script}, '/ws/p') == {'/a/b', '/ws/c'}


def test_extract_skips_noise():
    for p in ('/tmp/x/f.py', '/_self/kb/f.md', '/f.py', '/proc/1/f'):
        assert extract_dirs('read_file', {'file_path': p}, '/ws') == set()
    assert extract_dirs('grep', {'path': '/a'}, '/ws') == set()


def test_touch_and_rank(agent_id):
    db.touch_dirs(agent_id, ['/a'])
    db.touch_dirs(agent_id, ['/a', '/b'])
    rows = db.get_frequent_dirs(agent_id)
    assert [(r['path'], r['hits']) for r in rows] == [('/a', 2), ('/b', 1)]
    assert [r['path'] for r in db.get_frequent_dirs(agent_id, 'b')] == ['/b']


def test_listener_records_and_ignores_errors(agent_id):
    _emit_via_bus(agent_id, 'read_file', {'file_path': 'src/a.py'}, has_error=True)
    assert db.get_frequent_dirs(agent_id) == []
    _emit_via_bus(agent_id, 'read_file', {'file_path': 'src/a.py'})
    assert [r['path'] for r in db.get_frequent_dirs(agent_id)] == ['/work/proj/src']


def test_legacy_envelope_shape_still_works(agent_id):
    """Backward compat: callers that wrap data in {'payload': {...}} still work."""
    on_tool_executed({'payload': {'agent_id': agent_id, 'session_id': 's1',
                                  'tool_name': 'read_file',
                                  'tool_args': {'file_path': 'src/a.py'}}})
    assert [r['path'] for r in db.get_frequent_dirs(agent_id)] == ['/work/proj/src']


def test_event_bus_emit_writes_frequent_dirs_and_recall(agent_id):
    """Regression #1033: a flat emit through the event bus must record dirs and
    recall(mode='paths') must return them."""
    _emit_via_bus(agent_id, 'write_file', {'file_path': 'deep/nested/x.py'})
    assert [r['path'] for r in db.get_frequent_dirs(agent_id)] == ['/work/proj/deep/nested']

    _, executor = _builtin_recall_factory({'id': agent_id})
    out = executor({'query': '', 'mode': 'paths'})
    assert [r['path'] for r in out['frequent_dirs']] == ['/work/proj/deep/nested']


def test_recall_paths(agent_id):
    _, executor = _builtin_recall_factory({'id': agent_id})
    assert executor({'query': '', 'mode': 'paths'})['frequent_dirs'] == []
    db.touch_dirs(agent_id, ['/work/proj'])
    out = executor({'query': 'proj', 'mode': 'paths'})
    assert [r['path'] for r in out['frequent_dirs']] == ['/work/proj']


def test_production_wiring_registered():
    """backend.agent_runtime must register the listener on the global bus;
    without it the feature is silently dead regardless of handler correctness."""
    import backend.agent_runtime  # noqa: F401  (import registers listeners)
    from backend.event_stream import event_stream
    assert on_tool_executed in event_stream._listeners.get('tool_executed', [])