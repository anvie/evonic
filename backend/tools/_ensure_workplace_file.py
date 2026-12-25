"""
Ensure a host-local file path is accessible in the agent's workspace environment.

If the agent has a workplace_id (SSH/tunnel remote), this helper copies the file
from the host filesystem to the execution backend so the file can be accessed
by other tools (read_file, bash, runpy, etc.) that run inside the remote.

If there is no workplace, the path is returned as-is (it's already accessible).
"""

import hashlib
import os
import re

from backend.tools._workspace import scratch_dir


def _safe_component(value: str, fallback: str) -> str:
    """Return a filesystem-safe path component without changing useful IDs."""
    value = re.sub(r'[^A-Za-z0-9._-]+', '_', str(value or '')).strip('._')
    return value or fallback


def _staging_path(local_path: str, agent: dict) -> str:
    """Return a deterministic agent- and session-scoped backend staging path.

    The name is derived from the source path plus its size and mtime, so the same
    attachment always resolves to the same backend path.  A fresh random name per
    call would duplicate multi-MB payloads on every turn and make the path shown
    to the model differ from the one later reported by other tools.
    """
    agent_id = _safe_component(agent.get('id'), 'default')
    session_id = _safe_component(agent.get('session_id'), 'default')
    filename = _safe_component(os.path.basename(local_path), 'attachment')
    try:
        info = os.stat(local_path)
        fingerprint = f"{os.path.abspath(local_path)}|{info.st_size}|{info.st_mtime_ns}"
    except OSError:
        fingerprint = str(local_path)
    digest = hashlib.sha1(fingerprint.encode('utf-8', 'replace')).hexdigest()[:16]
    return os.path.join(
        scratch_dir(agent_id), 'attachments', session_id,
        f"{digest}_{filename}",
    )


def ensure_workplace_file(local_path: str, agent: dict) -> str:
    """Return a path that is accessible from the agent's execution environment.

    For local agents (no workplace, no sandbox), the host path is returned directly.
    For agents with a workplace_id or sandbox, the file is copied to the execution
    backend and the remote-accessible path is returned.

    Args:
        local_path: Absolute or resolved path on the host filesystem.
        agent: Agent context dict (must contain at least 'id').

    Returns:
        The path as seen by the execution environment (a container path such as
        /workspace/... for Docker).  This is the value that must be handed to the
        model and to other tools — never the host path, which does not exist
        inside the sandbox.

    Raises:
        RuntimeError: If the file cannot be transferred to the remote backend.
    """
    return prepare_workplace_file(local_path, agent)[0]


def prepare_workplace_file(local_path: str, agent: dict):
    """Return the visible path and the exact backend used for staging, if any."""
    from backend.tools.lib.simulation_scope import force_sandbox

    agent = agent or {}
    workplace_id = agent.get('workplace_id')
    sandbox_enabled = agent.get('sandbox_enabled', False)

    # No workplace and no sandbox ─ path is already accessible
    if not workplace_id and not sandbox_enabled and not force_sandbox(agent):
        return local_path, None

    # Path must exist locally before we can transfer it
    if not os.path.isfile(local_path):
        raise RuntimeError(f"File not found on host: {local_path}")

    expected_size = os.path.getsize(local_path)

    # Follow the same session overrides and workplace selection as bash.
    from backend.tools.lib.exec_backend import registry
    backend = registry.get_backend(agent.get('session_id') or 'default', agent)

    # Stage the copy in the execution environment's per-agent scratchpad.
    # The name is content-derived, so repeated calls for the same attachment
    # reuse one path instead of stacking up duplicate copies.
    dest_path = _staging_path(local_path, agent)

    # Resolve path if the backend supports it
    resolved_dest = (
        backend.resolve_path(dest_path)
        if hasattr(backend, 'resolve_path')
        else dest_path
    )

    # Idempotent: skip the transfer when the backend already holds this exact file.
    # Avoids re-streaming multi-MB payloads through `docker exec` on every turn.
    try:
        existing = backend.file_stat(resolved_dest)
    except Exception:
        existing = None
    verify_photo = (expected_size <= 10 * 1024 * 1024 and
                    local_path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')))
    if isinstance(existing, dict) and existing.get('size', -1) == expected_size:
        if not verify_photo:
            return resolved_dest, backend
        with open(local_path, 'rb') as source:
            if backend.cat_file_bytes(resolved_dest).get('bytes') == source.read():
                return resolved_dest, backend

    # Read file bytes from the host filesystem only when a transfer is needed
    with open(local_path, 'rb') as f:
        data = f.read()

    # Write file to the execution backend
    write_result = backend.write_file_bytes(resolved_dest, data, create_dirs=True)
    if 'error' in write_result:
        raise RuntimeError(
            f"Failed to write file to execution backend: {write_result['error']}"
        )

    # Verify file was written correctly
    file_stat = backend.file_stat(resolved_dest)
    if file_stat.get('size', -1) != len(data):
        try:
            backend.delete_file(resolved_dest)
        except Exception:
            pass
        raise RuntimeError(
            f"Size mismatch after transferring {os.path.basename(local_path)}: "
            f"expected {len(data)} bytes, got {file_stat.get('size', -1)} bytes"
        )

    if verify_photo and backend.cat_file_bytes(resolved_dest).get('bytes') != data:
        raise RuntimeError("Staged photo failed read-back verification.")

    # Return the backend-visible path: the host path is meaningless inside the sandbox
    return resolved_dest, backend
