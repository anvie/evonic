"""Remember the directories an agent's tools touch, so it can `recall(mode='paths')`
them later instead of searching the filesystem again. No LLM call, no filesystem access."""

import logging
import posixpath
import re
import shlex
from typing import Any, Dict, Set

log = logging.getLogger(__name__)

_FILE_TOOLS = frozenset({'read_file', 'write_file', 'str_replace', 'patch'})
_DIR_TOOLS = frozenset({'tree', 'stats'})

# Split only at unquoted command boundaries. Never run the script or expand
# arbitrary shell expressions. Unsupported syntax loses precision, not safety.
_SHELL_PART = re.compile(
    r'''(?P<word>(?:[^\s;&|()'"\\<>]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)|'''
    r'(?P<heredoc><<<?-?)|(?P<sep>&&|\|\||[;&|()])|(?P<other>\S)'
)
_SCRATCH = re.compile(r'^\$(?:SCRATCH|\{SCRATCH\})(?=/|$)')


def _absolute(path: str, base: str) -> str:
    if (not path or path.startswith(('~', '-')) or '$' in path or '`' in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        return ''
    if not path.startswith('/') and not base.startswith('/'):
        return ''
    # Collapse even a double leading slash before checking reserved roots.
    return posixpath.normpath('/' + posixpath.join(base, path).lstrip('/'))


def _allowed(path: str, scratch: str) -> bool:
    if not path or path == '/':
        return False
    root = path.split('/', 2)[1]
    if root == 'tmp':
        return bool(scratch) and (path == scratch or path.startswith(scratch + '/'))
    if root == '_self':
        return path.startswith('/_self/skills/')
    return root not in ('proc', 'dev', 'sys')


def _commands(script: str):
    # Keep raw quoting until we know whether $SCRATCH may be expanded.
    pending = []
    for line in script.splitlines():
        if pending:
            delimiter, strip_tabs = pending[0]
            if (line.lstrip('\t') if strip_tabs else line) == delimiter:
                pending.pop(0)
            continue
        words = []
        tokens = iter(_SHELL_PART.finditer(line))
        for token in tokens:
            part = token.group()
            if part.startswith('#'):
                break
            if token.lastgroup == 'heredoc' and not part.startswith('<<<'):
                marker = next(tokens, None)
                if not marker or marker.lastgroup != 'word':
                    return
                pending.append((shlex.split(marker.group())[0], part == '<<-'))
            elif token.lastgroup == 'sep':
                yield words, part
                words = []
            elif part in ("'", '"', '\\'):
                # An incomplete multiline expression may contain literal commands.
                return
            else:
                words.append(part)
        yield words, '\n'


def _bash_dirs(script: str, cwd: str, scratch: str):
    parents = []
    for words, sep in _commands(script):
        if any(w.startswith('SCRATCH=') for w in words):
            scratch = ''
        if words and words[0] == 'cd':
            args = words[2:] if words[1:2] == ['--'] else words[1:]
            raw = args[0] if len(args) == 1 else ''
            target = shlex.split(raw)[0] if raw else ''
            if scratch and raw.startswith(('$', '"$')):
                target = _SCRATCH.sub(lambda _: scratch, target)
            if any(c in target for c in '*?[]{}'):
                target = ''
            new_dir = _absolute(target, cwd)
            if sep not in ('|', '&'):
                cwd = new_dir
                yield cwd
        if sep == '(':
            parents.append(cwd)
        elif sep == ')' and parents:
            cwd = parents.pop()


def extract_dirs(tool_name: str, args: Dict[str, Any], workspace: str,
                 agent_id: str = '') -> Set[str]:
    """Directories a tool call worked in, in the agent's own namespace."""
    from backend.tools._workspace import scratch_dir

    scratch = scratch_dir(agent_id) if agent_id and '/' not in agent_id else ''
    args = args or {}
    if tool_name == 'bash':
        script = args.get('script') or args.get('command')
        if not isinstance(script, str):
            return set()
        env = args.get('env')
        expansion = '' if isinstance(env, dict) and 'SCRATCH' in env else scratch
        return {d for d in _bash_dirs(script, workspace, expansion) if _allowed(d, scratch)}
    if tool_name not in _FILE_TOOLS | _DIR_TOOLS:
        return set()
    is_file = tool_name in _FILE_TOOLS
    path = args.get('file_path' if is_file else 'path')
    if not isinstance(path, str) or not path.strip():
        return set()
    directory = _absolute(path.strip(), workspace)
    if is_file:
        directory = posixpath.dirname(directory)
    return {directory} if _allowed(directory, scratch) else set()


def on_tool_executed(event: Dict[str, Any]) -> None:
    """event_stream listener for `tool_executed`."""
    try:
        # event_stream.emit() delivers flat data (plus _seq/_event keys), not an
        # envelope. Read flat, but keep the old {'payload': {...}} shape working
        # for any plugin/caller that wraps events.
        payload = event.get('payload') or event
        agent_id = payload.get('agent_id')
        if not agent_id or payload.get('has_error'):
            return
        tool_name = payload.get('tool_name')
        if tool_name not in _FILE_TOOLS | _DIR_TOOLS and tool_name != 'bash':
            return
        from models.db import db
        from backend.ephemeral_sessions import is_memory_blocked
        if is_memory_blocked(payload.get('session_id')):
            return
        agent = db.get_agent(agent_id)
        if not agent:
            return
        from backend.agent_runtime.context import _resolve_workspace
        cwd = payload.get('bash_cwd') if tool_name == 'bash' else None
        if not isinstance(cwd, str) or not cwd.startswith('/'):
            cwd = _resolve_workspace(agent)
        dirs = extract_dirs(tool_name, payload.get('tool_args'), cwd, agent_id)
        if dirs:
            db.touch_dirs(agent_id, sorted(dirs))
    except Exception:
        log.warning("path_memory: failed to record dirs", exc_info=True)
