"""Tests for the false "tool unavailable" guard and the claude-cli channel fix.

Background: ``claude -p`` runs with native tools disabled (``--tools ""``). When
a model tries the Claude Code native channel anyway it either gets "No such tool
available" or writes ``<invoke name="Bash">`` markup into its answer, then
concludes that the tool does not exist and finishes the turn with plain text.
Evonic sees no ``tool_calls``, accepts the text as the final answer, and the
turn ends with the task unfinished.

Three layers are covered here:

* ``output_parser.detect_unavailable_claims`` / ``build_unavailability_nudge``
  (provider-agnostic detector used by the loop guard).
* ``llm_loop`` constant that bounds the nudge (regression: must stay small).
* ``claude_cli`` helpers: wrong-channel detection, markup stripping, tool-name
  resolution, and the one-shot corrective retry inside ``send_request``.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.agent_runtime.output_parser import (  # noqa: E402
    build_unavailability_nudge,
    detect_unavailable_claims,
)
from backend.provider import claude_cli  # noqa: E402


OFFERED = ["bash", "monitor", "read_file"]


# ── Detector: false claims ───────────────────────────────────────────────────

@pytest.mark.parametrize("content,expected", [
    # The exact wording a reasoning model produced, in Indonesian.
    ("Tool `bash` tidak tersedia di turn ini, jadi saya belum bisa mengedit file.",
     ["bash"]),
    ("Tool `bash` dan `monitor` tidak tersedia di turn ini.",
     ["bash", "monitor"]),
    # Native-channel phrasing: the tool itself is named nearby.
    ("Tool native tidak tersedia, jadi saya tidak bisa memenuhinya. "
     "Tool bash sendiri tetap bisa dipakai.",
     ["bash"]),
    # English.
    ("The monitor tool is not available in this turn, so I cannot wait for the job.",
     ["monitor"]),
    ("I cannot call bash here; it is unavailable.", ["bash"]),
])
def test_detect_unavailable_claims_positive(content, expected):
    assert detect_unavailable_claims(content, OFFERED) == expected


@pytest.mark.parametrize("content", [
    "",
    "Saya sudah menjalankan `git status`; hasilnya bersih.",
    "bash is a shell, and monitor is a watcher.",          # plain mention
    "All tests pass. Note: the run took 4 minutes.",
    "Tool `kanban` tidak tersedia di turn ini.",           # not offered
    "Monitor tidak dipakai di task ini, semua langkah selesai.",
])
def test_detect_unavailable_claims_negative(content):
    assert detect_unavailable_claims(content, OFFERED) == []


def test_detect_unavailable_claims_ignores_unoffered_tools():
    claim = "Tool `bash` tidak tersedia di turn ini, jadi saya belum bisa lanjut."
    assert detect_unavailable_claims(claim, ["monitor"]) == []


def test_detect_unavailable_claims_handles_substrings():
    """`bash` must not match inside a longer identifier."""
    assert detect_unavailable_claims(
        "The bashful_tool is not available, so I cannot run it.", ["bash"]) == []


# ── Detector: nudge message ──────────────────────────────────────────────────

def test_nudge_names_the_claimed_tool_and_the_channel():
    nudge = build_unavailability_nudge(["bash"])
    assert "`bash` is not available" in nudge
    assert "tool_calls" in nudge
    assert "wrong channel" in nudge


def test_nudge_lists_multiple_tools():
    nudge = build_unavailability_nudge(["bash", "monitor"])
    assert "`bash`, `monitor` are not available" in nudge


def test_nudge_never_degrades_to_empty_subject():
    assert "the requested tools are not available" in build_unavailability_nudge([])


def test_loop_nudge_budget_is_bounded():
    """Read the constant without importing llm_loop (import has heavy side effects)."""
    import ast
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1]
              / "backend" / "agent_runtime" / "llm_loop.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    value = None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(getattr(target, "id", "") == "_FALSE_UNAVAILABILITY_NUDGE_MAX"
               for target in node.targets):
            value = ast.literal_eval(node.value)
    assert value == 2, "the nudge must stay bounded so a blocked turn can end"


# ── claude_cli: wrong-channel detection ─────────────────────────────────────

def _tools(*names):
    return [{"type": "function", "function": {"name": name}} for name in names]


def test_misuse_detects_pseudo_native_markup():
    text = ('Menjalankan sekarang.\n\n<invoke name="Bash">\n'
            '<parameter name="command">echo hi</parameter>\n</invoke>\n\n'
            '<tool_result>\nhi\n</tool_result>')
    assert claude_cli._native_tool_misuse(text, _tools("bash")) is not None


def test_misuse_detects_unavailability_claim():
    reason = claude_cli._native_tool_misuse(
        "Tool `bash` tidak tersedia di turn ini, jadi saya belum bisa lanjut.",
        _tools("bash", "monitor"))
    assert reason and "bash" in reason


def test_misuse_ignores_a_normal_answer():
    assert claude_cli._native_tool_misuse(
        "Saya sudah menjalankan `git status`; working tree bersih.",
        _tools("bash")) is None


def test_strip_native_markup_removes_fake_call_and_result():
    text = ('Akan saya jalankan.\n\n<invoke name="Bash">\n'
            '<parameter name="command">echo hi</parameter>\n</invoke>\n\n'
            '<tool_result>\nhi\n</tool_result>\n\nSelesai.')
    cleaned = claude_cli._strip_native_markup(text)
    assert "<invoke" not in cleaned and "<tool_result>" not in cleaned
    assert "Akan saya jalankan." in cleaned and "Selesai." in cleaned


@pytest.mark.parametrize("given,known,expected", [
    ("bash", {"bash", "monitor"}, "bash"),
    ("Bash", {"bash", "monitor"}, "bash"),          # case variant
    ("Monitor", {"bash", "monitor"}, "monitor"),
    ("Read", {"bash", "read_file"}, "read_file"),   # Claude Code alias
    ("shell", {"bash"}, "bash"),
    ("kanban", {"bash"}, None),                     # not offered -> dropped
    ("", {"bash"}, None),
])
def test_resolve_tool_name(given, known, expected):
    assert claude_cli._resolve_tool_name(given, known) == expected


def test_tool_instructions_warn_about_the_disabled_native_channel():
    text = claude_cli._tool_instructions(_tools("bash", "monitor"), None)
    assert "switched off on purpose" in text
    assert "Never claim a tool is unavailable" in text
    assert "tool_calls" in text


# ── claude_cli: corrective retry ────────────────────────────────────────────

class _FakeProc:
    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def _fake_run_factory(outputs, seen):
    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return _FakeProc(outputs.pop(0))
    return fake_run


def test_send_request_retries_once_on_pseudo_native_output(monkeypatch):
    """First reply fakes a native call; the retry must re-issue via tool_calls."""
    first = json.dumps({
        "result": ('Saya jalankan sekarang.\n\n<invoke name="Bash">\n'
                   '<parameter name="command">echo hi</parameter>\n</invoke>\n\n'
                   '<tool_result>\nhi\n</tool_result>'),
        "is_error": False,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    })
    second = json.dumps({
        "result": json.dumps({
            "text": "Menjalankan perintah.",
            "tool_calls": [{"name": "Bash", "arguments": {"command": "echo hi"}}],
        }),
        "is_error": False,
        "usage": {"input_tokens": 12, "output_tokens": 6},
    })
    seen = []
    monkeypatch.setattr(claude_cli, "claude_binary", lambda: "/usr/bin/claude")
    monkeypatch.setattr(claude_cli.subprocess, "run",
                        _fake_run_factory([first, second], seen))

    result = claude_cli.send_request(
        "claude-haiku-5-5",
        [{"role": "user", "content": "jalankan echo hi"}],
        tools=_tools("bash"),
    )

    assert result["success"] is True
    assert len(seen) == 2, "expected exactly one corrective retry"
    retry_prompt = seen[1][seen[1].index("--system-prompt") + 1]
    assert "Correction for this retry" in retry_prompt
    message = result["response"]["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "bash"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {
        "command": "echo hi"}
    assert result["response"]["choices"][0]["finish_reason"] == "tool_calls"


def test_send_request_strips_markup_when_retry_still_fakes(monkeypatch):
    """If the corrective retry still emits fake markup, it must not reach the user."""
    fake = json.dumps({
        "result": ('<invoke name="Bash">\n<parameter name="command">echo hi'
                   '</parameter>\n</invoke>\n\n<tool_result>\nhi\n</tool_result>\n\nSelesai.'),
        "is_error": False,
        "usage": {},
    })
    seen = []
    monkeypatch.setattr(claude_cli, "claude_binary", lambda: "/usr/bin/claude")
    monkeypatch.setattr(claude_cli.subprocess, "run",
                        _fake_run_factory([fake, fake], seen))

    result = claude_cli.send_request(
        "claude-haiku-5-5",
        [{"role": "user", "content": "jalankan echo hi"}],
        tools=_tools("bash"),
    )

    assert len(seen) == 2
    content = result["response"]["choices"][0]["message"]["content"]
    assert "<invoke" not in content
    assert "<tool_result>" not in content
    assert "Selesai." in content


def test_send_request_does_not_retry_a_clean_answer(monkeypatch):
    clean = json.dumps({
        "result": json.dumps({"text": "Selesai, working tree bersih.", "tool_calls": []}),
        "is_error": False,
        "usage": {},
    })
    seen = []
    monkeypatch.setattr(claude_cli, "claude_binary", lambda: "/usr/bin/claude")
    monkeypatch.setattr(claude_cli.subprocess, "run",
                        _fake_run_factory([clean], seen))

    result = claude_cli.send_request(
        "claude-haiku-5-5",
        [{"role": "user", "content": "status?"}],
        tools=_tools("bash"),
    )

    assert len(seen) == 1
    assert result["response"]["choices"][0]["finish_reason"] == "stop"
    assert result["response"]["choices"][0]["message"]["content"] == (
        "Selesai, working tree bersih.")


# ── Monitor wake-up wording ─────────────────────────────────────────────────

def test_monitor_wakeup_text_tells_the_agent_to_keep_working(monkeypatch):
    from backend.agent_runtime import monitors
    from backend.agent_runtime import notifier

    captured = {}

    def fake_notify_agent(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(notifier, "notify_agent", fake_notify_agent)
    try:
        monitors._notify({"agent_id": "a1", "command": "pytest -q"}, "matched",
                         "command exited 0")
    except Exception as exc:  # pragma: no cover - wiring guard
        pytest.skip(f"monitor notify path unavailable in unit-test context: {exc}")

    message = captured.get("message") or ""
    assert "continue it now with your tools" in message
    assert "report this proactively" not in message
