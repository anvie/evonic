'''Regression: /clear must drop the parsed-entry index of a session chatlog.

Live incident (session pbnu_sen-c572451f): after ``/clear`` the log was written
again and the very first new entry already exceeded the old index offset \u2014 the
user message embedded a 199 KB base64 image attachment. The index self-heal only
fires when the file becomes *smaller* than the old offset, so the rewrite was
missed: ``_indexed_entries`` kept the pre-clear entries and parsed the new bytes
from a mid-line offset. ``get_last_entry(types={'user'})`` then returned the
cleared message, and the runtime fed that stale text to the CMP detector and to
the LLM prompt instead of the question the user had just asked.
'''

import json

from models.chatlog import chatlog_manager

_USER_TYPES = frozenset({'user'})
_OLD = 'permintaan lama: berikan akses IAM'
_NEW = 'kenapa data organisasi kosong di production'


def _log(tag):
    return chatlog_manager.get('chatlog_clear_idx_agent', f'chatlog_clear_idx-{tag}')


def test_clear_then_large_entry_does_not_resurface_cleared_user_message():
    log = _log('primary')
    log.append({'type': 'user', 'content': _OLD})
    log.append({'type': 'final', 'content': 'grant approved'})
    # Warm the index the way a turn start does.
    assert log.get_last_entry(types=_USER_TYPES)['content'] == _OLD

    log.clear()
    log.append({'type': 'user', 'content': _NEW,
                'metadata': {'image_url': 'data:image/png;base64,' + 'A' * 200_000}})

    assert log.get_last_entry(types=_USER_TYPES)['content'] == _NEW
    trail = json.dumps(log.get_entries_for_llm())
    assert _NEW in trail
    assert _OLD not in trail


def test_rewrite_larger_than_old_offset_resets_the_index():
    log = _log('rewrite')
    log.append({'type': 'user', 'content': _OLD})
    assert log.get_last_entry(types=_USER_TYPES)['content'] == _OLD

    # Rewritten in place (larger, different content) without going through
    # clear() \u2014 e.g. a restore or an external writer.
    with open(log._path, 'w', encoding='utf-8') as f:
        f.write(json.dumps({'type': 'user', 'content': _NEW, 'ts': 1,
                            'pad': 'x' * 500}) + '\n')

    assert log.get_last_entry(types=_USER_TYPES)['content'] == _NEW


def test_incremental_append_still_extends_the_index_in_place():
    log = _log('incremental')
    log.append({'type': 'user', 'content': 'satu'})
    first = log._indexed_entries()
    assert len(first) == 1
    offset = log._idx_offset

    log.append({'type': 'final', 'content': 'dua'})
    second = log._indexed_entries()

    assert second is first          # extended, not re-parsed from scratch
    assert len(second) == 2
    assert log._idx_offset > offset
