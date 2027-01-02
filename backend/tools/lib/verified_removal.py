"""Closed local Bash subset for deleting one recoverable project lockfile."""
import os
import re
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from backend.tools.lib.exec_backend import truncate

# No shell expansion except an initial ~/ in cd. Reject flags, additional
# commands, redirection, globs and substitutions, even in quoted arguments.
COMMAND = re.compile(
    r'[ \t]*(?:cd[ \t]+(?P<directory>(?:~/|/)?[\w./-]+)[ \t]*&&[ \t]*)?'
    r'rm[ \t]+(?P<name>[a-zA-Z0-9_][\w.-]*)'
    r'(?P<status>[ \t]*&&[ \t]*git[ \t]+status[ \t]+--short)?[ \t]*', re.ASCII)
_LOCKFILES = {'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'Cargo.lock', 'poetry.lock', 'uv.lock'}


@dataclass(frozen=True)
class Removal:
    workspace: Path
    directory: Path
    name: str
    status: bool
    identity: tuple


def _git(directory, *args, timeout=2):
    # Ignore inherited repository overrides, lazy fetching, replace objects,
    # hooks and fsmonitor. Never invoke clean/smudge filters to test equality.
    return subprocess.run(
        ['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
         '-c', 'core.untrackedCache=false', *args],
        cwd=directory, env={'PATH': os.defpath, 'GIT_CONFIG_NOSYSTEM': '1',
                            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_NO_REPLACE_OBJECTS': '1',
                            'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True).stdout


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify(match, context):
    """Return a dispatch plan only for a clean regular file in a local repo."""
    if not match:
        return None
    root = context.get('workspace')
    if (context.get('sandbox_enabled', True) != 0 or context.get('ssh_connected')
            or context.get('workplace_id') or context.get('run_as_user') or context.get('_bash_env_override')
            or not root or match['name'] not in _LOCKFILES):
        return None
    try:
        workspace = Path(root)
        target = match['directory'] or '.'
        if target.startswith('-') or '.git' in Path(target).parts:
            return None
        directory = workspace / Path(target).expanduser()
        if (not workspace.is_absolute() or workspace == Path('/') or '..' in directory.parts
                or not directory.is_relative_to(workspace) or directory.resolve(strict=True) != directory
                or not (directory / '.git').is_dir() or (directory / '.git').is_symlink()):
            return None
        name = match['name']
        path = directory / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 16 * 1024 * 1024:
            return None
        # Require an ordinary index entry, identical to HEAD. A porcelain
        # status alone can conceal assume-unchanged and skip-worktree edits.
        # A custom worktree or filter could redirect Git or run local code
        # during the optional status. Reject those repositories.
        keys = _git(directory, 'config', '--name-only', '--list').splitlines()
        if any(key == b'core.worktree' or key.startswith(b'filter.') for key in keys):
            return None
        entry = _git(directory, 'ls-files', '-v', '--stage', '--', name)
        tree = _git(directory, 'ls-tree', 'HEAD', '--', name)
        blob = re.fullmatch(rb'100644 blob ([0-9a-f]{40}|[0-9a-f]{64})\t' + re.escape(name.encode()) + rb'\n', tree)
        if not blob:
            return None
        oid = blob[1]
        if (entry != b'H 100644 ' + oid + b' 0\t' + name.encode() + b'\n'
                or info.st_mode & 0o111
                or int(_git(directory, 'cat-file', '-s', oid.decode('ascii'))) != info.st_size
                or _git(directory, 'cat-file', 'blob', oid.decode('ascii')) != path.read_bytes()):
            return None
        return Removal(workspace, directory, name, bool(match['status']), _identity(info))
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def execute(plan, backend, script, context, timeout):
    """Recheck at dispatch. Never fall back to executing the original shell."""
    from backend.tools.lib.backends.local_backend import LocalBackend
    start = time.monotonic()
    refused = {'error': 'Lockfile or execution context changed. Run safety checks again.', 'exit_code': -1}
    if (type(backend) is not LocalBackend or backend._run_as_user or Path(backend.bash_cwd) != plan.workspace
            or verify(COMMAND.fullmatch(script), context) != plan):
        return refused
    removed = False
    try:
        fd = os.open(plan.directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _identity(os.stat(plan.name, dir_fd=fd, follow_symlinks=False)) != plan.identity:
                return refused
            os.unlink(plan.name, dir_fd=fd)
            removed = True
        finally:
            os.close(fd)
        output = _git(plan.directory, 'status', '--short', timeout=timeout) if plan.status else b''
        return {'stdout': truncate(output.decode(errors='replace'), 65536), 'stderr': '',
                'exit_code': 0, 'execution_time': round(time.monotonic() - start, 3)}
    except (OSError, subprocess.SubprocessError):
        return {'error': 'Lockfile removed but git status failed.' if removed else 'Lockfile removal failed.',
                'exit_code': -1}
