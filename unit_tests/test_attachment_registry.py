"""Tool-level registry checks without chat history or attachment markers."""
import pytest

from backend.agent_factory import ARTIFACT_TOOLS
from backend.tools.registry import ToolRegistry
from models.db import db


def _executor(agent='registry', session='chat'):
    return ToolRegistry().get_real_executor({
        'id': agent, 'agent_id': agent, 'session_id': session,
        'assigned_tool_ids': list(ARTIFACT_TOOLS),
    })


@pytest.fixture
def upload(tmp_path):
    db.create_agent({'id': 'registry', 'name': 'Registry', 'system_prompt': ''})

    def store(name, session='chat'):
        path = tmp_path / name
        path.write_text('persisted content')
        return db.save_attachment('registry', session, name, str(path),
                                  mime_type='text/plain', channel_type='whatsapp')
    return store


def test_find_label_and_reopen_across_turns(upload):
    first = upload('invoice_2025.txt')
    last = upload('other.txt')
    call = _executor()
    page = call('list_attachments', {'limit': 1})
    assert page['attachments'][0]['attachment_id'] == last
    older = call('list_attachments', {'offset': page['next_offset']})
    assert older['next_offset'] is None
    item, = older['attachments']
    assert item['attachment_id'] == first and item['available']
    assert item['name'] == 'invoice_2025.txt' and 'file_path' not in item
    assert call('update_attachment_metadata', {
        'attachment_id': first, 'name': 'Tagihan café', 'description': 'DP 20% Desember',
    })['updated']
    assert call('update_attachment_metadata', {
        'attachment_id': first, 'name': 'Tagihan Café Bali',
    })['updated']
    later = _executor()
    for query in ['CAFÉ', '20%', 'invoice_2025']:
        hit, = later('list_attachments', {'query': query})['attachments']
        assert hit['name'] == 'Tagihan Café Bali'
        assert hit['description'] == 'DP 20% Desember'
        assert hit['attachment_id'] == first
    assert later('list_attachments', {})['attachments'][0]['attachment_id'] == last
    assert 'persisted content' in later('read_attachment', {'attachment_id': first})['result']


def test_registry_is_scoped_and_requires_context(upload):
    aid = upload('private.txt')
    for call in [_executor(session='other'), _executor(agent='other')]:
        assert call('list_attachments', {'session_id': 'chat'})['attachments'] == []
        assert 'error' in call('update_attachment_metadata', {'attachment_id': aid, 'name': 'bad'})
    assert 'error' in _executor(session=None)('list_attachments', {})
    assert db.get_attachment(aid)['display_name'] is None


def test_missing_and_removed_files(upload, tmp_path):
    aid = upload('missing.txt')
    (tmp_path / 'missing.txt').unlink()
    call = _executor()
    assert not call('list_attachments', {})['attachments'][0]['available']
    db.delete_attachment(aid)
    assert call('list_attachments', {})['attachments'] == []


def test_invalid_parameters(upload):
    aid = upload('report.txt')
    call = _executor()
    for args in [{'limit': 0}, {'limit': 100}, {'offset': -1}, {'query': 1}]:
        assert 'error' in call('list_attachments', args)
    for args in [{}, {'name': '  '}, {'description': 'a' * 501}]:
        assert 'error' in call('update_attachment_metadata', {'attachment_id': aid, **args})


def test_registry_migration_keeps_existing_uploads(upload):
    aid = upload('legacy.txt')
    with db._connect() as conn:
        conn.execute('ALTER TABLE attachments DROP COLUMN display_name')
        conn.execute('ALTER TABLE attachments DROP COLUMN description')
    db._init_tables()
    call = _executor()
    hit, = call('list_attachments', {'query': 'LEGACY'})['attachments']
    assert hit['attachment_id'] == aid and hit['name'] == 'legacy.txt'
    assert call('update_attachment_metadata', {'attachment_id': aid, 'description': 'Invoice'})['updated']
    db._init_tables()
    assert db.get_attachment(aid)['description'] == 'Invoice'
