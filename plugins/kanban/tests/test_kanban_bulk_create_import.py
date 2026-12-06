"""Regression tests for kanban_bulk_create_tasks sibling-tool import (task #959).

Background
----------
``kanban_bulk_create_tasks`` wraps ``kanban_create_task.execute`` for each item
in a batch. It originally loaded the sibling tool by file path with a bare
module name (``spec_from_file_location("kanban_create_task_sibling", ...)``),
which left the loaded module without a ``__package__``. The sibling's
``from ._args import as_text`` then raised::

    ImportError: attempted relative import with no known parent package

The fix uses a plain relative import (the registry always loads skill tools
under the ``skill_tools_kanban.tools.<name>`` package namespace) plus a
defensive fallback that synthesizes a package namespace for non-registry load
paths. These tests cover both load schemes.
"""

import importlib.util
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

_TOOLS_DIR = os.path.abspath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "skills", "kanban", "backend", "tools",
))
_BULK_PATH = os.path.join(_TOOLS_DIR, "kanban_bulk_create_tasks.py")

# Test-local synthetic namespace; distinct from the registry's
# ``skill_tools_kanban`` so we never collide with live sys.modules entries.
_NS = "skill_tools_kanban_regtest"


def _load_bulk_module(mod_name):
    """Load the bulk tool under a synthetic package namespace, like the registry."""
    backend_dir = os.path.dirname(_TOOLS_DIR)

    pkg_name = _NS
    pkg = sys.modules.get(pkg_name)
    if pkg is None:
        pkg = types.ModuleType(pkg_name)
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg
    pkg.__path__ = [backend_dir]

    tools_pkg_name = f"{pkg_name}.tools"
    tools_pkg = sys.modules.get(tools_pkg_name)
    if tools_pkg is None:
        tools_pkg = types.ModuleType(tools_pkg_name)
        tools_pkg.__package__ = tools_pkg_name
        sys.modules[tools_pkg_name] = tools_pkg
    tools_pkg.__path__ = [_TOOLS_DIR]

    spec = importlib.util.spec_from_file_location(f"{tools_pkg_name}.{mod_name}", _BULK_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{tools_pkg_name}.{mod_name}"] = module
    spec.loader.exec_module(module)
    return module


def _load_bulk_module_bare(mod_name):
    """Load the bulk tool with a bare module name (no package context).

    This is the exact condition that triggered the original ImportError:
    the module's ``__package__`` is empty, so relative imports fail and the
    defensive fallback must kick in.
    """
    spec = importlib.util.spec_from_file_location(mod_name, _BULK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestKanbanBulkCreateImport(unittest.TestCase):
    """_single_create() must resolve the sibling tool under both load schemes."""

    def tearDown(self):
        # Drop synthetic namespaces created by these tests.
        for name in list(sys.modules):
            if name == _NS or name.startswith(f"{_NS}.") \
                    or name == "skill_tools_kanban_fallback" \
                    or name.startswith("skill_tools_kanban_fallback."):
                del sys.modules[name]

    def test_registry_style_load_resolves_sibling(self):
        """Under the registry's loading scheme, _single_create() returns execute()."""
        module = _load_bulk_module("kanban_bulk_create_tasks")
        create_one = module._single_create()  # must not raise
        self.assertTrue(callable(create_one))

    def test_bare_name_load_uses_fallback(self):
        """Loaded without a package context, the fallback namespace resolves the sibling."""
        module = _load_bulk_module_bare("kanban_bulk_create_tasks_bare")
        create_one = module._single_create()  # must not raise ImportError
        self.assertTrue(callable(create_one))
        # The fallback must use its own namespace, not the registry's.
        self.assertIn("skill_tools_kanban_fallback.tools.kanban_create_task", sys.modules)

    def test_bulk_execute_validates_args_without_import_error(self):
        """A bulk call path reaches validation without the sibling-import ImportError."""
        module = _load_bulk_module("kanban_bulk_create_tasks_e2e")
        # Invalid args short-circuit before touching the sibling tool; the
        # point is that module load + execute entry work end to end.
        res = module.execute({}, {"tasks": []})
        self.assertEqual(res.get("status"), "error")
        self.assertIn("tasks", res.get("message", ""))

    def test_bulk_path_with_stubbed_sibling_keeps_result_shape(self):
        """The bulk loop works end to end (public behavior unchanged).

        Stubs the resolved sibling execute() so no real DB writes happen,
        then exercises intra-batch depends_on_index resolution and the
        result shape.
        """
        module = _load_bulk_module("kanban_bulk_create_tasks_shape")
        module._single_create()  # resolve the sibling first (must not raise)
        counter = {"n": 0}

        def fake_create(agent, item):
            counter["n"] += 1
            return {"status": "success", "task_id": 100 + counter["n"], "title": item.get("title")}

        module._create_one = fake_create
        res = module.execute({}, {"tasks": [
            {"title": "A"},
            {"title": "B", "depends_on_index": 1},
        ]})
        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("created_count"), 2)
        self.assertEqual(res.get("task_ids"), [101, 102])
        self.assertEqual(res.get("errors"), [])


if __name__ == "__main__":
    unittest.main()