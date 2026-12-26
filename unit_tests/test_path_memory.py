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
    assert extract_dirs('bash', {'script': script}, '/ws/p') == {'/a/b', '/a/c'}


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

def test_scratch_scope_and_virtual_paths():
    from backend.tools._workspace import scratch_dir

    own = scratch_dir('alpha')
    for path in (own, own + '/assets', '/_self/skills/sample_tool'):
        assert extract_dirs('read_file', {'file_path': path + '/item.txt'},
                            '/project', 'alpha') == {path}
    for path in (scratch_dir('beta'), own + '-other', own + '/../private',
                 '//tmp/other', '/_self/skills/../kb', '/_self/skills-extra',
                 '/_self/config', '/dev', '/sys/kernel', '/proc/self', '/a\nb'):
        assert not extract_dirs('tree', {'path': path}, '/project', 'alpha')


def test_bash_sequential_scratch_and_heredocs():
    from backend.tools._workspace import scratch_dir

    root = scratch_dir('alpha')
    script = """
cd "$SCRATCH" && cd 'demo app'
cat <<'END' > job.sh
cd /not-executed
END
# cd /ignored
echo "prefix; cd /also-ignored"
(cd child && echo done)
cd ../assets || exit 1
cat <<-STOP
\tcd /not-real
\tSTOP
cd -- "${SCRATCH}/reports"
"""
    assert extract_dirs('bash', {'script': script}, '/project', 'alpha') == {
        root, root + '/demo app', root + '/demo app/child',
        root + '/assets', root + '/reports'}


@pytest.mark.parametrize('script', [
    'cd "$UNSET"; cd child',
    "cd '$SCRATCH/data'",
    'cd "${UNKNOWN}/data"',
    'cd "$(pwd)/data"',
    'SCRATCH=/another; cd $SCRATCH',
    'cd /tmp/private; cd child',
    'cd ../*',
])
def test_bash_does_not_guess_paths(script):
    assert not extract_dirs('bash', {'script': script}, '/project', 'alpha')


def test_executor_cwd_and_memory_block(agent_id, monkeypatch):
    event = {'agent_id': agent_id, 'session_id': 'synthetic', 'tool_name': 'bash',
             'bash_cwd': '/execution', 'tool_args': {'script': 'cd results'}}
    monkeypatch.setattr('backend.ephemeral_sessions.is_memory_blocked', lambda _: True)
    on_tool_executed(event)
    assert not db.get_frequent_dirs(agent_id)
    monkeypatch.setattr('backend.ephemeral_sessions.is_memory_blocked', lambda _: False)
    on_tool_executed(event)
    assert [r['path'] for r in db.get_frequent_dirs(agent_id)] == ['/execution/results']


def test_expiry_and_reuse(agent_id):
    from backend.tools._workspace import scratch_dir

    root = scratch_dir(agent_id)
    _emit_via_bus(agent_id, 'bash', {'script': 'cd "$SCRATCH" && cd cache'})
    _emit_via_bus(agent_id, 'read_file', {'file_path': '/_self/skills/sample_tool/guide.md'})
    assert len(db.get_frequent_dirs(agent_id)) == 3
    chat = db._chat_db(agent_id)
    with chat._connect() as conn:
        conn.execute("UPDATE frequent_dirs SET last_used = datetime('now', '-25 hours')")
        conn.commit()
    assert [r['path'] for r in db.get_frequent_dirs(agent_id)] == ['/_self/skills/sample_tool']
    assert not db.get_frequent_dirs(agent_id, 'cache')
    db.touch_dirs(agent_id, [root])
    assert db.get_frequent_dirs(agent_id, root)[0]['hits'] == 1
    with chat._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM frequent_dirs").fetchone()[0] == 2


def test_progressive_search_and_hints(agent_id):
    _, recall = _builtin_recall_factory({'id': agent_id})

    def search(query):
        return recall({'mode': 'paths', 'query': query})

    assert search('elsewhere')['match_type'] == 'empty'
    db.touch_dirs(agent_id, ['/project/orange', '/project/orange_kit',
                             '/project/orange-kit/archive', '/project/other'])
    for _ in range(3):
        db.touch_dirs(agent_id, ['/project/orange-kit/archive', '/project/other'])
    assert search('  ')['match_type'] == 'frequent'
    literal = search(' ORANGE ')
    assert literal['match_type'] == 'substring'
    assert literal['frequent_dirs'][0]['path'] == '/project/orange'
    assert len(search('orange_kit')['frequent_dirs']) == 1
    result = search('orange kit directory')
    assert result['match_type'] == 'tokens'
    assert [r['path'] for r in result['frequent_dirs']] == [
        '/project/orange_kit', '/project/orange-kit/archive', '/project/orange']
    for query in ('%', 'unrelated', 'paths'):
        miss = search(query)
        assert miss['match_type'] == 'no_match'
        assert not miss['frequent_dirs']
        assert miss['suggested_dirs'] == search('')['frequent_dirs']
        assert 'empty query' in miss['hint']


def test_search_before_limit_and_isolation(agent_id):
    db.touch_dirs(agent_id, [f'/project/item{i}' for i in range(20)])
    db.touch_dirs(agent_id, ['/z/rare_entry'])
    assert db.get_frequent_dirs(agent_id, 'rare entry', limit=1)[0]['path'] == '/z/rare_entry'
    _, recall = _builtin_recall_factory({'id': agent_id})
    assert len(recall({'mode': 'paths', 'query': 'absent'})['suggested_dirs']) == 5
    assert not db.get_frequent_dirs(agent_id + '_other')


def test_bash_tool_supplies_executor_directory(monkeypatch):
    from backend.tools import bash
    from backend.workplaces.backends.local_workplace import LocalWorkplaceBackend

    backend = LocalWorkplaceBackend({'workspace_path': '/synthetic/work'})
    monkeypatch.setattr(backend, 'run_bash', lambda *args: {'exit_code': 0, 'stdout': ''})
    monkeypatch.setattr(bash.registry, 'get_backend', lambda *args: backend)
    monkeypatch.setattr(bash, 'should_skip_safety', lambda _: True)
    result = bash.execute({'session_id': 'synthetic'}, {'script': 'cd assets'})
    assert result['_bash_cwd'] == '/synthetic/work'


def test_recent_directories_win_ties(agent_id):
    from backend.tools._workspace import scratch_dir

    root = scratch_dir(agent_id)
    db.touch_dirs(agent_id, [root + '/recent', root + '/older'])
    with db._chat_db(agent_id)._connect() as conn:
        conn.execute("UPDATE frequent_dirs SET last_used = datetime('now', '-23 hours') "
                     "WHERE path = ?", (root + '/older',))
    for query in ('', 'scratchpad', 'scratchpad directory'):
        assert [r['path'] for r in db.get_frequent_dirs(agent_id, query)] == [
            root + '/recent', root + '/older']


def test_unknown_shell_context_is_skipped():
    for script in ('cd "unfinished\ncd /literal', 'cat <<END\ncd /literal',
                   'cd "$SCRATCH/other"'):
        args = {'script': script, 'env': {'SCRATCH': '/custom'}}
        assert not extract_dirs('bash', args, '/project', 'alpha')
