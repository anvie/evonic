from backend.tools import portal_copy
from backend.tools._ensure_workplace_file import ensure_workplace_file


class Sandbox:
    def __init__(self):
        self.files = {}

    def resolve_path(self, path):
        return path.replace('/host/work', '/workspace')

    def file_stat(self, path):
        return {'exists': path in self.files, 'size': len(self.files.get(path, b''))}

    def cat_file_bytes(self, path):
        return {'bytes': self.files.get(path)}

    def write_file_bytes(self, path, data, create_dirs=True):
        self.files[path] = data
        return {'ok': True}


def test_photo_staging_copy_and_false_success(tmp_path, monkeypatch):
    sandbox = Sandbox()
    agent = dict(id='test', session_id='s', workspace='/host/work', sandbox_enabled=True)
    monkeypatch.setattr('backend.tools.lib.exec_backend.registry.get_backend', lambda *a: sandbox)
    photo = tmp_path / 'source.jpg'
    photo.write_bytes(b'jpeg' * 16384)
    path = ensure_workplace_file(str(photo), agent)
    sandbox.files[path] = b'x' * 65536
    assert ensure_workplace_file(str(photo), agent) == path
    args = dict(source=path, destination='/workspace/copy.jpg')
    result = portal_copy.execute(agent, args)
    assert result['verified'] and result['bytes_copied'] == 65536
    assert sandbox.files[args['destination']] == photo.read_bytes()
    sandbox.files[args['destination']] = b'x' * 65536
    sandbox.write_file_bytes = lambda *a, **kw: {'ok': True}
    assert portal_copy.execute(agent, args)['code'] == 'destination_verification_failed'
    for destination in ('/_self/artifacts/photo.jpg', '/_attachment/123'):
        assert 'error' in portal_copy.execute(agent, dict(args, destination=destination))


def test_docker_photo_visible_to_bash(tmp_path, monkeypatch):
    """Exercise the real scratchpad mount and an independent shell consumer."""
    import base64
    from io import BytesIO
    import shutil
    import subprocess
    import uuid

    import pytest
    from PIL import Image
    from backend.tools.lib.exec_backend import registry
    from backend.tools.lib.backends.docker_backend import DockerBackend
    from models.db import db

    if not shutil.which('docker') or subprocess.run(
            ['docker', 'info'], capture_output=True, timeout=10).returncode:
        pytest.skip('Docker daemon unavailable')
    monkeypatch.setattr('backend.tools.lib.backends.docker_backend._startup_sweep', lambda: None)
    session = 'photo-test-' + uuid.uuid4().hex[:10]
    workspace = tmp_path / 'work'
    workspace.mkdir()
    agent = dict(id=session, session_id=session, workspace=str(workspace), sandbox_enabled=True)
    backend = DockerBackend(session, agent_id=session, workspace=str(workspace),
                            artifacts_root=str(tmp_path / 'artifacts'), persistent=False)
    monkeypatch.setattr(registry, 'get_backend', lambda *args: backend)
    photo = tmp_path / 'source.jpg'
    Image.new('RGB', (77, 93), 'blue').save(photo)
    photo_id = db.save_attachment(session, session, photo.name, str(photo), mime_type='image/jpeg')
    try:
        smoke = backend.run_bash('echo ready', 20, {})
        if smoke.get('exit_code') != 0:
            pytest.skip('Docker sandbox image unavailable')
        staged = ensure_workplace_file(str(photo), agent)
        for source in (staged, f'/_attachment/{photo_id}'):
            output = portal_copy.execute(agent, dict(source=source, destination='/workspace/banner.jpg'))
            assert output.get('verified'), output
            # Bare sandbox images need no Pillow. Decode the shell's bytes on the host.
            result = backend.run_bash('base64 /workspace/banner.jpg', 10, {})
            assert result['exit_code'] == 0, result
            data = base64.b64decode(result['stdout'])
            assert data == photo.read_bytes()
            with Image.open(BytesIO(data)) as decoded:
                decoded.load()
                assert decoded.size == (77, 93)
            assert (workspace / 'banner.jpg').read_bytes() == photo.read_bytes()
    finally:
        backend.destroy()
