"""Regression tests for epoch-aware kanban context clearing.

Covers:
- ``apply_epoch_aware_injections``: a message injected with a newer context
  epoch resets the loop's in-memory history to the static system messages and
  only the newest epoch's content survives.
- ``TurnPrefetcher.try_get``: an entry built under a different context epoch is
  rejected (so a pre-clear history is never served after a clear).

The two modules under test depend on the standard library only, so they are
loaded directly by path. Importing ``backend.agent_runtime`` would instantiate
the global ``AgentRuntime`` and start background workers, which this test must
avoid.
"""

import importlib.util
import os
import sys
import unittest

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_module(name, relpath):
    path = os.path.join(_BASE, relpath)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so ``@dataclass`` can resolve the module globals.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_context_epoch = _load_module(
    "_evonic_test_context_epoch", "backend/agent_runtime/context_epoch.py")
_prefetch = _load_module(
    "_evonic_test_prefetch", "backend/agent_runtime/prefetch.py")


class ApplyEpochAwareInjectionsTest(unittest.TestCase):

    def _history(self):
        return [
            {"role": "system", "content": "SYSTEM PROMPT"},
            {"role": "system", "content": "## Current User\nid=u1"},
            {"role": "system", "content": "## Agent State\nplan kanban-1006"},
            {"role": "user", "content": "old task 1006 message"},
            {"role": "assistant", "content": "old task 1006 work"},
            {"role": "user", "content": "old task 1008 message"},
        ]

    def test_newer_epoch_resets_to_static_system_messages(self):
        messages = self._history()
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [(1, "Task #1009 message")], 0, session_id="s1")

        self.assertEqual(parts, ["Task #1009 message"])
        self.assertEqual(epoch, 1)
        self.assertEqual(
            messages,
            [
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "system", "content": "## Current User\nid=u1"},
            ],
            "pre-clear history and dynamic system blocks must be dropped",
        )

    def test_same_epoch_appends_without_reset(self):
        messages = self._history()
        original = list(messages)
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [(0, "steering note")], 0, session_id="s1")

        self.assertEqual(parts, ["steering note"])
        self.assertEqual(epoch, 0)
        self.assertEqual(messages, original)

    def test_missing_epoch_defaults_to_callers_effective_epoch(self):
        # Callers tag queued items with the epoch at inject time; a missing key
        # is treated as the loop's current epoch and must not trigger a reset.
        messages = self._history()
        original = list(messages)
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [(0, "note")], 0, session_id="s1")
        self.assertEqual(parts, ["note"])
        self.assertEqual(messages, original)

    def test_older_epoch_injection_is_dropped(self):
        messages = self._history()
        original = list(messages)
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [(0, "stale from cleared context")], 2, session_id="s1")

        self.assertEqual(parts, [])
        self.assertEqual(epoch, 2)
        self.assertEqual(messages, original)

    def test_only_newest_epoch_content_survives(self):
        messages = self._history()
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [(1, "task A"), (2, "task B")], 0, session_id="s1")

        self.assertEqual(parts, ["task B"])
        self.assertEqual(epoch, 2)

    def test_no_injection_is_a_noop(self):
        messages = self._history()
        original = list(messages)
        parts, epoch = _context_epoch.apply_epoch_aware_injections(
            messages, [], 3, session_id="s1")

        self.assertEqual(parts, [])
        self.assertEqual(epoch, 3)
        self.assertEqual(messages, original)


class PrefetchContextEpochTest(unittest.TestCase):

    def setUp(self):
        self.prefetcher = _prefetch.TurnPrefetcher()
        self.addCleanup(self.prefetcher.shutdown)

    def _entry(self, epoch):
        return _prefetch._PrefetchEntry(
            session_id="s1",
            agent_id="a1",
            messages=[{"role": "system", "content": "prompt"}],
            tools=[],
            system_prompt="prompt",
            agent_context={},
            summary_watermark=None,
            context_epoch=epoch,
        )

    def test_mismatched_epoch_is_rejected_and_evicted(self):
        with self.prefetcher._lock:
            self.prefetcher._cache["s1"] = self._entry(epoch=1)

        entry = self.prefetcher.try_get(
            "s1", summary_watermark=None, context_epoch=2)

        self.assertIsNone(entry)
        with self.prefetcher._lock:
            self.assertNotIn("s1", self.prefetcher._cache)

    def test_matching_epoch_is_served(self):
        with self.prefetcher._lock:
            self.prefetcher._cache["s1"] = self._entry(epoch=2)

        entry = self.prefetcher.try_get(
            "s1", summary_watermark=None, context_epoch=2)

        self.assertIsNotNone(entry)
        self.assertEqual(entry.context_epoch, 2)

    def test_no_epoch_argument_keeps_backward_compatible_behaviour(self):
        with self.prefetcher._lock:
            self.prefetcher._cache["s1"] = self._entry(epoch=7)

        entry = self.prefetcher.try_get("s1", summary_watermark=None)

        self.assertIsNotNone(entry)


if __name__ == "__main__":
    unittest.main()
