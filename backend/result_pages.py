"""Model-only tool projections. One bounded store per run_tool_loop, never global."""
from __future__ import annotations

import json
import re
import secrets
import sys

from backend.tool_payload import compact_tool_json

READER = 'read_tool_result'
# Only page large text fields on known producers. Do not reinterpret control
# tools, arbitrary extensions, stderr or file tools with their own line pagination.
_FIELDS = {'bash': 'stdout', 'runpy': 'stdout', 'web_fetch': 'text'}
_TABLES = {'Grep': 'matches', 'list_artifacts': 'files', 'list_tools': 'tools',
           'kanban_search_tasks': 'tasks'}
_MAX_PAGE = 4096
_MAX_BYTES = 4 * 1024 * 1024


def reader_schema():
    return {'type': 'function', 'function': {
        'name': READER,
        'description': ('Read a partial tool result by ref in this turn without rerunning it. '
                        'Use zero-based character offset or literal find from offset. '
                        'Follow next_offset until null. Limit 1-4096 characters.'),
        'parameters': {'type': 'object', 'properties': {
            'ref': {'type': 'string'},
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': _MAX_PAGE},
            'find': {'type': 'string', 'maxLength': 256},
        }, 'required': ['ref']},
    }}


def _pack(obj):
    return json.dumps(obj, separators=(',', ':'))


def _safe_object(raw):
    # Reject malformed/noncanonical RTK text, duplicate fields, errors and
    # security/approval responses. Only consume normal Evonic serialization.
    if not raw.startswith('{') or len(raw) > _MAX_BYTES:
        return None
    try:
        obj = json.loads(raw)
        if not can_page(obj) or json.dumps(obj) != raw:
            return None
        return obj
    except (ValueError, RecursionError):
        return None


def pack_table(raw, field):
    """Factor repeated keys only when ordered columns and every value survive."""
    obj = _safe_object(raw)
    rows = obj.get(field) if obj else None
    if not isinstance(rows, list) or len(rows) < 5 or not isinstance(rows[0], dict):
        return None
    columns = list(rows[0])
    if not columns or any(not isinstance(r, dict) or list(r) != columns for r in rows):
        return None
    obj[field] = {'columns': columns, 'rows': [list(row.values()) for row in rows]}
    packed = _pack(obj)
    return packed if len(packed) < len(compact_tool_json(raw)) * .9 else None


class ResultPages:
    """Retain filtered text, not paths or executable commands. No silent eviction."""

    def __init__(self, cap, *, reader=READER, max_bytes=_MAX_BYTES):
        self.cap = cap
        self.reader = reader
        self._remaining = max_bytes
        self._texts = {}

    def __len__(self):
        return len(self._texts)

    def project(self, raw, field):
        if self.cap < 4096 or len(raw) < min(10000, self.cap):
            return None
        if field is None:
            # A matched RTK filter may emit plain text. This must be the
            # filtered view, never the pre-redaction or pre-RTK result.
            obj, field = {'result': raw}, 'result'
        else:
            obj = _safe_object(raw)
        text = obj.get(field) if obj else None
        if (not isinstance(text, str) or len(text) < min(9000, self.cap - 512)
                or sys.getsizeof(text) > self._remaining or len(self) >= 64
                or text.startswith('[WARNING')):
            return None
        ref = secrets.token_hex(8)
        # Return boundaries in decoded Unicode characters. Preserve the envelope
        # (including exit code, stderr and metadata) and show both ends.
        head = min(1800, self.cap // 4)
        tail = min(900, self.cap // 8)
        obj[field] = {'partial': True, 'ref': ref, 'chars': len(text),
                      'read': f'{self.reader} this turn with ref and offset or find',
                      'head': text[:head], 'next_offset': head,
                      'tail_offset': len(text) - tail, 'tail': text[-tail:]}
        preview = _pack(obj)
        if len(preview) > min(self.cap, len(raw) // 2):
            return None
        self._texts[ref] = text
        self._remaining -= sys.getsizeof(text)
        return preview

    def read(self, args):
        if not isinstance(args, dict) or set(args) - {'ref', 'offset', 'limit', 'find'}:
            return {'error': 'Expected ref and optional offset, limit, find.'}
        ref = args.get('ref')
        text = self._texts.get(ref) if isinstance(ref, str) else None
        if text is None:
            return {'error': 'Unknown or expired result reference for this turn.'}
        offset = args.get('offset', 0)
        limit = args.get('limit', 1600)
        if (type(offset) is not int or not 0 <= offset <= len(text)
                or type(limit) is not int or not 1 <= limit <= _MAX_PAGE):
            return {'error': 'Invalid character offset or limit (1-4096).'}
        if 'find' in args:
            query = args['find']
            if not isinstance(query, str) or not 1 <= len(query) <= min(256, limit):
                return {'error': 'Expected nonempty literal find, at most 256 chars and within limit.'}
            match = text.find(query, offset)
            if match < 0:
                return {'ref': ref, 'found': False, 'chars': len(text), 'offset': offset}
            offset = max(offset, match - min(160, limit - len(query)))
            # Even a fully escaped match must fit the returned page.
            if len(json.dumps(text[offset:match + len(query)])) > self.cap - 256:
                offset = match
        # JSON escaping can cost up to 12 characters per code point. Leave
        # headroom for the envelope so the hard cutoff never breaks a page.
        end = min(offset + limit, len(text))
        minimum = match + len(query) if 'find' in args else min(offset + 1, end)
        while True:
            page = {'ref': ref, 'offset': offset, 'chars': len(text),
                    'next_offset': end if end < len(text) else None, 'result': text[offset:end]}
            if len(json.dumps(page)) <= self.cap:
                return page
            if end <= minimum:
                return {'error': 'Result page cannot fit the configured cap.'}
            end = max(minimum, offset + (end - offset) // 2)


def can_page(value):
    """Do not replace control responses, failures or significant diagnostics."""
    return (isinstance(value, dict) and value.get('exit_code', 0) == 0
            and not value.get('stderr')
            and value.get('status') not in ('error', 'failed', 'blocked')
            and not any(k in value for k in ('error', 'blocked_by', 'level', 'approval_info')))


def render_output(filtered, name, pages, cap, *, filtered_text=False):
    """Called only after filtering and result gates. None restores legacy delivery."""
    if pages is not None:
        if name in _FIELDS:
            field = None if filtered_text and not filtered.startswith('{') else _FIELDS[name]
            view = pages.project(filtered, field)
            if view:
                return view
        elif name in _TABLES and len(filtered) > 1024:
            view = pack_table(filtered, _TABLES[name])
            if view and len(view) <= cap:
                return view
    if len(filtered) > cap:
        return filtered[:cap] + f'\n...[truncated — {len(filtered) - cap} chars omitted]'
    return compact_tool_json(filtered)


def reference_stub(content):
    """Preserve the retrieval handle when budget pressure removes a preview."""
    if not isinstance(content, str) or '"partial":true' not in content or READER not in content:
        return None
    try:
        obj = json.loads(content)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    for key in ('stdout', 'text', 'result'):
        view = obj.get(key)
        if (isinstance(view, dict) and view.get('partial') is True
                and isinstance(view.get('ref'), str) and re.fullmatch('[0-9a-f]{16}', view['ref'])
                and view.get('read') == f'{READER} this turn with ref and offset or find'):
            return _pack({'ref': view['ref'], 'read': READER})
    return None
