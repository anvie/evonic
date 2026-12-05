"""Default knowledge-base files shipped with Evonic.

This module is the single source of truth for the KB documents every new agent
receives.  It is imported by:

- ``backend.agent_factory`` (every agent created through the factory),
- ``backend.setup`` (the first super agent created by the setup wizard),
- ``cli.commands.doctor_command`` (``evonic doctor --fix``, which backfills the
  files for agents that predate them; ``./evonic update`` runs it).

The module deliberately has no Flask, database or network imports so it can be
used from the CLI without starting the server.
"""

import os
import shutil
from typing import Dict, Iterable, List, Tuple

__all__ = ["DEFAULT_KB_FILES", "backfill_default_kb"]

#: Default knowledge-base files copied into every new agent, as
#: ``(target_name, source_name_in_defaults_dir)`` pairs.
DEFAULT_KB_FILES: Tuple[Tuple[str, str], ...] = (
    ("evonic.md", "super_agent_kb_evonic.md"),
    ("reminder-and-schedule-creation-rules.md", "reminder-and-schedule-creation-rules.md"),
    ("evonet.md", "evonet.md"),
    ("kanban-task-creation-procedure.md", "kanban-task-creation-procedure.md"),
)


def backfill_default_kb(
    base_dir: str,
    agent_ids: Iterable[str],
    dry_run: bool = False,
) -> List[Dict[str, str]]:
    """Copy missing default KB files into each agent's ``kb/`` directory.

    A file is copied only when its source exists in ``<base_dir>/defaults`` and
    the target file does not exist yet, so user-edited KB files are never
    overwritten.  With ``dry_run=True`` nothing is written and the report lists
    what would be copied.

    Returns a list of ``{"agent_id", "file", "action"}`` entries, where
    ``action`` is ``"copied"`` or ``"would_copy"``.
    """
    defaults_dir = os.path.join(base_dir, "defaults")
    report: List[Dict[str, str]] = []

    for agent_id in agent_ids:
        agent_id = str(agent_id)
        kb_dir = os.path.join(base_dir, "agents", agent_id, "kb")

        for target_name, source_name in DEFAULT_KB_FILES:
            source_path = os.path.join(defaults_dir, source_name)
            target_path = os.path.join(kb_dir, target_name)

            if not os.path.isfile(source_path):
                continue
            if os.path.exists(target_path):
                continue

            report.append({
                "agent_id": agent_id,
                "file": target_name,
                "action": "would_copy" if dry_run else "copied",
            })
            if dry_run:
                continue

            os.makedirs(kb_dir, exist_ok=True)
            shutil.copy2(source_path, target_path)

    return report
