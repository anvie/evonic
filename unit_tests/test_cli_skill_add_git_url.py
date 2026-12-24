"""`evonic skill add <github url>` must pass the URL to `git clone` intact."""

from unittest.mock import MagicMock, patch

import pytest


def _clone_argv(source):
    from cli import commands

    sm = MagicMock()
    sm.install_skill_from_dir.return_value = {"success": True}
    run = MagicMock(return_value=MagicMock(returncode=0, stderr=""))
    with patch.object(commands, "_get_skills_manager", return_value=sm), \
            patch.object(commands.subprocess, "run", run):
        try:
            commands.skill_add(source)
        except SystemExit:
            pass
    assert run.call_count == 1
    return run.call_args.args[0]


@pytest.mark.parametrize(
    "source, expected_url",
    [
        # Names ending in a character of ".git" (t, i, g, .) lost it.
        ("https://github.com/acme/agent", "https://github.com/acme/agent"),
        ("https://github.com/acme/digit.git", "https://github.com/acme/digit"),
        ("git@github.com:acme/agent", "git@github.com:acme/agent"),
        ("git@github.com:acme/config.git", "git@github.com:acme/config"),
        # Already correct before the fix.
        ("https://github.com/acme/skills", "https://github.com/acme/skills"),
        ("https://github.com/acme/skills.git", "https://github.com/acme/skills"),
    ],
)
def test_skill_add_clone_url(source, expected_url):
    argv = _clone_argv(source)
    assert argv[:2] == ["git", "clone"]
    assert argv[2] == expected_url
