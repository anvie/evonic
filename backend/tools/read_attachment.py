"""Real backend implementation for the read_attachment tool.

Reads user-uploaded file attachments stored under data/attachments/<agent_id>/.
Enforces per-agent isolation, reuses the existing read_file pagination core for
text content, converts documents (PDF and office formats) to Markdown via the
optional anydoc converter (firecrawl-anydoc) when available, and falls back to
a metadata block for opaque binary files.
"""

import json
import mimetypes
import os
from typing import Any, Dict, Optional

from backend.tools.read_file import read_file as _read_text_file


_ATTACHMENTS_ROOT = os.path.join('data', 'attachments')

# Document formats handled by the optional `anydoc` converter
# (firecrawl-anydoc, imports as `anydoc`). When not installed these fall
# back to the metadata block below.
_ANYDOC_EXTS = frozenset({
    '.pdf', '.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt',
    '.odt', '.ods', '.odp', '.rtf', '.epub',
})

_TEXTISH_MIMES = {
    'application/json',
    'application/xml',
    'application/x-yaml',
    'application/yaml',
    'application/csv',
    'application/javascript',
    'application/x-sh',
    'application/sql',
    # Unified diff / patch payloads: browsers commonly send one of these, or no
    # content type at all, when a ``.patch`` file is uploaded.
    'text/x-patch',
    'text/x-diff',
    'application/x-patch',
    'application/x-diff',
}

_TEXTISH_EXTS = {
    '.txt', '.md', '.markdown', '.log',
    '.json', '.jsonl', '.ndjson', '.yaml', '.yml', '.xml', '.csv', '.tsv',
    '.py', '.js', '.ts', '.tsx', '.jsx', '.java', '.go', '.rs',
    '.c', '.cc', '.cpp', '.h', '.hpp', '.rb', '.php', '.kt', '.swift',
    '.html', '.htm', '.css', '.scss', '.sql', '.sh', '.toml', '.ini',
    '.cfg', '.conf', '.env',
    # Patch formats (git am / git apply / `patch -p1` input). They are plain
    # text, so they must be readable inline AND accepted by the upload
    # allowlist, which is derived from this set (see routes/sessions.py).
    '.patch', '.diff',
}


def _is_textish(mime_type: Optional[str], path: str) -> bool:
    """Return True if file is text-like by mime or extension."""
    if mime_type:
        m = mime_type.lower()
        if m.startswith('text/'):
            return True
        if m in _TEXTISH_MIMES:
            return True
    ext = os.path.splitext(path)[1].lower()
    return ext in _TEXTISH_EXTS




def _is_anydoc(mime_type: Optional[str], path: str) -> bool:
    """True for office/document formats handled by the optional anydoc converter."""
    ext = os.path.splitext(path)[1].lower()
    return ext in _ANYDOC_EXTS


def _agent_root(agent_id: str) -> str:
    return os.path.realpath(os.path.join(_ATTACHMENTS_ROOT, agent_id))


def _path_within_agent(path: str, agent_id: str) -> bool:
    """Check that `path` resolves inside the agent's attachments root."""
    real = os.path.realpath(path)
    root = _agent_root(agent_id)
    # Ensure prefix boundary with separator
    if real == root:
        return False
    return real.startswith(root + os.sep)


def _format_metadata(row: Optional[Dict[str, Any]], fallback_path: str,
                     workplace_path: Optional[str] = None) -> str:
    """Return a JSON metadata block for binary attachments."""
    if row:
        meta = {
            'filename': row.get('original_filename') or row.get('filename'),
            'mime_type': row.get('mime_type'),
            'file_type': row.get('file_type'),
            'size_bytes': row.get('size_bytes'),
            'created_at': row.get('created_at'),
            'path': row.get('file_path'),
        }
    else:
        try:
            size = os.path.getsize(fallback_path)
        except OSError:
            size = None
        meta = {
            'filename': os.path.basename(fallback_path),
            'mime_type': None,
            'file_type': None,
            'size_bytes': size,
            'created_at': None,
            'path': fallback_path,
        }
    if workplace_path and workplace_path != meta.get('path'):
        meta['workplace_path'] = workplace_path
    mime = meta.get('mime_type') or mimetypes.guess_type(str(meta.get('path') or ''))[0] or ''
    if mime.startswith('image/') or meta.get('file_type') in ('photo', 'image'):
        # A picture sent with a message is already shown to a vision model in that
        # message; this block is only its file info. Saying "not readable" made
        # models claim they could not see pictures they had been given.
        header = ("[Attachment metadata — image file. If this picture came with a message "
                  "you can already see it there; this block only lists its file details]")
    else:
        header = "[Attachment metadata — binary file, not directly readable as text]"
    return header + "\n\n" + json.dumps(meta, indent=2)


def _read_anydoc_text(host_path: str, offset: int, backend=None, workplace_path=None) -> str:
    """Read and paginate in the environment that holds the staged attachment."""
    from backend.tools import _document

    filename = os.path.basename(host_path)
    path = workplace_path if backend is not None else host_path
    try:
        if backend is None:
            return _document.read_document(path, filename, offset)

        # The execution environment need not have Evonic installed.
        import inspect
        code = inspect.getsource(_document) + (
            f"\nrun({path!r}, {filename!r}, {offset!r})\n"
        )
        result = backend.run_python(code, timeout=30, env={})
        if result.get('exit_code') == 42 and not result.get('error'):
            # Only parse the original authorized upload on the host. The staged
            # copy and any paths returned by the backend are agent-controlled.
            return _document.read_document(host_path, filename, offset, display_path=path)
        if result.get('error') or result.get('exit_code') or not result.get('stdout'):
            detail = result.get('error') or result.get('stderr') or 'No output'
            raise RuntimeError(detail.strip()[-500:])
        return result['stdout'].rstrip('\n')
    except _document.ConverterUnavailable:
        packages = "'firecrawl-anydoc'"
        if backend is not None and filename.lower().endswith('.pdf'):
            packages += " or 'pypdf'"
        location = 'agent environment' if backend is not None else 'Evonic host'
        message = f"Document text extraction unavailable: install {packages} in the {location}"
    except Exception as exc:
        message = f"Document conversion failed: {exc}"
    # A backend path cannot be stat'ed on the host.
    metadata = {'filename': filename, 'file_path': path} if backend is not None else None
    return _format_metadata(metadata, path) + f"\n\n[{message}]"


def execute(agent, args: dict) -> dict:
    """Tool entrypoint. Returns a dict or a string result."""
    agent = agent or {}
    agent_id = agent.get('id') or ''
    if not agent_id:
        return {"error": "Agent context is missing — cannot resolve attachment ownership."}

    attachment_id = args.get('attachment_id')
    raw_path = args.get('path')
    offset = args.get('offset') or 1
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 1

    from models.db import db

    row: Optional[Dict[str, Any]] = None
    resolved_path: Optional[str] = None

    if attachment_id is not None:
        try:
            attachment_id = int(attachment_id)
        except (TypeError, ValueError):
            return {"error": "Invalid attachment_id — must be an integer."}
        row = db.get_attachment(attachment_id)
        if not row:
            return {
                "error": (
                    f"Attachment ID {attachment_id} was not found. Use the numeric "
                    "'Attachment ID' shown in the attachment metadata; do not use "
                    "a session ID or a number inferred from the file path."
                )
            }
        if row['agent_id'] != agent_id and not agent.get('is_super'):
            return {"error": "Access denied — attachment belongs to a different agent."}
        resolved_path = row.get('file_path')
        if not resolved_path or not os.path.isfile(resolved_path):
            return {"error": "Attachment file is missing on disk. It may have been moved by save_artifact, manually deleted, or expired via retention cleanup."}
    elif raw_path:
        # Path-based access: resolve and enforce agent root prefix.
        target_agent_id = agent_id
        if agent.get('is_super'):
            # Super agents may read any agent's attachment by path; still must
            # resolve within data/attachments/<some_agent>/.
            real = os.path.realpath(raw_path)
            root = os.path.realpath(_ATTACHMENTS_ROOT)
            if not real.startswith(root + os.sep):
                return {"error": "Access denied — path is outside the attachments root."}
            resolved_path = real
        else:
            if not _path_within_agent(raw_path, target_agent_id):
                return {"error": "Access denied — path is outside this agent's attachments directory."}
            resolved_path = os.path.realpath(raw_path)
        if not os.path.isfile(resolved_path):
            return {"error": "Attachment file not found at the provided path."}
    else:
        return {"error": "Provide either 'attachment_id' or 'path'."}

    # If the agent operates in a remote workplace (SSH/tunnel/etc.), ensure the
    # attachment file is available on the remote filesystem.  This is needed
    # because _read_text_file routes through the execution backend when the
    # agent has a workplace, and would otherwise fail to find the file.
    try:
        from backend.tools._ensure_workplace_file import prepare_workplace_file
        workplace_path, backend = prepare_workplace_file(resolved_path, agent)
    except (ImportError, RuntimeError) as e:
        return {"error": f"Failed to prepare attachment for workplace: {e}"}

    mime_type = (row or {}).get('mime_type')

    # Dispatch — use the workplace path for operations that route through the
    # execution backend, and the original host path for direct filesystem access.
    assert resolved_path is not None  # guaranteed by the isfile checks above
    if _is_anydoc(mime_type, resolved_path):
        return {"result": _read_anydoc_text(
            resolved_path, offset, backend, workplace_path
        )}

    if _is_textish(mime_type, resolved_path):
        return {"result": _read_text_file(workplace_path, offset=offset)}

    # Binary fallback — metadata only.
    return {"result": _format_metadata(row, resolved_path, workplace_path)}
