"""
portal_copy — copy files between workspace, portal, and attachment paths.

Supports binary files of any size. Files > 10MB are transferred in the background
with a job_id returned for polling via copy_status.

Source and destination paths can be:
  - Workspace paths (relative or absolute within the agent's workspace)
  - Portal paths (/_portal/<vpath>/...)
  - Attachment paths (/_attachment/<id>) — resolves attachment files from the
    database so they can be copied to remote workplaces or other locations.
"""

import logging
import os
import threading
import time
import uuid

from backend.tools._attachment import is_attachment_path, resolve_attachment_path
from backend.tools._portal import is_portal_path, resolve_portal_path
from backend.tools._workspace import is_self_path, resolve_workspace_path
from backend.tools.lib.transfer_engine import TransferEngine, backend_type_name, _ASYNC_THRESHOLD

try:
    from config import SANDBOX_WORKSPACE as _WORKSPACE_ROOT
except ImportError:
    _WORKSPACE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def _resolve_path(agent, path):
    """Resolve a source or destination path to (backend, real_path).

    Returns (backend, real_path) on success, or (None, error_message) on failure.
    """
    agent_id = (agent or {}).get('id')

    if is_self_path(path):
        return None, "portal_copy does not support /_self/. Use a workspace path and save_artifact."

    if is_attachment_path(path):
        return resolve_attachment_path(agent, path)

    if is_portal_path(path):
        return resolve_portal_path(agent_id, path)

    # Workspace path: resolve through the agent's execution backend
    from backend.tools.lib.exec_backend import registry
    session_id = (agent or {}).get('session_id') or 'default'
    backend = registry.get_backend(session_id, agent)
    real_path = resolve_workspace_path(agent, path, _WORKSPACE_ROOT)
    real_path = backend.resolve_path(real_path)
    return (backend, real_path)


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _run_transfer_job(job_id, engine, src_backend, src_path, dst_backend, dst_path, total_bytes):
    """Background thread target for async transfers."""
    from models.db import db
    db.update_transfer_job(job_id, {'status': 'running'})

    last_update = [0.0]

    def progress_cb(bytes_done):
        now = time.time()
        if now - last_update[0] >= 2:
            db.update_transfer_job(job_id, {'bytes_transferred': bytes_done})
            last_update[0] = now

    try:
        result = engine.copy_file(src_backend, src_path, dst_backend, dst_path,
                                  total_bytes=total_bytes, progress_cb=progress_cb)
        if 'error' in result:
            db.update_transfer_job(job_id, {
                'status': 'failed',
                'error_msg': result['error'],
                'completed_at': _now(),
            })
        else:
            db.update_transfer_job(job_id, {
                'status': 'completed',
                'bytes_transferred': total_bytes,
                'completed_at': _now(),
            })
    except Exception as e:
        db.update_transfer_job(job_id, {
            'status': 'failed',
            'error_msg': str(e),
            'completed_at': _now(),
        })


def execute(agent, args: dict) -> dict:
    source = args.get('source', '').strip()
    destination = args.get('destination', '').strip()

    if not source:
        return {'error': "Missing required argument: 'source'"}
    if not destination:
        return {'error': "Missing required argument: 'destination'"}

    if is_attachment_path(destination):
        return {'error': 'Attachment IDs are read-only.'}

    # Resolve source
    src_backend, src_path = _resolve_path(agent, source)
    if src_backend is None:
        return {'error': src_path}

    # Resolve destination
    dst_backend, dst_path = _resolve_path(agent, destination)
    if dst_backend is None:
        return {'error': dst_path}

    # Verify source exists and get size
    stat = src_backend.file_stat(src_path)
    if not stat.get('exists'):
        return {'error': f'Source file not found: {source}'}
    total_bytes = stat.get('size', 0)

    # A scratchpad may live only in the sandbox namespace. A host-side
    # shutil copy can report success for a completely different file.
    image = source.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')) or is_attachment_path(source)
    if total_bytes <= _ASYNC_THRESHOLD and image and not (
            is_portal_path(source) or is_portal_path(destination)):
        try:
            data = src_backend.cat_file_bytes(src_path).get('bytes')
            if data is None or len(data) != total_bytes:
                return {'error': 'Source read failed or size changed during transfer.'}
            written = dst_backend.write_file_bytes(dst_path, data, create_dirs=True)
            if 'error' in written:
                return written
            check = dst_backend.file_stat(dst_path)
            verified = (check.get('exists') and check.get('size') == total_bytes
                        and dst_backend.cat_file_bytes(dst_path).get('bytes') == data)
            logging.getLogger(__name__).debug(
                'photo copy src=%s dst=%s verified=%s',
                type(src_backend).__name__, type(dst_backend).__name__, verified)
            if not verified:
                return {'error': 'Copy failed destination read-back verification.',
                        'code': 'destination_verification_failed'}
            return {'result': 'success', 'source': source, 'destination': destination,
                    'bytes_copied': total_bytes, 'verified': True}
        except (OSError, RuntimeError):
            return {'error': 'Could not transfer or verify file on the execution backend.'}

    engine = TransferEngine()

    if total_bytes <= _ASYNC_THRESHOLD:
        # Synchronous transfer
        result = engine.copy_file(src_backend, src_path, dst_backend, dst_path,
                                  total_bytes=total_bytes)
        if 'error' in result:
            return result
        return {
            'result': 'success',
            'source': source,
            'destination': destination,
            'bytes_copied': total_bytes,
        }
    else:
        # Async transfer
        from models.db import db
        agent_id = (agent or {}).get('id', '')
        session_id = (agent or {}).get('session_id', 'default')
        job_id = uuid.uuid4().hex[:12]
        db.create_transfer_job({
            'id': job_id,
            'agent_id': agent_id,
            'session_id': session_id,
            'source_path': source,
            'dest_path': destination,
            'source_backend_type': backend_type_name(src_backend),
            'dest_backend_type': backend_type_name(dst_backend),
            'total_bytes': total_bytes,
        })

        thread = threading.Thread(
            target=_run_transfer_job,
            args=(job_id, engine, src_backend, src_path, dst_backend, dst_path, total_bytes),
            daemon=True,
        )
        thread.start()

        size_mb = total_bytes / (1024 * 1024)
        return {
            'result': 'transfer_started',
            'job_id': job_id,
            'total_bytes': total_bytes,
            'message': f'File is {size_mb:.1f}MB — transferring in background. '
                       f'Poll with copy_status(job_id="{job_id}").',
        }
