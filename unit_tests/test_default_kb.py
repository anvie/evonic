"""Unit tests for :mod:`backend.default_kb`.

The shipped default KB documents are the only artefacts every new agent
receives, so these tests pin the contract that:

* every entry in ``DEFAULT_KB_FILES`` points at a file that really exists in
  ``defaults/`` (a rename would otherwise ship an agent without the document),
* the kanban task creation procedure still states the atomic-task principle,
* the backfill used by ``evonic doctor --fix`` (and therefore by
  ``./evonic update``) copies only missing files and never overwrites a
  user-edited KB file,
* the factory, the setup wizard and the doctor all read the same list.
"""

import ast
import os
import shutil
import tempfile
import unittest

from backend.default_kb import DEFAULT_KB_FILES, backfill_default_kb

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROCEDURE_FILE = "kanban-task-creation-procedure.md"


def _read_text(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class ShippedDefaultsTests(unittest.TestCase):
    def test_every_default_source_exists_in_defaults_dir(self):
        defaults_dir = os.path.join(REPO_ROOT, "defaults")
        for target_name, source_name in DEFAULT_KB_FILES:
            path = os.path.join(defaults_dir, source_name)
            self.assertTrue(
                os.path.isfile(path),
                "default KB source missing: defaults/{} (for {})".format(
                    source_name, target_name),
            )

    def test_procedure_is_a_default_kb_file(self):
        targets = [target for target, _source in DEFAULT_KB_FILES]
        self.assertIn(PROCEDURE_FILE, targets)

    def test_procedure_states_atomic_principle(self):
        text = _read_text(os.path.join(REPO_ROOT, "defaults", PROCEDURE_FILE))
        self.assertIn("Atomic tasks with write output", text)
        self.assertIn("No purely read-only tasks", text)
        self.assertIn("Merge read-only work into the write task it serves", text)
        self.assertIn("Atomic first", text)

    def test_procedure_has_frontmatter_description(self):
        text = _read_text(os.path.join(REPO_ROOT, "defaults", PROCEDURE_FILE))
        self.assertTrue(text.startswith("---"), "missing YAML frontmatter")
        self.assertIn("description:", text.split("---")[1])


class SharedListTests(unittest.TestCase):
    def _function_body(self, relative_path, function_name):
        source = _read_text(os.path.join(REPO_ROOT, relative_path))
        body = None
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef) and node.name == function_name:
                body = ast.get_source_segment(source, node)
        self.assertIsNotNone(body, "{}() missing from {}".format(function_name, relative_path))
        return body

    def test_agent_factory_reexports_shared_list(self):
        from backend import agent_factory

        self.assertIs(agent_factory.DEFAULT_KB_FILES, DEFAULT_KB_FILES)

    def test_setup_uses_shared_list(self):
        body = self._function_body("backend/setup.py", "run_setup")
        self.assertIn("from backend.default_kb import DEFAULT_KB_FILES", body)

    def test_doctor_backfills_the_shared_list(self):
        source = _read_text(os.path.join(REPO_ROOT, "cli", "commands.py"))
        self.assertIn("from backend.default_kb import DEFAULT_KB_FILES, backfill_default_kb", source)
        self.assertIn("backfill_default_kb(ROOT", source)


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="default_kb_test_")
        self.defaults_dir = os.path.join(self.tmp, "defaults")
        os.makedirs(self.defaults_dir)
        self.source_content = {}
        for _target_name, source_name in DEFAULT_KB_FILES:
            content = "shipped source for {}".format(source_name)
            self.source_content[source_name] = content
            with open(os.path.join(self.defaults_dir, source_name), "w", encoding="utf-8") as handle:
                handle.write(content)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _kb_dir(self, agent_id):
        return os.path.join(self.tmp, "agents", agent_id, "kb")

    def test_copies_missing_files_only(self):
        agent_id = "fresh_agent"
        report = backfill_default_kb(self.tmp, [agent_id])

        self.assertEqual(len(report), len(DEFAULT_KB_FILES))
        for target_name, source_name in DEFAULT_KB_FILES:
            path = os.path.join(self._kb_dir(agent_id), target_name)
            self.assertTrue(os.path.isfile(path), "missing {}".format(target_name))
            self.assertEqual(_read_text(path), self.source_content[source_name])
        for entry in report:
            self.assertEqual(entry["agent_id"], agent_id)
            self.assertEqual(entry["action"], "copied")

    def test_does_not_overwrite_user_edited_file(self):
        agent_id = "edited_agent"
        os.makedirs(self._kb_dir(agent_id))
        edited_path = os.path.join(self._kb_dir(agent_id), PROCEDURE_FILE)
        with open(edited_path, "w", encoding="utf-8") as handle:
            handle.write("user edited content")

        report = backfill_default_kb(self.tmp, [agent_id])

        self.assertEqual(_read_text(edited_path), "user edited content")
        self.assertNotIn(PROCEDURE_FILE, [entry["file"] for entry in report])
        self.assertEqual(len(report), len(DEFAULT_KB_FILES) - 1)

    def test_dry_run_writes_nothing(self):
        agent_id = "dry_agent"
        report = backfill_default_kb(self.tmp, [agent_id], dry_run=True)

        self.assertEqual(len(report), len(DEFAULT_KB_FILES))
        self.assertTrue(all(entry["action"] == "would_copy" for entry in report))
        self.assertFalse(os.path.exists(self._kb_dir(agent_id)))

    def test_missing_source_is_skipped(self):
        os.remove(os.path.join(self.defaults_dir, PROCEDURE_FILE))

        report = backfill_default_kb(self.tmp, ["agent_x"])

        self.assertNotIn(PROCEDURE_FILE, [entry["file"] for entry in report])
        self.assertFalse(
            os.path.exists(os.path.join(self._kb_dir("agent_x"), PROCEDURE_FILE))
        )

    def test_already_complete_agent_yields_empty_report(self):
        agent_id = "complete_agent"
        backfill_default_kb(self.tmp, [agent_id])
        self.assertEqual(backfill_default_kb(self.tmp, [agent_id]), [])


if __name__ == "__main__":
    unittest.main()
