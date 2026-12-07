"""Tests for comment throttling: 100/task/10 min and 300/task in total.

The limits are per task and shared by every author. The HTTP route must not be
a bypass, while a logged-in human using the board UI is exempt from the sliding
window but still hits the hard cap.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from flask import Flask

import plugins.kanban.db as db_module
from plugins.kanban import routes
from plugins.kanban.db import KanbanDB

LIMITS = {'limit': 100, 'window_seconds': 600, 'cap': 300}


class _Base(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db = KanbanDB(db_path=os.path.join(self.temp_dir, 'kanban.db'))
        self._orig_db = db_module.kanban_db
        self._orig_routes_db = routes.kanban_db
        db_module.kanban_db = self.db
        routes.kanban_db = self.db
        self._settings_patch = patch(
            'plugins.kanban.db.comment_limit_settings', return_value=dict(LIMITS)
        )
        self._settings_patch.start()

        self.task = self.db.create({
            'title': 'Comment throttling',
            'description': 'test task',
            'status': 'todo',
            'priority': 'low',
            'assignee': 'agent-b',
            'created_at': '2026-12-05T00:00:00+00:00',
            'updated_at': '2026-12-05T00:00:00+00:00',
        })
        self.task_id = self.task['id']

    def tearDown(self):
        self._settings_patch.stop()
        db_module.kanban_db = self._orig_db
        routes.kanban_db = self._orig_routes_db
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # ── helpers ──────────────────────────────────────────────────────────────

    def _insert_comments(self, count, created_at=None, author='agent-b'):
        stamp = created_at or datetime.now(timezone.utc).isoformat()
        rows = [(self.task_id, f'note {i}', author, stamp) for i in range(count)]
        conn = sqlite3.connect(self.db.db_path)
        try:
            conn.executemany(
                'INSERT INTO comments (task_id, content, author, created_at) '
                'VALUES (?, ?, ?, ?)', rows,
            )
            conn.commit()
        finally:
            conn.close()

    def _run_tool(self, content='progress note'):
        from skills.kanban.backend.tools import kanban_add_comment as tool
        original = tool.kanban_db
        tool.kanban_db = self.db
        try:
            return tool.execute(
                {'id': 'agent-b', 'parent_id': '', 'is_super': True},
                {'task_id': self.task_id, 'content': content},
            )
        finally:
            tool.kanban_db = original

    def _client(self):
        app = Flask(__name__)
        app.register_blueprint(routes.create_blueprint())
        return app.test_client()

    def _total(self):
        return self.db.comment_limits(self.task_id)['total']


class TestToolCommentLimits(_Base):
    def test_100th_comment_succeeds_and_101st_is_rejected(self):
        self._insert_comments(99)

        allowed = self._run_tool('one hundredth')
        self.assertEqual(allowed['status'], 'success', allowed)

        blocked = self._run_tool('one hundred and first')
        self.assertEqual(blocked['status'], 'rate_limited', blocked)
        self.assertIn('100 of 100', blocked['message'])
        self.assertIn(f'#{self.task_id}', blocked['message'])
        self.assertGreaterEqual(blocked['retry_after_seconds'], 1)
        self.assertEqual(self._total(), 100)

    def test_tool_result_never_raises_when_throttled(self):
        self._insert_comments(100)
        try:
            result = self._run_tool()
        except Exception as exc:  # pragma: no cover - regression guard
            self.fail(f'tool raised instead of returning a result: {exc!r}')
        self.assertIsInstance(result, dict)
        self.assertEqual(result['status'], 'rate_limited')
        self.assertIn('Do not retry', result['message'])

    def test_comment_older_than_window_is_not_counted(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=601)).isoformat()
        self._insert_comments(100, created_at=old)

        usage = self.db.comment_limits(self.task_id)
        self.assertEqual(usage['total'], 100)
        self.assertEqual(usage['window_count'], 0)

        result = self._run_tool()
        self.assertEqual(result['status'], 'success', result)

    def test_second_author_is_blocked_by_window_filled_by_first(self):
        self._insert_comments(100, author='someone-else')
        result = self._run_tool()
        self.assertEqual(result['status'], 'rate_limited', result)

    def test_300th_comment_succeeds_and_301st_is_rejected(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=3600)).isoformat()
        self._insert_comments(299, created_at=old)

        allowed = self._run_tool('three hundredth')
        self.assertEqual(allowed['status'], 'success', allowed)

        blocked = self._run_tool('three hundred and first')
        self.assertEqual(blocked['status'], 'rate_limited', blocked)
        self.assertIn('300 of 300', blocked['message'])
        self.assertIsNone(blocked['retry_after_seconds'])
        self.assertEqual(self._total(), 300)

    def test_retry_after_shrinks_as_oldest_comment_ages(self):
        base = datetime.now(timezone.utc) - timedelta(seconds=500)
        self._insert_comments(100, created_at=base.isoformat())

        first = self.db.check_comment_limits(self.task_id, now=base + timedelta(seconds=500))
        later = self.db.check_comment_limits(self.task_id, now=base + timedelta(seconds=590))

        self.assertEqual(first['status'], 'rate_limited')
        self.assertEqual(later['status'], 'rate_limited')
        self.assertGreater(first['retry_after_seconds'], later['retry_after_seconds'])
        self.assertEqual(first['retry_after_seconds'], 100)
        self.assertEqual(later['retry_after_seconds'], 10)


class TestRouteCommentLimits(_Base):
    def test_route_returns_429_when_window_is_full(self):
        self._insert_comments(100)
        response = self._client().post(
            f'/api/kanban/tasks/{self.task_id}/comments',
            json={'content': 'agent note'},
            headers={'X-Agent-Id': 'super'},
        )
        self.assertEqual(response.status_code, 429)
        body = response.get_json()
        self.assertEqual(body['status'], 'rate_limited')
        self.assertGreaterEqual(body['retry_after_seconds'], 1)
        self.assertEqual(self._total(), 100)

    def test_human_is_exempt_from_window_but_not_from_cap(self):
        client = self._client()
        self._insert_comments(100)

        # No agent header → human through the board UI: window does not apply.
        response = client.post(
            f'/api/kanban/tasks/{self.task_id}/comments',
            json={'content': 'human note'},
        )
        self.assertEqual(response.status_code, 201, response.get_json())

        # Fill the task to the hard cap, then the human is rejected too.
        self._insert_comments(199, created_at=(
            datetime.now(timezone.utc) - timedelta(seconds=3600)).isoformat())
        self.assertEqual(self._total(), 300)

        response = client.post(
            f'/api/kanban/tasks/{self.task_id}/comments',
            json={'content': 'one too many'},
        )
        self.assertEqual(response.status_code, 429)
        body = response.get_json()
        self.assertEqual(body['status'], 'rate_limited')
        self.assertIsNone(body['retry_after_seconds'])


class TestCommentLimitSettings(unittest.TestCase):
    def test_missing_or_invalid_config_falls_back_to_defaults(self):
        with patch('backend.skills_manager.skills_manager.get_skill_config',
                   return_value={
                       'comment_rate_limit': 'not-a-number',
                       'comment_rate_window_seconds': -5,
                       'comment_task_cap': None,
                   }):
            settings = db_module.comment_limit_settings()
        self.assertEqual(settings, {'limit': 100, 'window_seconds': 600, 'cap': 300})

    def test_config_overrides_defaults(self):
        with patch('backend.skills_manager.skills_manager.get_skill_config',
                   return_value={
                       'comment_rate_limit': 5,
                       'comment_rate_window_seconds': 60,
                       'comment_task_cap': 20,
                   }):
            settings = db_module.comment_limit_settings()
        self.assertEqual(settings, {'limit': 5, 'window_seconds': 60, 'cap': 20})


if __name__ == '__main__':
    unittest.main()
