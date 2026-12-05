"""Backend implementation for the patch tool.

The model-facing tool accepts a single-file text patch in the standard format
emitted by ``git diff``.  Application is handled by the pure-Python engine so
tracked, untracked, and not-yet-created files all work without requiring a Git
repository.
"""

import ast
import logging
import os
import re
import shlex

try:
    from config import SANDBOX_WORKSPACE as _WORKSPACE_ROOT
except ImportError:
    _WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))

logger = logging.getLogger(__name__)

from backend.tools._workspace import resolve_workspace_path
try:
    from backend.tools.lib.safety_pipeline import should_skip_safety
except ImportError:
    logger.warning("safety_pipeline unavailable — safety checks disabled for patch tool")
    should_skip_safety = lambda agent: True
SEARCH_WINDOW = 50
_HUNK_HEADER_RE = re.compile(
    r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$'
)
_HUNK_HEADER_TAIL_RE = re.compile(
    r'^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@(?P<tail>.*)$'
)
_UNSUPPORTED_GIT_METADATA = (
    'GIT binary patch',
    'Binary files ',
    'rename from ',
    'rename to ',
    'copy from ',
    'copy to ',
)


def _unescape_llm(s: str) -> str:
    """Remove common LLM double-escaping from a string."""
    return s.replace('\\"', '"').replace("\\'", "'")


def _normalize_for_match(s: str) -> str:
    """Normalize a string for fuzzy matching.

    Handles LLM double-escaping AND JSON unicode escapes (\\uXXXX → char),
    so that e.g. ``\\u2192`` in the file matches ``→`` in the patch.
    """
    s = _unescape_llm(s)
    return re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), s)


# ---------------------------------------------------------------------------
# Patch parser
# ---------------------------------------------------------------------------

def _patch_header_path(line: str, prefix: str) -> str:
    """Extract a path from a ``---`` or ``+++`` patch header."""
    value = line[len(prefix):]
    if not value:
        raise ValueError(f'Missing path after {prefix.strip()} header.')
    # Traditional unified diffs may append a timestamp after a tab.
    return _decode_git_path(value.split('\t', 1)[0])


def _decode_git_path(value: str) -> str:
    """Decode Git's C-style quoted path representation."""
    if not value.startswith('"'):
        return value
    if not value.endswith('"'):
        raise ValueError(f'Invalid quoted Git path: {value!r}.')
    try:
        raw = ast.literal_eval('b' + value)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f'Invalid quoted Git path: {value!r}.') from exc
    return raw.decode('utf-8', errors='surrogateescape')


def _strip_git_prefix(path: str) -> str:
    if path.startswith(('a/', 'b/')):
        return path[2:]
    return path


def validate_git_patch_format(patch_text: str) -> dict:
    """Validate the model-facing single-file ``git diff`` patch contract.

    The runtime intentionally does not invoke Git.  This validator enforces the
    textual format before the pure-Python engine applies the hunks.
    """
    lines = patch_text.splitlines()
    if not lines:
        raise ValueError('Patch is empty.')

    diff_indexes = [
        i for i, line in enumerate(lines) if line.startswith('diff --git ')
    ]
    if not diff_indexes:
        raise ValueError(
            'Missing "diff --git a/<path> b/<path>" header. '
            'Hunk-only patches are not accepted by the patch tool.'
        )
    if len(diff_indexes) != 1:
        raise ValueError(
            'The patch tool accepts exactly one file per call; '
            'split multi-file patches into separate calls.'
        )

    diff_index = diff_indexes[0]
    try:
        diff_parts = shlex.split(lines[diff_index], posix=False)
    except ValueError as exc:
        raise ValueError(f'Invalid diff --git header: {exc}') from exc
    if len(diff_parts) != 4 or diff_parts[:2] != ['diff', '--git']:
        raise ValueError('Invalid diff --git header.')
    diff_old_path = _decode_git_path(diff_parts[2])
    diff_new_path = _decode_git_path(diff_parts[3])

    section = lines[diff_index + 1:]
    first_hunk_index = next(
        (i for i, line in enumerate(section) if line.startswith('@@ ')),
        None,
    )
    if first_hunk_index is None:
        raise ValueError('Patch contains no hunks.')
    metadata = section[:first_hunk_index]
    for line in metadata:
        if line.startswith(_UNSUPPORTED_GIT_METADATA):
            raise ValueError(
                'Binary, rename, and copy patches are not supported by this '
                'single-file text patch tool.'
            )

    old_header_indexes = [
        i for i, line in enumerate(metadata) if line.startswith('--- ')
    ]
    new_header_indexes = [
        i for i, line in enumerate(metadata) if line.startswith('+++ ')
    ]
    if len(old_header_indexes) != 1 or len(new_header_indexes) != 1:
        raise ValueError(
            'A text patch must contain exactly one --- path and one +++ path header.'
        )

    old_header_index = old_header_indexes[0]
    new_header_index = new_header_indexes[0]
    if new_header_index != old_header_index + 1:
        raise ValueError('The +++ path header must immediately follow the --- path header.')

    old_path = _patch_header_path(section[old_header_index], '--- ')
    new_path = _patch_header_path(section[new_header_index], '+++ ')
    if old_path == '/dev/null' and new_path == '/dev/null':
        raise ValueError('Both patch paths cannot be /dev/null.')
    if new_path == '/dev/null':
        raise ValueError(
            'File-deletion patches are not supported; use the delete_file tool.'
        )

    is_new_file = old_path == '/dev/null'
    normalized_new = _strip_git_prefix(new_path)
    normalized_diff_old = _strip_git_prefix(diff_old_path)
    normalized_diff_new = _strip_git_prefix(diff_new_path)
    if normalized_diff_old != normalized_diff_new:
        raise ValueError('Rename patches are not supported.')
    if normalized_diff_new != normalized_new:
        raise ValueError('The diff --git and +++ paths refer to different files.')
    if not is_new_file and _strip_git_prefix(old_path) != normalized_new:
        raise ValueError('The --- and +++ paths refer to different files.')

    body = section[new_header_index + 1:]
    if not body:
        raise ValueError('Patch contains no hunks.')

    hunk_count = 0
    header_recomputed = []
    i = 0
    while i < len(body):
        header = body[i]
        match = _HUNK_HEADER_RE.match(header)
        if not match:
            raise ValueError(f'Unexpected line outside a hunk: {header!r}.')

        header_index = i
        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        old_seen = 0
        new_seen = 0
        saw_patch_line = False
        previous_was_patch_line = False
        i += 1

        while i < len(body) and not body[i].startswith('@@ '):
            line = body[i]
            if line.startswith(' '):
                old_seen += 1
                new_seen += 1
                saw_patch_line = True
                previous_was_patch_line = True
            elif line.startswith('-'):
                old_seen += 1
                saw_patch_line = True
                previous_was_patch_line = True
            elif line.startswith('+'):
                new_seen += 1
                saw_patch_line = True
                previous_was_patch_line = True
            elif line == r'\ No newline at end of file':
                if not previous_was_patch_line:
                    raise ValueError(
                        'The no-newline marker must follow a patch content line.'
                    )
                previous_was_patch_line = False
            else:
                raise ValueError(f'Invalid hunk line: {line!r}.')
            i += 1

        if not saw_patch_line:
            raise ValueError('Patch hunk has no content.')
        if old_seen != old_count or new_seen != new_count:
            # The hunk body is authoritative: it always ends at the next @@
            # header or at the end of the section, so the real counts are
            # unambiguous. Models miscount when writing hunks by hand, and
            # rejecting the patch costs a full retry loop, so repair the header
            # and report it. Context lines are still verified against the file
            # before the hunk is applied.
            tail_match = _HUNK_HEADER_TAIL_RE.match(header)
            tail = tail_match.group('tail') if tail_match else ''
            body[header_index] = (
                f'@@ -{old_start},{old_seen} +{new_start},{new_seen} @@{tail}'
            )
            header_recomputed.append({
                'old_start': old_start,
                'new_start': new_start,
                'declared': {'old': old_count, 'new': new_count},
                'actual': {'old': old_seen, 'new': new_seen},
            })
        hunk_count += 1

    normalized_patch_text = patch_text
    if header_recomputed:
        rebuilt = lines[:diff_index + 1] + section[:new_header_index + 1] + body
        normalized_patch_text = '\n'.join(rebuilt)
        if patch_text.endswith('\n'):
            normalized_patch_text += '\n'

    if is_new_file:
        hunks = parse_hunks(normalized_patch_text)
        if any(h['old_start'] != 0 or h['old_count'] != 0 for h in hunks):
            raise ValueError(
                'A new-file patch must use an empty old range such as -0,0.'
            )

    return {
        'old_path': old_path,
        'new_path': new_path,
        'is_new_file': is_new_file,
        'hunk_count': hunk_count,
        'header_recomputed': header_recomputed,
        'normalized_patch_text': normalized_patch_text,
    }


def parse_hunks(patch_text: str) -> list:
    """
    Parse a unified diff string into a list of hunk dicts.

    Each hunk:
        {
            'old_start': int,   # 1-based line number in original
            'old_count': int,
            'new_start': int,
            'new_count': int,
            'lines': list of (op, content, no_newline)
                op: ' ' context, '-' remove, '+' add
                content: str without prefix and without trailing newline
                no_newline: True if followed by \\ No newline marker
        }
    """
    hunks = []
    current_hunk = None

    for raw_line in patch_text.splitlines():
        line = raw_line.rstrip('\r\n')

        if re.match(r'^(diff --git|index |old mode|new mode|deleted file|new file)', line):
            if line.startswith('diff --git') and current_hunk is not None:
                hunks.append(current_hunk)
                current_hunk = None
            continue

        if current_hunk is None and (
                line.startswith('--- ') or line.startswith('+++ ')):
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            if current_hunk is not None:
                hunks.append(current_hunk)
            old_start = int(hunk_match.group(1))
            old_count = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            new_start = int(hunk_match.group(3))
            new_count = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            current_hunk = {
                'old_start': old_start,
                'old_count': old_count,
                'new_start': new_start,
                'new_count': new_count,
                'lines': [],
            }
            continue

        if current_hunk is None:
            continue

        if line.startswith('\\ '):
            if current_hunk['lines']:
                op, content, _ = current_hunk['lines'][-1]
                current_hunk['lines'][-1] = (op, content, True)
            continue

        if line.startswith('-'):
            current_hunk['lines'].append(('-', line[1:], False))
        elif line.startswith('+'):
            current_hunk['lines'].append(('+', line[1:], False))
        elif line.startswith(' '):
            current_hunk['lines'].append((' ', line[1:], False))
        else:
            # Lines that do not start with a valid hunk prefix (e.g. LLM
            # appended garbage like "*** End Patch") are silently discarded.
            continue

    if current_hunk is not None:
        hunks.append(current_hunk)

    return hunks


# ---------------------------------------------------------------------------
# Pure-Python fallback helpers
# ---------------------------------------------------------------------------

def _find_first_anchor(lines: list, hunk_lines: list) -> int:
    """
    Scan the file for the first context/removal line from the hunk.
    Used to build helpful error hints.
    Returns 0-based index, or -1 if not found.
    `lines` may contain line endings (readlines output) or bare strings.
    """
    for op, txt, _ in hunk_lines:
        if op in (' ', '-'):
            needle = txt.rstrip()
            for i, line in enumerate(lines):
                if line.rstrip('\r\n').rstrip() == needle:
                    return i
    return -1


def _find_hunk_pos(lines: list, hunk_lines: list, stated_pos: int,
                   fuzzy: bool = True) -> tuple:
    """
    Find the 0-based position in `lines` where the hunk should be applied.

    For insertion-only hunks (no context or removal lines) the stated position
    is trusted directly — no search is needed.

    For hunks with context/removal lines, uses tiered matching:
      1. Exact match (trailing whitespace stripped) within ±SEARCH_WINDOW
      2. Indent-tolerant match (all whitespace stripped) within ±SEARCH_WINDOW
      3. Indent-tolerant match across the entire file
      4. Unescape-tolerant match (handles LLM double-escaping like \\" → ")
      5. Quote-normalized match (smart quotes → straight, from normalize_llm_text)

    `lines` may contain line endings or bare strings — both are handled.

    Returns (pos, None) on success, (pos, 'unescape') when matched via
    unescape-tolerant tier, or (-1, None) if no match found.
    """
    to_match = [(op, txt) for op, txt, _ in hunk_lines if op in (' ', '-')]

    # Insertion-only: no context to verify, trust the stated line number.
    if not to_match:
        pos = max(0, min(stated_pos, len(lines)))
        return (pos, None)

    match_len = len(to_match)
    window = SEARCH_WINDOW if fuzzy else 0

    # --- Tier 1: exact match (trailing whitespace stripped), ±window ---
    for delta in range(window + 1):
        for sign in ([0] if delta == 0 else [1, -1]):
            pos = stated_pos + sign * delta
            if pos < 0 or pos + match_len > len(lines):
                continue
            if all(
                lines[pos + i].rstrip('\r\n').rstrip() == to_match[i][1].rstrip()
                for i in range(match_len)
            ):
                return (pos, None)

    if not fuzzy:
        return (-1, None)

    # Pre-compute stripped versions for tier 2 and 3.
    match_stripped = [txt.strip() for _, txt in to_match]
    lines_stripped = [l.rstrip('\r\n').strip() for l in lines]

    # --- Tier 2: indent-tolerant match, ±window ---
    for delta in range(window + 1):
        for sign in ([0] if delta == 0 else [1, -1]):
            pos = stated_pos + sign * delta
            if pos < 0 or pos + match_len > len(lines_stripped):
                continue
            if all(
                lines_stripped[pos + i] == match_stripped[i]
                for i in range(match_len)
            ):
                return (pos, None)

    # --- Tier 3: indent-tolerant match, full-file scan ---
    for pos in range(len(lines_stripped) - match_len + 1):
        if all(
            lines_stripped[pos + i] == match_stripped[i]
            for i in range(match_len)
        ):
            return (pos, None)

    # --- Tier 4: normalize-tolerant match (LLM double-escaping + \uXXXX) ---
    # Handles: \" vs ", \' vs ', \u2192 vs → (either side may have either form)
    match_norm = [_normalize_for_match(txt).rstrip() for _, txt in to_match]
    lines_norm = [_normalize_for_match(l.rstrip('\r\n')).rstrip() for l in lines]
    if (match_norm != [txt.rstrip() for _, txt in to_match] or
            lines_norm != [l.rstrip('\r\n').rstrip() for l in lines]):
        for pos in range(len(lines_norm) - match_len + 1):
            if all(
                lines_norm[pos + i] == match_norm[i]
                for i in range(match_len)
            ):
                return (pos, 'unescape')

    # --- Tier 5: quote-normalized match (smart quotes → straight) ---
    # LLM may receive smart-quotified read_file output (from normalize_llm_text)
    # and emit patch context lines with smart quotes, but the file has straight quotes.
    from backend.normalizer import normalize_code_quotes
    match_qnorm = [normalize_code_quotes(txt).rstrip() for _, txt in to_match]
    lines_qnorm = [normalize_code_quotes(l.rstrip('\r\n')).rstrip() for l in lines]
    if (match_qnorm != [txt.rstrip() for _, txt in to_match] or
            lines_qnorm != [l.rstrip('\r\n').rstrip() for l in lines]):
        for pos in range(len(lines_qnorm) - match_len + 1):
            if all(
                lines_qnorm[pos + i] == match_qnorm[i]
                for i in range(match_len)
            ):
                return (pos, 'quote_norm')

    return (-1, None)


def _hunk_post_image(hunk_lines: list) -> list:
    """Return the new-side lines of a hunk: context lines plus additions."""
    return [txt for op, txt, _ in hunk_lines if op in (' ', '+')]


def _find_already_applied(lines: list, hunk_lines: list, stated_pos: int,
                          tolerance: int = SEARCH_WINDOW) -> int:
    """Return the 0-based index where the hunk's post-image already exists.

    A hunk whose context no longer matches may simply have been applied
    already: its own added lines now sit between the context lines, so the
    pre-image can never match again. Detect that by searching for the new-side
    block itself. Returns -1 when the change is genuinely absent.
    """
    post = _hunk_post_image(hunk_lines)
    if not post or len(post) > len(lines):
        return -1

    def scan(getter):
        n = len(post)
        return [
            pos for pos in range(len(lines) - n + 1)
            if all(getter(lines[pos + i]) == getter(post[i]) for i in range(n))
        ]

    hits = scan(lambda s: s.rstrip('\r\n').rstrip())
    if not hits:
        hits = scan(lambda s: s.rstrip('\r\n').strip())
    if not hits:
        hits = scan(lambda s: _normalize_for_match(s.rstrip('\r\n')).rstrip())
    if not hits:
        return -1

    near = [pos for pos in hits if abs(pos - stated_pos) <= tolerance + len(post)]
    if not near:
        return -1
    return min(near, key=lambda pos: (abs(pos - stated_pos), pos))


def _clip_line(text: str, limit: int = 110) -> str:
    visible = text.replace('\t', '->').rstrip('\r\n')
    return visible if len(visible) <= limit else visible[:limit - 1] + '…'


def _context_mismatch_report(lines: list, hunk_lines: list, stated_pos: int,
                             old_start: int) -> str:
    """Build an actionable report for a hunk whose context never matched.

    Names the first context line that differs, with the file's own text and
    line numbers, instead of asking the agent to rebuild the whole patch.
    """
    to_match = [(op, txt) for op, txt, _ in hunk_lines if op in (' ', '-')]
    anchor = _find_first_anchor(lines, hunk_lines)
    if anchor >= 0:
        base = anchor
    else:
        base = max(0, min(stated_pos, max(0, len(lines) - 1)))

    span = len(to_match)
    best_start, best_score = base, -1
    low = max(0, base - span)
    high = min(len(lines), base + span + 1)
    for start in range(low, high):
        if start + span > len(lines):
            break
        score = 0
        for i in range(span):
            if lines[start + i].rstrip('\r\n').rstrip() == to_match[i][1].rstrip():
                score += 1
            else:
                break
        if score > best_score:
            best_start, best_score = start, score

    if best_score <= 0:
        head = (
            f'Patch context does not match the file near line {old_start}: '
            'none of the hunk context lines were found there.'
        )
    else:
        expected = to_match[best_score][1]
        diverge_index = best_start + best_score
        actual = lines[diverge_index].rstrip('\r\n')
        head = (
            f'Patch context does not match the file: line {old_start} '
            f'expected as context, first difference at file line '
            f'{diverge_index + 1} (offset {best_score} in the hunk).\n'
            f'  expected: {_clip_line(expected)}\n'
            f'  actual  : {_clip_line(actual)}'
        )

    window_low = max(0, (best_start + max(best_score, 0)) - 1)
    window_high = min(len(lines), window_low + 3)
    excerpt = '\n'.join(
        f'  {n + 1} | {_clip_line(lines[n], 90)}'
        for n in range(window_low, window_high)
    )
    file_view = f'File lines {window_low + 1}-{window_high}:\n{excerpt}' if excerpt else ''

    action = (
        'Next: if those added lines are already in the file, the change is '
        'already applied and nothing needs to be done; if this is a pure '
        'insertion, use str_replace. Otherwise re-read only the lines shown '
        'above and rebuild this hunk from them.'
    )
    return '\n'.join(part for part in (head, file_view, action) if part)


def _apply_hunks_to_content(raw: str, patch_text: str) -> dict:
    """Pure-Python hunk application on a raw content string.

    Same logic as apply_hunks() but operates on an in-memory string
    instead of reading/writing a file. Used by the sandboxed code path
    where file I/O goes through the execution backend.
    Returns {'result': 'success', 'content': str, 'hunks_applied': int}
    or {'error': str}.
    """
    hunks = parse_hunks(patch_text)
    if not hunks:
        return {'error': 'No valid hunks found in patch. Make sure it contains @@ hunk headers. For simple edits, consider using str_replace instead.'}

    # Detect CRLF and work with LF-normalized content internally.
    crlf = '\r\n' in raw
    content = raw.replace('\r\n', '\n')

    # Split into lines WITHOUT endings, tracking whether file ends with \n.
    if content.endswith('\n'):
        lines = content[:-1].split('\n')
        trailing_newline = True
    elif content:
        lines = content.split('\n')
        trailing_newline = False
    else:
        lines = []
        trailing_newline = False

    offset = 0  # accumulated offset from previously applied hunks
    already_applied_hunks = 0

    for hunk in hunks:
        hunk_lines = hunk['lines']

        # ── Insertion-only hunk ──
        if hunk['old_count'] == 0:
            insert_pos = hunk['new_start'] - 1 + offset
            insert_pos = max(0, min(insert_pos, len(lines)))
            added = [(txt, no_newline) for op, txt, no_newline in hunk_lines
                     if op == '+']
            new_lines = [txt for txt, _ in added]
            if new_lines and _find_already_applied(lines, hunk_lines, insert_pos) >= 0:
                already_applied_hunks += 1
                continue
            touches_eof = insert_pos == len(lines)
            lines = lines[:insert_pos] + new_lines + lines[insert_pos:]
            offset += len(new_lines)
            if new_lines and touches_eof:
                trailing_newline = not added[-1][1]
            continue

        # ── Context hunk: find matching position ──
        stated_pos = hunk['old_start'] - 1 + offset
        pos, match_hint = _find_hunk_pos(lines, hunk_lines, stated_pos, fuzzy=True)

        if pos == -1:
            # The hunk may already be applied: its own additions now sit
            # between the context lines, so the pre-image can never match again.
            if _find_already_applied(lines, hunk_lines, stated_pos) >= 0:
                already_applied_hunks += 1
                continue
            return {
                'error': _context_mismatch_report(
                    lines, hunk_lines, stated_pos, hunk['old_start']
                )
            }

        # ── Apply the hunk ──
        needs_unescape = match_hint == 'unescape'
        needs_quote_norm = match_hint == 'quote_norm'
        result_lines = []
        file_idx = pos
        for op, txt, _ in hunk_lines:
            if op == ' ':
                result_lines.append(lines[file_idx])
                file_idx += 1
            elif op == '-':
                file_idx += 1
            elif op == '+':
                if needs_quote_norm:
                    from backend.normalizer import normalize_code_quotes
                    result_lines.append(normalize_code_quotes(txt))
                elif needs_unescape:
                    result_lines.append(_unescape_llm(txt))
                else:
                    result_lines.append(txt)

        consumed = sum(1 for op, _, _ in hunk_lines if op in (' ', '-'))
        produced = sum(1 for op, _, _ in hunk_lines if op in (' ', '+'))
        touches_eof = pos + consumed == len(lines)
        lines = lines[:pos] + result_lines + lines[pos + consumed:]
        offset += produced - consumed
        if touches_eof:
            new_side = [(op, no_newline) for op, _, no_newline in hunk_lines
                        if op in (' ', '+')]
            trailing_newline = bool(new_side) and not new_side[-1][1]

    applied = len(hunks) - already_applied_hunks
    if applied == 0:
        # Nothing to write: every hunk's post-image is already in the file.
        return {
            'result': 'success',
            'content': raw,
            'hunks_applied': 0,
            'already_applied': True,
            'already_applied_hunks': already_applied_hunks,
            'message': (
                f'All {len(hunks)} hunk(s) are already present in the file; '
                'no change was needed.'
            ),
        }

    # Reconstruct file content.
    result = '\n'.join(lines)
    if trailing_newline and lines:
        result += '\n'
    if crlf:
        result = result.replace('\n', '\r\n')

    out = {'result': 'success', 'content': result, 'hunks_applied': applied}
    if already_applied_hunks:
        out['already_applied_hunks'] = already_applied_hunks
        out['message'] = (
            f'Applied {applied} hunk(s); {already_applied_hunks} were already '
            'present in the file and were skipped.'
        )
    return out


def apply_hunks(file_path: str, patch_text: str) -> dict:
    """
    Apply a unified diff to a file on the host filesystem.

    The hunk engine lives in :func:`_apply_hunks_to_content`; this wrapper only
    handles file existence, new-file creation, reading and writing, so the
    host and sandboxed paths can never drift apart.
    """
    hunks = parse_hunks(patch_text)
    if not hunks:
        return {'error': 'No valid hunks found in patch. Make sure it contains @@ hunk headers. For simple edits, consider using str_replace instead.'}

    creating_new = all(h['old_start'] == 0 and h['old_count'] == 0 for h in hunks)

    if not os.path.exists(file_path):
        if not creating_new:
            return {'error': f'File not found: {file_path}'}
        parent = os.path.dirname(os.path.abspath(file_path))
        os.makedirs(parent, exist_ok=True)
        open(file_path, 'w').close()

    try:
        with open(file_path, 'r', encoding='utf-8', errors='replace', newline='') as f:
            raw = f.read()
    except OSError as e:
        return {'error': str(e)}

    result = _apply_hunks_to_content(raw, patch_text)
    if 'error' in result:
        return result

    if not result.get('already_applied'):
        try:
            with open(file_path, 'w', encoding='utf-8', newline='') as f:
                f.write(result['content'])
        except OSError as e:
            return {'error': str(e)}

    return {k: v for k, v in result.items() if k != 'content'}


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def apply_patch(file_path: str, patch_text: str) -> dict:
    """Apply a unified diff patch to a file using the pure-Python implementation."""
    try:
        hunks = parse_hunks(patch_text)
    except Exception as e:
        return {'error': f'Failed to parse patch: {e}'}

    if not hunks:
        return {'error': 'No valid hunks found in patch. Make sure it contains @@ hunk headers. For simple edits, consider using str_replace instead.'}

    return apply_hunks(file_path, patch_text)


_LEGACY_FORMAT_WARNING = (
    'Legacy hunk-only patch accepted for backward compatibility; '
    'prefer a complete single-file git diff.'
)


def _with_legacy_format_warning(result: dict, legacy_hunk_only: bool,
                                header_warning: str = None) -> dict:
    if result.get('result') != 'success':
        return result
    warnings = []
    if legacy_hunk_only:
        warnings.append(_LEGACY_FORMAT_WARNING)
    if header_warning:
        warnings.append(header_warning)
    if not warnings:
        return result
    existing = result.get('warning')
    combined = ' '.join(warnings)
    result['warning'] = f'{existing} {combined}' if existing else combined
    return result


# ---------------------------------------------------------------------------
# Tool entry point
# ---------------------------------------------------------------------------

def execute(agent, args: dict) -> dict:
    file_path = args.get('file_path')
    patch_text = args.get('patch')

    if not file_path:
        return {'error': "Missing required argument: 'file_path'"}
    if patch_text is None:
        return {'error': "Missing required argument: 'patch'"}
    if not isinstance(patch_text, str):
        return {'error': "'patch' must be a string containing unified diff content"}

    # Heuristic safety check: block access to .ssh directory
    if not should_skip_safety(agent) and (agent is None or agent.get("safety_checker_enabled", 1)):
        from backend.tools.safety_checker import check_ssh_path
        ssh_check = check_ssh_path(file_path, agent)
        if ssh_check["blocked"]:
            return {"error": ssh_check["error"]}

    # Heuristic safety check: require approval for sensitive system paths
    if not should_skip_safety(agent) and not (agent or {}).get('is_super') and (agent is None or agent.get("safety_checker_enabled", 1)):
        from backend.tools.safety_checker import check_sensitive_path
        path_check = check_sensitive_path(file_path, agent)
        if path_check["blocked"]:
            return {
                "error": path_check["error"],
                "level": "requires_approval",
                "reasons": [path_check["reason"]],
                "approval_info": {
                    "risk_level": "medium",
                    "description": "Patching sensitive system paths may compromise system integrity.",
                    "file_path": file_path,
                },
            }

    # Heuristic safety check: require approval for .env files
    if not should_skip_safety(agent) and not (agent or {}).get('is_super') and (agent is None or agent.get("safety_checker_enabled", 1)):
        from backend.tools.safety_checker import check_env_path
        env_check = check_env_path(file_path, agent)
        if env_check["blocked"]:
            return {
                "error": env_check["error"],
                "level": "requires_approval",
                "reasons": [env_check["reason"]],
                "approval_info": {
                    "risk_level": "high",
                    "description": "Patching environment files may expose or corrupt secrets, API keys, or passwords.",
                    "file_path": file_path,
                },
            }

    # Normalise smart quotes in patch content before applying
    from backend.normalizer import normalize_code_quotes
    patch_text = normalize_code_quotes(patch_text)
    parsed_hunks = parse_hunks(patch_text)
    has_git_header = any(
        line.startswith('diff --git ') for line in patch_text.splitlines()
    )
    legacy_hunk_only = not has_git_header and bool(parsed_hunks)
    header_warning = None
    if legacy_hunk_only:
        creating_new = all(
            h['old_start'] == 0 and h['old_count'] == 0
            for h in parsed_hunks
        )
        declares_new_file = False
    else:
        try:
            patch_info = validate_git_patch_format(patch_text)
        except ValueError as e:
            return {'error': f'Invalid Git unified diff: {e}'}
        creating_new = patch_info['is_new_file']
        declares_new_file = creating_new
        if patch_info.get('header_recomputed'):
            # Apply the repaired patch: the body, not the hand-written count,
            # decides what the hunk contains. Context is still verified.
            patch_text = patch_info['normalized_patch_text']
            details = '; '.join(
                'hunk at line {start}: old {d[old]} -> {a[old]}, '
                'new {d[new]} -> {a[new]}'.format(
                    start=item['old_start'], d=item['declared'], a=item['actual'])
                for item in patch_info['header_recomputed']
            )
            header_warning = (
                f'@@ header counts were recomputed from the hunk body '
                f'({details}); write the header from `git diff` output or use '
                'str_replace for hand-made edits.'
            )

    # /_self/ path: always route to the agent's local directory on the evonic server.
    # Sub-agents inherit their parent's directory — use effective agent ID.
    from backend.tools._workspace import is_self_path, resolve_self_path, _self_fuzzy_suggestion
    agent_id = ((agent or {}).get("parent_id") if (agent or {}).get("is_subagent")
                else (agent or {}).get("id", ""))
    if agent_id and is_self_path(file_path):
        local_path = resolve_self_path(agent_id, file_path)
        if not local_path:
            return {'error': "Access denied — path escapes agent directory."}
        target_exists = os.path.exists(local_path)
        if declares_new_file and target_exists:
            return {'error': f'File already exists: {file_path}'}
        # If the file doesn't exist (and patch isn't creating a new file),
        # check for similar names (typos).
        if not target_exists:
            if not creating_new:
                suggestion = _self_fuzzy_suggestion(agent_id, file_path)
                if suggestion:
                    return {'error': f"File not found: {file_path}. Did you mean: {suggestion}"}
                return {'error': f"File not found: {file_path}."}
        result = apply_patch(local_path, patch_text)
        if '/kb/' in local_path and result.get('result') == 'success':
            try:
                from backend.agent_runtime.evomem_writer import mark_dirty
                mark_dirty(agent_id)
                logger.info("patch[%s]: kb edit detected, evomem sync scheduled", agent_id)
            except Exception as e:
                logger.warning("patch[%s]: failed to schedule evomem sync: %s", agent_id, e)
            if local_path.endswith('.md'):
                try:
                    from backend.agent_runtime.context import kb_frontmatter_warning
                    _warn = kb_frontmatter_warning(local_path)
                    if _warn:
                        result['warning'] = _warn
                except Exception:
                    pass
        return _with_legacy_format_warning(result, legacy_hunk_only, header_warning)

    # Hint when path starts with _self/ but missing leading slash
    if agent_id and file_path and (file_path.startswith('_self/') or file_path == '_self'):
        return {"error": f"File not found: {file_path}. If you meant to access an agent directory, use the prefix `/_self/` (with a leading slash)."}
    # /_portal/ path: route through a virtual path mapping to local/SSH/evonet.
    from backend.tools._portal import is_portal_path, resolve_portal_path
    if agent_id and is_portal_path(file_path):
        backend, real_path = resolve_portal_path(agent_id, file_path)
        if backend is None:
            return {'error': real_path}  # error message

        target_exists = backend.file_exists(real_path)
        if declares_new_file and target_exists:
            return {'error': f'File already exists: {file_path}'}
        if not target_exists:
            if not creating_new:
                return {'error': f'File not found: {file_path}'}
            parent = os.path.dirname(real_path)
            if parent:
                backend.make_dirs(parent)

        if creating_new and not backend.file_exists(real_path):
            backend.write_file(real_path, '')

        read_result = backend.read_file(real_path)
        if 'error' in read_result:
            return {'error': read_result['error']}

        result = _apply_hunks_to_content(read_result['content'], patch_text)
        if 'error' in result:
            return result

        wr = backend.write_file(real_path, result['content'])
        if 'error' in wr:
            return {'error': wr['error']}

        summary = {
            'result': 'success',
            'hunks_applied': result.get('hunks_applied', 0),
        }
        for key in ('already_applied', 'already_applied_hunks', 'message'):
            if key in result:
                summary[key] = result[key]
        return _with_legacy_format_warning(summary, legacy_hunk_only, header_warning)

    # When sandbox is enabled, the agent has a workplace, or run-as-user is
    # set, route file I/O through the execution backend (Docker container,
    # SSH remote, sudo -u <user>, etc.).
    sandbox_enabled = (agent or {}).get('sandbox_enabled', 1)
    has_workplace = bool((agent or {}).get('workplace_id'))
    run_as_user = bool(((agent or {}).get('run_as_user') or '').strip())
    if sandbox_enabled or has_workplace or run_as_user:
        from backend.tools.lib.exec_backend import registry
        session_id = (agent or {}).get('session_id') or 'default'
        backend = registry.get_backend(session_id, agent)

        # Resolve the file path relative to the agent's workspace before
        # sending it to the execution backend.
        target_path = resolve_workspace_path(agent, file_path, _WORKSPACE_ROOT)
        # Convert host path to the backend's view (e.g. /workspace for Docker)
        target_path = backend.resolve_path(target_path)
        target_exists = backend.file_exists(target_path)
        if declares_new_file and target_exists:
            return {'error': f'File already exists: {file_path}'}
        if not target_exists:
            if not creating_new:
                return {'error': f'File not found: {file_path}'}
            parent = os.path.dirname(target_path)
            if parent:
                backend.make_dirs(parent)

        if creating_new and not backend.file_exists(target_path):
            backend.write_file(target_path, '')

        read_result = backend.read_file(target_path)
        if 'error' in read_result:
            return {'error': read_result['error']}

        result = _apply_hunks_to_content(read_result['content'], patch_text)
        if 'error' in result:
            return result

        wr = backend.write_file(target_path, result['content'])
        if 'error' in wr:
            return {'error': wr['error']}

        summary = {
            'result': 'success',
            'hunks_applied': result.get('hunks_applied', 0),
        }
        for key in ('already_applied', 'already_applied_hunks', 'message'):
            if key in result:
                summary[key] = result[key]
        return _with_legacy_format_warning(summary, legacy_hunk_only, header_warning)

    # No sandbox — direct host filesystem access (original behavior)
    workspace_root = None
    if file_path and (file_path.startswith('/workspace') or not os.path.isabs(file_path)):
        agent_workspace = (agent or {}).get('workspace')
        if file_path.startswith('/workspace') or agent_workspace:
            from config import SANDBOX_WORKSPACE as _ws
            fallback = _ws
            resolved = resolve_workspace_path(agent, file_path, fallback)
            if resolved != file_path:
                workspace_root = os.path.abspath(agent_workspace or fallback)
                file_path = resolved

    if declares_new_file and os.path.exists(file_path):
        return {'error': f'File already exists: {file_path}'}

    result = apply_patch(file_path, patch_text)

    # Replace absolute host paths in error messages with /workspace-relative paths
    # so agents running inside a container see paths they understand.
    if workspace_root and 'error' in result:
        result['error'] = result['error'].replace(workspace_root, '/workspace')

    return _with_legacy_format_warning(result, legacy_hunk_only, header_warning)


# ---------------------------------------------------------------------------
# Self-tests (run with: python backend/tools/patch.py)
# ---------------------------------------------------------------------------

def test_execute():
    import tempfile

    def make_file(content):
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False, encoding='utf-8')
        f.write(content)
        f.close()
        return f.name

    def read_file(path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    passed = 0

    print('Test 1: Replace a line')
    tmp = make_file('line one\nline two\nline three\n')
    r = apply_patch(tmp, '@@ -1,3 +1,3 @@\n line one\n-line two\n+line TWO\n line three\n')
    assert r == {'result': 'success', 'hunks_applied': 1}, r
    assert read_file(tmp) == 'line one\nline TWO\nline three\n'
    passed += 1

    print('Test 2: Insert lines')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('alpha\nbeta\ngamma\n')
    r = apply_patch(tmp, '@@ -1,2 +1,4 @@\n alpha\n+inserted1\n+inserted2\n beta\n')
    assert r['result'] == 'success', r
    assert read_file(tmp) == 'alpha\ninserted1\ninserted2\nbeta\ngamma\n'
    passed += 1

    print('Test 3: Insertion-only hunk (no context at all)')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('line1\nline2\nline3\n')
    r = apply_hunks(tmp, '@@ -2,0 +2,2 @@\n+new_a\n+new_b\n')
    assert r['result'] == 'success', r
    assert read_file(tmp) == 'line1\nnew_a\nnew_b\nline2\nline3\n'
    passed += 1

    print('Test 4: Create new file')
    new_path = tmp + '.new'
    if os.path.exists(new_path):
        os.unlink(new_path)
    r = apply_patch(new_path, '@@ -0,0 +1,3 @@\n+first line\n+second line\n+third line\n')
    assert r['result'] == 'success', r
    assert read_file(new_path) == 'first line\nsecond line\nthird line\n'
    os.unlink(new_path)
    passed += 1

    print('Test 5: Multiple hunks')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('a\nb\nc\nd\ne\nf\n')
    r = apply_patch(tmp, '@@ -1,2 +1,2 @@\n a\n-b\n+B\n@@ -5,2 +5,2 @@\n e\n-f\n+F\n')
    assert r['result'] == 'success', r
    assert read_file(tmp) == 'a\nB\nc\nd\ne\nF\n'
    passed += 1

    print('Test 6: Context mismatch → error (Python fallback)')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('line1\nline2\nline3\n')
    r = apply_hunks(tmp, '@@ -1,2 +1,2 @@\n WRONG_CONTEXT\n-line2\n+LINE2\n')
    assert 'error' in r, r
    passed += 1

    print('Test 7: Git-style headers skipped')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('foo\nbar\n')
    patch = 'diff --git a/f b/f\nindex a..b 100644\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n foo\n-bar\n+BAR\n'
    r = apply_patch(tmp, patch)
    assert r['result'] == 'success', r
    assert read_file(tmp) == 'foo\nBAR\n'
    passed += 1

    print('Test 8: CRLF preserved (Python fallback)')
    p2 = tempfile.mktemp(suffix='.txt')
    with open(p2, 'w', encoding='utf-8', newline='') as f:
        f.write('line1\r\nline2\r\nline3\r\n')
    r = apply_hunks(p2, '@@ -2,1 +2,1 @@\n-line2\n+LINE2\n')
    assert r['result'] == 'success', r
    raw = open(p2, 'rb').read()
    assert b'\r\n' in raw, 'CRLF should be preserved'
    os.unlink(p2)
    passed += 1

    print('Test 9: File not found → error')
    r = apply_patch('/nonexistent/path/file.txt', '@@ -1,1 +1,1 @@\n-x\n+y\n')
    assert 'error' in r, r
    passed += 1

    print('Test 10: No hunks → error')
    r = apply_patch(tmp, 'not a patch')
    assert 'error' in r, r
    passed += 1

    print('Test 11: Implicit hunk count=1')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('only line\n')
    r = apply_patch(tmp, '@@ -1 +1 @@\n-only line\n+ONLY LINE\n')
    assert r['result'] == 'success', r
    assert read_file(tmp) == 'ONLY LINE\n'
    passed += 1

    print('Test 12: Python fallback drift tolerance (±50 lines)')
    lines = [f'filler_{i}\n' for i in range(44)]
    lines += ['target line\n', 'after target\n']
    with open(tmp, 'w', encoding='utf-8') as f:
        f.writelines(lines)
    r = apply_hunks(tmp, '@@ -1,2 +1,2 @@\n target line\n-after target\n+REPLACED\n')
    assert r['result'] == 'success', r
    assert 'REPLACED' in read_file(tmp)
    passed += 1

    print('Test 13: LLM double-escaped quotes in context')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('def foo():\n    """A docstring."""\n    x = 1\n    return x\n')
    r = apply_hunks(tmp, '@@ -1,4 +1,4 @@\n def foo():\n     \\"\\"\\"A docstring.\\"\\"\\"\n-    x = 1\n+    x = 2\n     return x\n')
    assert r['result'] == 'success', r
    assert 'x = 2' in read_file(tmp)
    assert '"""A docstring."""' in read_file(tmp)  # docstring preserved from file
    passed += 1

    print('Test 14: LLM double-escaped quotes in added lines')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('def bar():\n    """Old doc."""\n    pass\n')
    r = apply_hunks(tmp, '@@ -1,3 +1,3 @@\n def bar():\n-    \\"\\"\\"Old doc.\\"\\"\\"\n+    \\"\\"\\"New doc.\\"\\"\\"\n     pass\n')
    assert r['result'] == 'success', r
    assert '"""New doc."""' in read_file(tmp)  # unescaped in output
    passed += 1

    print('Test 15: JSON \\uXXXX in file vs decoded char in patch')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('{\n  "label": "Model \\u2192 Mapping",\n  "value": 1\n}\n')
    r = apply_hunks(tmp, '@@ -1,4 +1,4 @@\n {\n   "label": "Model \u2192 Mapping",\n-  "value": 1\n+  "value": 2\n }\n')
    assert r['result'] == 'success', r
    content = read_file(tmp)
    assert '"value": 2' in content
    assert '\\u2192' in content  # file's original escape preserved
    passed += 1

    os.unlink(tmp)
    print(f'\nAll {passed} tests passed!')


if __name__ == '__main__':
    test_execute()
