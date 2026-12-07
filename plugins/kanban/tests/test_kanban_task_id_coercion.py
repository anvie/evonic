"""
Regression tests: kanban skill tools must accept a numeric task_id.

LLMs regularly emit ``task_id`` as a JSON number even though the schema says
string.  The tools used to call ``.strip()`` on the raw argument, which raised
``AttributeError: 'int' object has no attribute 'strip'``.  See the agent-b
session failure on task 947.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

TOOL_MODULES = [
    "kanban_add_comment",
    "kanban_get_comments",
    "kanban_get_task",
    "kanban_delete_task",
    "kanban_update_status",
    "kanban_update_task",
    "kanban_create_task",
    "kanban_search_tasks",
]


class TestTaskIdCoercionHelpers(unittest.TestCase):
    def test_as_task_id_accepts_int_float_string_and_hash_prefix(self):
        from skills.kanban.backend.tools._args import as_task_id, as_text

        self.assertEqual(as_task_id(947), "947")
        self.assertEqual(as_task_id("947"), "947")
        self.assertEqual(as_task_id(" #947 "), "947")
        self.assertEqual(as_task_id(947.0), "947")
        self.assertEqual(as_task_id(None), "")
        self.assertEqual(as_task_id(""), "")
        self.assertEqual(as_text(123), "123")
        self.assertEqual(as_text(None), "")
        self.assertEqual(as_text(True), "")


class TestKanbanToolsAcceptNumericTaskId(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(self.temp_dir, "test_kanban.db")
        from plugins.kanban.db import KanbanDB
        import plugins.kanban.db as db_module

        self.db = KanbanDB(db_path=db_path)
        self._orig_db = db_module.kanban_db
        db_module.kanban_db = self.db

        # Patch the module-level kanban_db reference in every tool module.
        self._orig_tool_dbs = {}
        for name in TOOL_MODULES:
            mod = __import__(f"skills.kanban.backend.tools.{name}", fromlist=["kanban_db"])
            self._orig_tool_dbs[name] = getattr(mod, "kanban_db", None)
            if hasattr(mod, "kanban_db"):
                mod.kanban_db = self.db

        self.agent = {"id": "agent-b", "parent_id": "", "is_super": True}
        self.task = self.db.create({
            "title": "Numeric task id regression",
            "description": "created by test",
            "status": "pending",
            "priority": "low",
            "assignee": "agent-b",
            "created_at": "2026-12-05T00:00:00+00:00",
            "updated_at": "2026-12-05T00:00:00+00:00",
        })
        self.task_id = self.task["id"]

    def tearDown(self):
        import plugins.kanban.db as db_module

        db_module.kanban_db = self._orig_db
        for name, original in self._orig_tool_dbs.items():
            if original is not None:
                mod = __import__(f"skills.kanban.backend.tools.{name}", fromlist=["kanban_db"])
                mod.kanban_db = original
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _execute(self, name, args):
        mod = __import__(f"skills.kanban.backend.tools.{name}", fromlist=["execute"])
        return mod.execute(self.agent, args)

    def test_add_comment_with_int_task_id(self):
        result = self._execute(
            "kanban_add_comment", {"task_id": self.task_id, "content": "progress note"}
        )
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["comment"]["content"], "progress note")

    def test_add_comment_with_hash_prefixed_string(self):
        result = self._execute(
            "kanban_add_comment", {"task_id": f"#{self.task_id}", "content": "note"}
        )
        self.assertEqual(result["status"], "success", result)

    def test_get_task_with_int_task_id(self):
        result = self._execute("kanban_get_task", {"task_id": self.task_id})
        self.assertNotEqual(result["status"], "error", result)
        self.assertEqual(result["task"]["id"], self.task_id)

    def test_get_comments_with_int_task_id(self):
        self.db.add_comment(self.task_id, "existing", "agent-b")
        result = self._execute("kanban_get_comments", {"task_id": self.task_id})
        self.assertNotEqual(result["status"], "error", result)

    def test_update_status_with_int_task_id(self):
        result = self._execute(
            "kanban_update_status", {"task_id": self.task_id, "status": "in-progress"}
        )
        self.assertEqual(result["status"], "success", result)

    def test_update_task_with_int_task_id(self):
        result = self._execute(
            "kanban_update_task", {"task_id": self.task_id, "priority": "high"}
        )
        self.assertNotEqual(result["status"], "error", result)

    def test_delete_task_with_int_task_id(self):
        result = self._execute("kanban_delete_task", {"task_id": self.task_id})
        self.assertEqual(result["status"], "success", result)
        self.assertIsNone(self.db.get(self.task_id))


if __name__ == "__main__":
    unittest.main()
