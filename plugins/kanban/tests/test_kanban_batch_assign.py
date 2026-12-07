"""Regression coverage for batch assignment and one-notification-per-agent delivery.

A single ``POST /api/kanban/agent/assign`` used to notify the same agent once per
task in the batch, so one click could interrupt an agent with several
``[System/Task]`` messages at once. Each assignment is now capped at one delivery
attempt per agent per request; the remaining tasks stay ``todo`` with their new
assignee and are delivered by the periodic scan, one at a time.
"""

from unittest.mock import MagicMock, patch

from flask import Flask

from plugins.kanban import handler, routes


TASK_991 = {'id': 991, 'title': 'Task 991', 'status': 'todo', 'priority': 'medium'}
TASK_992 = {'id': 992, 'title': 'Task 992', 'status': 'todo', 'priority': 'medium'}
TASK_993 = {'id': 993, 'title': 'Task 993', 'status': 'todo', 'priority': 'medium'}


class _FakeKanbanDB:
    """Minimal in-memory stand-in for the kanban DB used by the assign route."""

    def __init__(self, tasks):
        self.tasks = {str(t['id']): dict(t) for t in tasks}
        self.updates = []
        self.activity = []

    def get(self, task_id):
        task = self.tasks.get(str(task_id))
        return dict(task) if task else None

    def update(self, task_id, fields):
        task = self.tasks.get(str(task_id))
        if not task:
            return None
        task.update(fields)
        self.updates.append((str(task_id), dict(fields)))
        return dict(task)

    def log_task_updated(self, task_id, changes):
        self.activity.append((str(task_id), changes))


class _FakeAgentDB:
    def __init__(self, agent_ids):
        self.agent_ids = set(agent_ids)

    def get_agent(self, agent_id):
        return {'id': agent_id, 'name': agent_id} if agent_id in self.agent_ids else None


def _client():
    app = Flask(__name__)
    app.register_blueprint(routes.create_blueprint())
    return app.test_client()


def _assign(payload, notify_result=None, notify_side_effect=None, agents=('agent-a',)):
    fake_db = _FakeKanbanDB(payload.pop('_tasks', []))
    notify = MagicMock(return_value=notify_result, side_effect=notify_side_effect)
    with (
        patch('plugins.kanban.routes.kanban_db', fake_db),
        patch('models.db.db', _FakeAgentDB(agents)),
        patch.object(handler, '_load_config', return_value={}),
        patch.object(handler, '_notify_agent', notify),
    ):
        response = _client().post('/api/kanban/agent/assign', json=payload)
    return response, fake_db, notify


def test_batch_assign_notifies_an_agent_once_for_three_tasks():
    """The incident: three tasks handed to one agent in one request."""
    response, fake_db, notify = _assign(
        {
            '_tasks': [TASK_991, TASK_992, TASK_993],
            'assignments': [
                {'task_id': 991, 'agent_id': 'agent-a'},
                {'task_id': 992, 'agent_id': 'agent-a'},
                {'task_id': 993, 'agent_id': 'agent-a'},
            ],
        },
        notify_result={'success': True},
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body['success'] is True
    assert body['assigned'] == 3
    assert body['notified'] == 1
    assert notify.call_count == 1
    assert [r['status'] for r in body['results']] == ['notified', 'deferred', 'deferred']
    assert [r.get('reason') for r in body['results']] == [
        None, 'agent_already_notified', 'agent_already_notified',
    ]

    # Deferred tasks keep their assignee and stay 'todo', so the scan retries them.
    for task_id in ('992', '993'):
        assert fake_db.tasks[task_id]['assignee'] == 'agent-a'
        assert fake_db.tasks[task_id]['status'] == 'todo'


def test_batch_assign_notifies_one_task_per_agent_across_agents():
    response, _fake_db, notify = _assign(
        {
            '_tasks': [TASK_991, TASK_992, TASK_993],
            'assignments': [
                {'task_id': 991, 'agent_id': 'agent-a'},
                {'task_id': 992, 'agent_id': 'agent-b'},
                {'task_id': 993, 'agent_id': 'agent-a'},
            ],
        },
        notify_result={'success': True},
        agents=('agent-a', 'agent-b'),
    )

    body = response.get_json()
    assert body['notified'] == 2
    assert notify.call_count == 2
    assert [r['status'] for r in body['results']] == ['notified', 'notified', 'deferred']
    assert body['results'][2]['reason'] == 'agent_already_notified'


def test_batch_assign_reports_failed_delivery_with_the_notifier_reason():
    response, fake_db, _notify = _assign(
        {
            '_tasks': [TASK_991],
            'assignments': [{'task_id': 991, 'agent_id': 'agent-a'}],
        },
        notify_result={'success': False, 'reason': 'no_route'},
    )

    body = response.get_json()
    assert response.status_code == 200
    assert body['assigned'] == 1
    assert body['notified'] == 0
    assert body['results'] == [{
        'task_id': 991,
        'agent_id': 'agent-a',
        'status': 'failed',
        'reason': 'no_route',
    }]
    # The assignment itself is kept: the task is still todo + assigned, so the
    # scan picks it up instead of the user losing the assignment.
    assert fake_db.tasks['991']['assignee'] == 'agent-a'
    assert fake_db.tasks['991']['status'] == 'todo'


def test_batch_assign_maps_busy_to_deferred():
    response, _fake_db, _notify = _assign(
        {
            '_tasks': [TASK_991],
            'assignments': [{'task_id': 991, 'agent_id': 'agent-a'}],
        },
        notify_result={'success': False, 'reason': 'busy'},
    )

    assert response.get_json()['results'][0]['status'] == 'deferred'


def test_batch_assign_does_not_retry_the_same_agent_after_a_failed_attempt():
    """A failed delivery must not let the next task of that agent slip through."""
    response, _fake_db, notify = _assign(
        {
            '_tasks': [TASK_991, TASK_992],
            'assignments': [
                {'task_id': 991, 'agent_id': 'agent-a'},
                {'task_id': 992, 'agent_id': 'agent-a'},
            ],
        },
        notify_result={'success': False, 'reason': 'error'},
    )

    body = response.get_json()
    assert notify.call_count == 1
    assert [r['status'] for r in body['results']] == ['failed', 'deferred']


def test_batch_assign_survives_a_notify_exception_and_continues_the_batch():
    notify = MagicMock(side_effect=RuntimeError('cannot schedule new futures after shutdown'))
    fake_db = _FakeKanbanDB([TASK_991, TASK_992])
    with (
        patch('plugins.kanban.routes.kanban_db', fake_db),
        patch('models.db.db', _FakeAgentDB(('agent-a', ''))),
        patch.object(handler, '_load_config', return_value={}),
        patch.object(handler, '_notify_agent', notify),
    ):
        response = _client().post('/api/kanban/agent/assign', json={
            'assignments': [
                {'task_id': 991, 'agent_id': 'agent-a'},
                {'task_id': 992, 'agent_id': 'agent-a'},
            ],
        })

    body = response.get_json()
    assert response.status_code == 200
    assert body['assigned'] == 2
    assert body['results'][0]['status'] == 'failed'
    assert body['results'][0]['reason'].startswith('error: cannot schedule new futures')
    assert body['results'][1]['status'] == 'deferred'


def test_batch_assign_rejects_unknown_agent_and_missing_task():
    response, _fake_db, notify = _assign(
        {
            '_tasks': [TASK_991],
            'assignments': [
                {'task_id': 991, 'agent_id': 'ghost-agent'},
                {'task_id': 404, 'agent_id': 'agent-a'},
            ],
        },
        notify_result={'success': True},
    )

    body = response.get_json()
    assert body['assigned'] == 0
    assert notify.call_count == 0
    assert body['results'] == [
        {'task_id': 991, 'agent_id': 'ghost-agent', 'status': 'rejected', 'reason': 'unknown_agent'},
        {'task_id': 404, 'agent_id': 'agent-a', 'status': 'rejected', 'reason': 'not_found'},
    ]


def test_batch_assign_collapses_a_repeated_task_id_to_the_last_assignee():
    response, fake_db, notify = _assign(
        {
            '_tasks': [TASK_991],
            'assignments': [
                {'task_id': 991, 'agent_id': 'agent-a'},
                {'task_id': 991, 'agent_id': 'agent-b'},
            ],
        },
        notify_result={'success': True},
        agents=('agent-a', 'agent-b'),
    )

    body = response.get_json()
    assert body['assigned'] == 1
    assert notify.call_count == 1
    assert fake_db.tasks['991']['assignee'] == 'agent-b'


def _todo_scan(tasks, notify_result):
    notify = MagicMock(return_value=notify_result)
    with (
        patch.object(handler, '_load_config', return_value={}),
        patch.object(handler, '_get_kanban_skill_agents', return_value=['agent-a']),
        patch.object(handler, '_load_tasks', return_value=[dict(t) for t in tasks]),
        patch.object(handler, '_notify_agent', notify),
        patch('plugins.kanban.db.kanban_db') as kdb,
    ):
        kdb.has_unmet_dependencies.return_value = False
        results = handler._scan_and_notify()
    return results, notify


def test_todo_scan_makes_one_delivery_attempt_per_agent_per_pass():
    results, notify = _todo_scan(
        [
            dict(TASK_991, assignee='agent-a'),
            dict(TASK_992, assignee='agent-a'),
        ],
        {'success': True},
    )

    assert notify.call_count == 1
    assert results['notified'] == 1
    assert [d.get('reason') for d in results['details']] == [None, 'agent_already_notified']


def test_todo_scan_does_not_cascade_after_a_failed_delivery():
    """Before the fix, a failed notify released the pending state and the scan
    moved straight on to the agent's next task in the same pass."""
    results, notify = _todo_scan(
        [
            dict(TASK_991, assignee='agent-a'),
            dict(TASK_992, assignee='agent-a'),
        ],
        {'success': False, 'reason': 'no_route'},
    )

    assert notify.call_count == 1
    assert results['failed'] == 1
    assert [d.get('reason') for d in results['details']] == ['no_route', 'agent_already_notified']


def test_notify_agent_reports_the_notifier_reason_instead_of_no_session():
    """The route must be able to tell a dead delivery from a deferred one."""
    task = {'id': 991, 'title': 'Task 991', 'priority': 'low', 'description': ''}
    attachment_db = MagicMock()
    attachment_db.get_attachments.return_value = []
    attachment_db.get_active_task_for_agent.return_value = None
    notifier = MagicMock(return_value={'success': False, 'reason': 'no_route'})

    with (
        patch.object(handler, '_agent_has_kanban_skill', return_value=True),
        patch.object(handler, '_is_autopilot', return_value=False),
        patch.object(handler, '_load_config', return_value={'CLEAR_CONTEXT_ON_NEW_TASK': False}),
        patch('plugins.kanban.db.kanban_db', attachment_db),
        patch('backend.agent_runtime.notifier.notify_agent', notifier),
    ):
        result = handler._notify_agent('agent-a', task, 'telegram')

    assert result == {'success': False, 'reason': 'no_route'}


DONE_TASK_71 = {'id': 71, 'title': 'Task 71', 'status': 'done', 'assignee': 'agent-a',
                'completed_at': '2026-08-18T10:00:00', 'priority': 'low'}
DONE_TASK_72 = {'id': 72, 'title': 'Task 72', 'status': 'done', 'assignee': 'agent-a',
                'completed_at': '2026-08-18T10:00:00', 'priority': 'low'}
COMMENT_71 = {'id': 201, 'task_id': 71, 'content': 'Still broken.', 'author': 'owner'}
COMMENT_72 = {'id': 202, 'task_id': 72, 'content': 'Also broken.', 'author': 'owner'}


def test_comment_scan_makes_one_delivery_attempt_per_agent_per_pass():
    """A failed follow-up delivery must not cascade to the same agent's other task."""
    tasks = [dict(DONE_TASK_71), dict(DONE_TASK_72)]
    db = MagicMock()
    db.get_comments_since.side_effect = lambda task_id, *a, **kw: [
        dict(COMMENT_71 if str(task_id) == '71' else COMMENT_72)
    ]
    db.get_attachments_for_comment.return_value = []
    db.get_last_comment_before.return_value = None
    db.get.side_effect = lambda task_id: dict(
        next(t for t in tasks if str(t['id']) == str(task_id)),
        status='in-progress', completed_at=None,
    )
    notify = MagicMock(return_value=False)

    handler._classified_comments.clear()
    try:
        with (
            patch('plugins.kanban.db.kanban_db', db),
            patch.object(handler, '_load_config', return_value={}),
            patch.object(handler, '_get_kanban_skill_agents', return_value=['agent-a']),
            patch.object(handler, '_load_tasks', return_value=tasks),
            patch.object(handler, '_classify_followup', return_value=True),
            patch.object(handler, '_notify_agent_followup', notify),
        ):
            handler._scan_comments_for_followup()
    finally:
        handler._classified_comments.clear()

    assert notify.call_count == 1
    assert 201 not in handler._classified_comments
    assert 202 not in handler._classified_comments
