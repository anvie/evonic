"""
bash — Bash script execution via the active execution backend.

The backend is resolved per-session from the backend registry:
  - Default: DockerBackend (sandboxed Docker container, shared with runpy)
  - If sandbox_enabled=0: LocalBackend (direct host subprocess)
  - If a remote workplace is active: RemoteWorkplaceBackend/SSHBackend (remote server)

New backends (E2B, etc.) plug in without changing this file.
"""

import logging
from typing import Optional

from backend.tools.lib.agent_env import build_agent_env
from backend.tools.lib.exec_backend import registry, validate_env_keys
from backend.tools.lib.shell_path import ensure_path_env

try:
    from backend.tools.lib.safety_pipeline import (
        get_safety_pipeline, should_skip_safety, verdict_provenance,
    )
except ImportError:
    logging.getLogger(__name__).warning("safety_pipeline unavailable — safety checks disabled for bash tool")
    get_safety_pipeline = None
    should_skip_safety = lambda agent: True
    verdict_provenance = lambda safety: {}

try:
    from backend.tools.lib.heuristic_safety import check_root_filesystem_scan
except ImportError:
    check_root_filesystem_scan = lambda script: None

try:
    from backend.tools.lib.polling_guard import check_poll_budget, check_polling_wait
except ImportError:
    check_polling_wait = lambda script: None
    check_poll_budget = lambda script, agent_id, session_id: None

try:
    from backend.tools.lib.monitor_read_guard import check_monitored_read
except ImportError:
    check_monitored_read = lambda script, agent, session_id: None


def _get_long_running_setting() -> bool:
    """Check whether the long-running command guard is enabled.

    Priority: env var LR_GUARD_DISABLED=1 force-disables it (config.py).
    Otherwise, falls back to the 'long_running_guard_enabled' DB setting
    (defaults to '1' = enabled).
    """
    import config as _cfg
    if not _cfg.LONG_RUNNING_GUARD_ENABLED:
        return False
    try:
        from models.db import db
        val = db.get_setting('long_running_guard_enabled', '1')
        return val == '1'
    except Exception:
        return True


def _root_fs_scan_guard_enabled() -> bool:
    """Check whether the root filesystem scan guard is enabled.

    Priority: env var RFS_GUARD_DISABLED=1 force-disables it (config.py).
    Otherwise, falls back to the 'root_fs_scan_guard_enabled' DB setting
    (defaults to '1' = enabled; toggled in System > Settings UI).
    Fails safe to True when config or the database cannot be read.
    """
    try:
        import config as _cfg
        if not _cfg.ROOT_FS_SCAN_GUARD_ENABLED:
            return False
    except Exception:
        return True
    try:
        from models.db import db
        val = db.get_setting('root_fs_scan_guard_enabled', '1')
        return val == '1'
    except Exception:
        return True


def _polling_guard_enabled() -> bool:
    """Check whether the polling/wait guard is enabled.

    Priority: env var POLL_GUARD_DISABLED=1 force-disables it (config.py).
    Otherwise, falls back to the 'polling_guard_enabled' DB setting
    (defaults to '1' = enabled; toggled in System > Settings UI).
    Fails safe to True when config or the database cannot be read.
    """
    try:
        import config as _cfg
        if not _cfg.POLLING_GUARD_ENABLED:
            return False
    except Exception:
        return True
    try:
        from models.db import db
        val = db.get_setting('polling_guard_enabled', '1')
        return val == '1'
    except Exception:
        return True


def _monitor_read_guard_enabled() -> bool:
    """Check whether the monitor-aware read guard is enabled.

    Two switches, both must allow the guard:

    1. env kill switch MONITOR_READ_GUARD_DISABLED=1 (config.py), and
    2. the `polling_guard_enabled` DB setting (System > Settings UI).

    The DB setting is shared with the polling/wait guard on purpose: an operator
    who silenced polling nudges does not expect a different refusal from the same
    family. Fails safe to True when config or the database cannot be read.
    """
    try:
        import config as _cfg
        if not getattr(_cfg, 'MONITOR_READ_GUARD_ENABLED', True):
            return False
    except Exception:
        pass
    return _polling_guard_enabled()


def _update_decim_disposition(event_id, result=None, disposition=None):
    """Record the lifecycle outcome on the matching Decim telemetry event.

    The event id is produced by the safety pipeline and kept internal; it is
    never returned to the tool caller.  ``disposition`` may be passed explicitly
    (blocked/approval_requested); otherwise it is derived from the backend
    ``result`` (executed/execution_failed).  Failures here never affect execution.
    """
    if not event_id:
        return
    try:
        from backend.services import decim_safety_telemetry
        if disposition is None:
            data = result or {}
            failed = bool(data.get('error')) or data.get('exit_code', 0) != 0
            disposition = 'execution_failed' if failed else 'executed'
        decim_safety_telemetry.update_disposition(event_id, disposition)
    except Exception:
        pass


def execute(agent: dict, args: dict) -> dict:
    action = args.get('action', 'run')
    session_id = (agent or {}).get('session_id') or 'default'
    # The monitor tool is auto-assigned wherever bash is (see
    # backend/agent_runtime/tool_assignment.py). Read the live assignment so a
    # hint never points at a tool the authorization guard will reject.
    monitor_available = 'monitor' in set((agent or {}).get('assigned_tool_ids') or [])

    if action == 'destroy':
        sandbox_enabled = (agent or {}).get('sandbox_enabled', 1)
        # Only destroy Docker containers; SSH/other backends ignore this
        if not sandbox_enabled:
            return {'status': 'ok', 'message': 'Sandbox disabled; nothing to destroy.'}
        backend = registry.get_backend(session_id, agent)
        return backend.destroy()

    if action != 'run':
        return {'error': f"Unknown action: {action!r}. Use 'run' or 'destroy'."}

    script = args.get('script') or args.get('command')
    if not script:
        return {'error': "Missing required argument: 'script'"}

    # ------------------------------------------------------------------
    # Long-running command guard (detect build commands, suggest tmux/screen)
    # Can be disabled globally via LR_GUARD_DISABLED=1 env var or the
    # long_running_guard_enabled DB setting (toggled in System > Settings UI).
    # ------------------------------------------------------------------
    from backend.tools.lib.long_running_guard import check_long_running

    _guard_enabled = _get_long_running_setting()
    if not _guard_enabled:
        lr = None
    else:
        lr = check_long_running(script)

    if lr:
        if monitor_available:
            wait_hint = (
                "If the outcome matters, call the `monitor` tool on the job_id "
                "returned by that bash call and you will be told once, when "
                "your condition is met. Either way do NOT poll in a loop. "
            )
        else:
            wait_hint = (
                "The `monitor` tool is not available to you: check progress with "
                "a short wait (sleep 9 or less) plus a capture call. Never a long "
                "blocking sleep, and never a polling loop without a result. "
            )
        return {
            'error': (
                f"BLOCKED: Long-running command detected ({lr['matched_command']}). "
                f"Do NOT retry the command directly — it will be blocked again.\n\n"
                f"REQUIRED: Copy and execute this exact script as your next bash call:\n"
                f"```\n{lr['run_script']}\n```\n\n"
                f"It runs unwatched — nothing will notify you when it finishes. "
                + wait_hint
                + f"To peek at output: {lr['monitor_script']}"
            ),
        }

    # ------------------------------------------------------------------
    # Monitor-aware read guard (deterministic, no script-text heuristics).
    # If this agent+session already has an active monitor on a log file or a
    # background job, a script whose *entire* content is a read-only poll of
    # that target is refused: the monitor resumes the session exactly once with
    # the result, so re-reading cannot reveal anything new. The decision comes
    # from the monitor registry (which target is watched, until when), not from
    # guessing whether the script "looks like" a poll — in the incident that
    # motivated this guard 0 of 28 real build-status reads scored as poll-mode.
    # Conservative by construction: any unrecognised command, write, grouping or
    # backgrounding makes the script real work and it runs normally. Switches:
    # MONITOR_READ_GUARD_DISABLED=1 (config.py) and, shared with the polling
    # guard, the `polling_guard_enabled` DB setting. `_skip_safety` still wins.
    # ------------------------------------------------------------------
    if _monitor_read_guard_enabled() and not should_skip_safety(agent):
        _mr = check_monitored_read(script, agent, session_id)
        if _mr:
            return _mr

    # ------------------------------------------------------------------
    # Polling/wait guard (performance concern: inline waits stall the turn).
    # Rejects scripts whose worst-case blocking wait exceeds 10 seconds: a
    # long `sleep`, a `sleep` inside a for/while/until loop, cumulative
    # sleeps, and unevaluable `sleep $VAR` durations. Same independence as
    # the root-fs scan guard: it fires for ALL agents — including super
    # agents and agents with safety_checker_enabled=0 — because a stalled
    # turn is a hazard regardless of trust. Its own switch: POLL_GUARD_DISABLED=1
    # env var force-disables it; otherwise the polling_guard_enabled DB
    # setting (System > Settings) applies. Auto-rejected (no approval prompt)
    # with a recommendation to use the `monitor` tool instead. We still
    # honour `_skip_safety` (post-approval re-execution).
    # ------------------------------------------------------------------
    if _polling_guard_enabled() and not should_skip_safety(agent):
        _pw = check_polling_wait(script)
        if _pw:
            if monitor_available:
                _pw_hint = (
                    "Do not block the turn to wait for an operation. Use the "
                    "`monitor` tool instead — it checks in the background and "
                    "notifies you exactly once when the condition is met:\n"
                    "- Background job from a previous bash call: monitor(action=\"attach\", "
                    "target={\"job_id\": \"<job_id>\"}, when={\"on_exit\": true})\n"
                    "- Log file completion: monitor(action=\"attach\", "
                    "target={\"log_file\": \"/path/to/file.log\"}, "
                    "when={\"log_match\": \"DONE\"})\n"
                    "- Health/condition check: monitor(action=\"attach\", "
                    "when={\"shell\": \"<command that exits 0 when ready>\"})\n\n"
                    "A single short wait (sleep 9 or less) followed by one "
                    "capture call is still allowed for a quick peek — never "
                    "in a loop, and never summing above 10 seconds."
                )
            else:
                _pw_hint = (
                    "The `monitor` tool is not available to you: check progress "
                    "with a single short wait (sleep 9 or less) plus one capture "
                    "call. Never a polling loop, and never a total wait above "
                    "10 seconds."
                )
            return {
                'error': (
                    f"REJECTED: Polling wait detected — {_pw['reason']}. "
                    f"Do NOT retry it, it will be rejected again.\n\n"
                    + _pw_hint
                ),
                'level': 'dangerous',
                'score': _pw['score'],
                'reasons': [_pw['reason']],
                'blocked_patterns': ['polling_wait'],
                '_safety': {
                    'source': 'guard', 'mode': 'polling_wait', 'level': 'dangerous',
                    'decision': 'block', 'model_decision': None, 'confidence': None,
                    'event_id': None,
                    'blocked_patterns': ['polling_wait'],
                    'reasons': [_pw['reason']][:4],
                },
            }

        # Target-keyed budget: the per-script check above is stateless, so a
        # session could chain legal single calls (`sleep 9; cat marker.log`,
        # then `cat marker.log`, ...) into a polling loop. The guard counts
        # poll-mode calls per watched target (log path / pid / tmux pane /
        # directory) and refuses the third consecutive poll of the same one.
        # Unrelated work does NOT reset that counter — interleaving real work
        # with polling is the normal shape of agent behaviour, and treating it
        # as a reset is what let the incident session poll 28 times unnoticed.
        # The count is cleared when the wait resolves (pid gone, target
        # changed, monitor fired/detached) or after a POLL_TARGET_BURST_GAP_
        # SECONDS quiet period for that target.
        _poll_agent_id = (agent or {}).get('agent_id') or (agent or {}).get('id') or ''
        _pb = check_poll_budget(script, _poll_agent_id, session_id)
        if _pb:
            _pb_calls = _pb.get('poll_calls') or 0
            _pb_target = _pb.get('target') or 'this target'
            if monitor_available:
                _pb_hint = (
                    "The `monitor` tool already covers this wait: repeated "
                    "polling cannot advance the work, it only burns turns. "
                    "Stop polling and return control now — attach a monitor "
                    "and answer the user:\n"
                    "- Background job from an earlier bash call: "
                    "monitor(action=\"attach\", target={\"job_id\": \"<job_id>\"}, "
                    "when={\"on_exit\": true})\n"
                    "- Log file completion: monitor(action=\"attach\", "
                    "target={\"log_file\": \"/path/to/file.log\"}, "
                    "when={\"log_match\": \"DONE\"})\n"
                    "- Custom condition: monitor(action=\"attach\", "
                    "when={\"shell\": \"<command that exits 0 when ready>\"})\n"
                    "If the job already finished, read its output once, write "
                    "the result down, and finish your answer."
                )
            else:
                _pb_hint = (
                    "The `monitor` tool is not available to you: stop polling "
                    "and return control. Answer with what you know — the "
                    "background work keeps running and can be checked in a "
                    "later turn. Do not retry this poll."
                )
            return {
                'error': (
                    f"REJECTED: Polling loop detected — you have polled "
                    f"`{_pb_target}` {_pb_calls} times in a row. Do NOT retry "
                    f"this call; it will be rejected again.\n\n" + _pb_hint
                ),
                'level': 'dangerous',
                'score': _pb['score'],
                'reasons': [_pb['reason']],
                'blocked_patterns': ['polling_wait'],
                '_safety': {
                    'source': 'guard', 'mode': 'polling_wait',
                    'level': 'dangerous', 'decision': 'block',
                    'model_decision': None, 'confidence': None,
                    'event_id': None,
                    'blocked_patterns': ['polling_wait'],
                    'reasons': [_pb['reason']][:4],
                },
            }

    # ------------------------------------------------------------------
    # Root filesystem scan guard (performance concern, e.g. `find /`, `tree /`).
    # Independent of the safety pipeline on purpose: it fires for ALL agents —
    # including super agents and agents with safety_checker_enabled=0 — because a
    # full-root scan is a performance hazard regardless of trust. It therefore has its
    # own switch (RFS_GUARD_DISABLED=1 env var force-disables it; otherwise the
    # root_fs_scan_guard_enabled DB setting toggled in System > Settings applies),
    # NOT the per-agent safety checker toggle. The scan is auto-rejected (no approval
    # prompt) so the agent falls back to a scoped search instead of stalling the turn.
    # We still honour `_skip_safety` (set on the post-approval re-execution) so a
    # script a human already approved runs as approved.
    # ------------------------------------------------------------------
    if _root_fs_scan_guard_enabled() and not should_skip_safety(agent):
        _rfs = check_root_filesystem_scan(script)
        if _rfs:
            return {
                'error': (
                    "REJECTED: Root filesystem scan (`find /`, `tree /`) is not allowed — "
                    "it walks the entire filesystem and can stall the turn. "
                    "Do NOT retry it, it will be rejected again.\n\n"
                    "Explore another way instead:\n"
                    "- Scope the search to a likely directory (e.g. the working "
                    "directory, $HOME, /etc, /usr/local, /opt, /var/log).\n"
                    "- Limit depth, e.g. `find /etc -maxdepth 3 -name '*.conf'` or "
                    "`ls -la /` to see top-level directories first.\n"
                    "- Use targeted lookups: `which <cmd>`, `command -v <cmd>`, "
                    "`locate <name>` (if available), or `grep -rl <text> <dir>`."
                ),
                'level': 'dangerous',
                'score': _rfs['score'],
                'reasons': _rfs['reasons'],
                'blocked_patterns': _rfs['blocked_patterns'],
                '_safety': {
                    'source': 'guard', 'mode': 'root_fs_scan', 'level': 'dangerous',
                    'decision': 'block', 'model_decision': None, 'confidence': None,
                    'event_id': None,
                    'blocked_patterns': list(_rfs['blocked_patterns'])[:6],
                    'reasons': list(_rfs['reasons'])[:4],
                },
            }

    # ------------------------------------------------------------------
    # HMADS safety check (pipeline: system rules + custom user rules)
    # ------------------------------------------------------------------
    if get_safety_pipeline is not None and not should_skip_safety(agent) and agent.get('safety_checker_enabled', 1) and not agent.get('is_super'):
        context = {**agent, '_bash_env_override': True} if args.get('env') else agent
        safety = get_safety_pipeline().check(script, tool_type='bash', agent_context=context)
    else:
        safety = {'level': 'safe', 'score': 0, 'reasons': [], 'blocked_patterns': [], 'approval_info': {}}

    # Decim Safety correlation id (internal only; never returned to the caller).
    _decim_event_id = (safety.get('decim_safety') or {}).get('event_id')
    # Compact, UI-safe provenance for the chat timeline.  The LLM loop pops it
    # before the result reaches the model or the user-visible output.
    _safety_prov = verdict_provenance(safety)

    if safety['level'] == 'dangerous':
        # A block that never reached Decim still has to be recorded: without it
        # the refusal is invisible and the positive class can never accumulate.
        if _decim_event_id is None and get_safety_pipeline is not None:
            _decim_event_id = get_safety_pipeline().record_refusal(
                script, tool_type='bash', agent_context=agent, verdict=safety)
        _update_decim_disposition(_decim_event_id, None, 'blocked')
        return {
            'error': 'Execution blocked by heuristic safety system',
            'level': 'dangerous',
            'score': safety['score'],
            'reasons': safety['reasons'],
            'blocked_patterns': safety['blocked_patterns'],
            '_safety': _safety_prov,
        }

    if safety['level'] == 'requires_approval':
        # Same reasoning as the block path: an escalation raised by the rules
        # alone is still a high-stakes attempt worth keeping.
        if _decim_event_id is None and get_safety_pipeline is not None:
            _decim_event_id = get_safety_pipeline().record_refusal(
                script, tool_type='bash', agent_context=agent, verdict=safety)
        _update_decim_disposition(_decim_event_id, None, 'approval_requested')
        return {
            'error': 'Script requires manual approval before execution',
            'level': 'requires_approval',
            'score': safety['score'],
            'reasons': safety['reasons'],
            'blocked_patterns': safety['blocked_patterns'],
            'approval_info': safety['approval_info'],
            '_safety': _safety_prov,
        }

    if safety['level'] == 'warning':
        print(f'[bash] WARNING: Script flagged as suspicious (score={safety["score"]}): {safety["reasons"]}')

    raw_timeout = args.get('timeout', 60)
    try:
        timeout = max(1, min(int(raw_timeout), 300))
    except (TypeError, ValueError):
        timeout = 60

    env = args.get('env') or {}
    if not isinstance(env, dict):
        return {'error': "'env' must be an object (dict) of string key-value pairs.",
                '_safety': _safety_prov}

    # Auto-inject agent variables as environment variables (base layer).
    # LLM-specified env takes priority over agent variables.
    env = {**build_agent_env(agent), **env}

    env, err = validate_env_keys(env)
    if err:
        return {'error': err, '_safety': _safety_prov}

    # ------------------------------------------------------------------
    # Dispatch to active backend
    # ------------------------------------------------------------------
    backend = registry.get_backend(session_id, agent)
    # SSH/Evonet backends run `bash -s`, which never sources ~/.profile or
    # ~/.bashrc: resolve the host's real PATH once (see lib/shell_path.py).
    env = ensure_path_env(agent, backend, env)
    if safety.get("_verified_removal"):
        from backend.tools.lib.verified_removal import execute as execute_removal
        result = execute_removal(safety["_verified_removal"], backend, script, context, timeout)
    else:
        result = backend.run_bash(safety.get("_guarded_code", script), timeout, env)

    # Best-effort lifecycle disposition for Decim telemetry (internal only).
    _update_decim_disposition(_decim_event_id, result)

    # Identify background spawns so the agent can attach a monitor to them.
    # Registration is silent — nothing watches or notifies on its own.
    try:
        job = _track_background_spawn(session_id, script, result, agent)
        if job:
            result['background_job'] = {
                'job_id': job.job_id,
                'log_file': job.log_file,
                'kind': job.kind,
                'hint': (('Running unwatched. Call monitor(action="attach", '
                          f'target={{"job_id": "{job.job_id}"}}, when={{...}}) '
                          'if you need to be told when something happens.')
                         if monitor_available else
                         ('Running unwatched, and the monitor tool is not available '
                          'to you: check progress with a short wait (sleep 9 or '
                          'less) plus a capture call, not a long blocking sleep.')),
            }
    except Exception:
        pass  # Never let job tracking break command execution

    # Provenance travels out-of-band: the LLM loop pops `_safety` before the
    # result is serialized for the model or the user.
    if isinstance(result, dict):
        result['_safety'] = _safety_prov
        cwd = getattr(backend, 'bash_cwd', None)
        if isinstance(cwd, str):
            result['_bash_cwd'] = cwd
    return result


def _track_background_spawn(session_id: str, script: str, result: dict,
                            agent: Optional[dict] = None):
    """Register a background spawn after successful execution.

    Handles both long_running_guard wrapper scripts (BYPASS_MARKER) and the
    agent's own tmux/screen/nohup spawns. Only fires when the spawning script
    itself succeeded — a failed spawn has nothing to track. Returns the
    BackgroundJob, or None when the script did not spawn anything.
    """
    if result.get('error') or result.get('exit_code', 0) != 0:
        return None

    from backend.agent_runtime.background_jobs import (
        parse_wrapper_script, parse_manual_spawn, background_jobs,
        snapshot_backend_ctx)

    # Capture which sandbox this ran in so a monitor attached later polls the
    # SAME one (its persisted schedule only has agent_id and would otherwise
    # resolve — or recreate — a different sandbox).
    backend_ctx = snapshot_backend_ctx(agent or {})

    _spawn = parse_wrapper_script(script) or parse_manual_spawn(script)
    if not _spawn:
        return None
    return background_jobs.register(session_id, backend_ctx=backend_ctx, **_spawn)


# ---------------------------------------------------------------------------
# Self-tests (run with: python3 -m backend.tools.bash)
# ---------------------------------------------------------------------------

def test_execute():
    import shutil
    import subprocess

    try:
        import pytest as _pytest
        _skip = _pytest.skip
    except ImportError:
        def _skip(msg):
            print(f'SKIP: {msg}')

    if not shutil.which('docker'):
        _skip('docker not found in PATH')
        return

    check = subprocess.run(['docker', 'info'], capture_output=True, timeout=10)
    if check.returncode != 0:
        _skip('docker daemon not reachable')
        return

    agent = {'session_id': 'test-bash-self-test'}
    passed = 0

    # Smoke check: verify Docker sandbox is functional before running full suite
    print('Test 0: Docker sandbox smoke check')
    r = execute(agent, {'script': 'echo "smoke"'})
    if r.get('error') or r.get('exit_code') != 0:
        execute(agent, {'action': 'destroy'})
        _skip(f'Docker sandbox not functional in this environment: {r}')
        return
    passed += 1

    print('Test 1: Basic script execution')
    r = execute(agent, {'script': 'echo "hello world"'})
    assert r.get('exit_code') == 0, r
    assert 'hello world' in r['stdout'], r
    passed += 1

    print('Test 2: Multi-line script')
    r = execute(agent, {'script': 'x=42\necho "x=$x"'})
    assert r.get('exit_code') == 0, r
    assert 'x=42' in r['stdout'], r
    passed += 1

    print('Test 3: Session persistence via filesystem')
    execute(agent, {'script': 'echo "persistent" > /tmp/bash_flag.txt'})
    r = execute(agent, {'script': 'cat /tmp/bash_flag.txt'})
    assert r.get('exit_code') == 0, r
    assert 'persistent' in r['stdout'], r
    passed += 1

    print('Test 4: Shared container with runpy — bash reads file written by Python')
    from backend.tools import runpy
    runpy.execute(agent, {'code': 'open("/tmp/cross_tool.txt","w").write("from_python")'})
    r = execute(agent, {'script': 'cat /tmp/cross_tool.txt'})
    assert r.get('exit_code') == 0, r
    assert 'from_python' in r['stdout'], r
    passed += 1

    print('Test 5: Non-zero exit code on failure')
    r = execute(agent, {'script': 'exit 1'})
    assert r.get('exit_code') == 1, r
    passed += 1

    print('Test 6: Stderr captured')
    r = execute(agent, {'script': 'echo "err msg" >&2'})
    assert r.get('exit_code') == 0, r
    assert 'err msg' in r['stderr'], r
    passed += 1

    print('Test 7: Timeout enforcement')
    # Start this independent wait with a fresh budget after the file probes.
    from backend.tools.lib.polling_guard import reset_poll_budget
    reset_poll_budget('', agent['session_id'])
    r = execute(agent, {'script': 'sleep 8', 'timeout': 2})
    assert 'timed out' in r.get('error', '').lower() or r.get('exit_code', 0) != 0, r
    passed += 1

    print('Test 8: Environment variables injected')
    r = execute(agent, {'script': 'echo "$MY_VAR"', 'env': {'MY_VAR': 'hello123'}})
    assert r.get('exit_code') == 0, r
    assert 'hello123' in r['stdout'], r
    passed += 1

    print('Test 9: Invalid env key rejected')
    r = execute(agent, {'script': 'echo x', 'env': {'bad key!': 'v'}})
    assert 'error' in r, r
    passed += 1

    print('Test 10: Missing script returns error')
    r = execute(agent, {})
    assert 'error' in r, r
    passed += 1

    print('Test 11: /workspace is mounted and accessible')
    # An agent without a workspace gets an empty private dir, so create a file to count.
    r = execute(agent, {'script': 'touch /workspace/.selftest && ls -A /workspace | wc -l'})
    assert r.get('exit_code') == 0, r
    assert int(r['stdout'].strip()) > 0, r
    passed += 1

    print('Test 12: Destroy action tears down shared container')
    r = execute(agent, {'action': 'destroy'})
    assert r.get('result') == 'container_destroyed', r
    passed += 1

    print('Test 13: Destroy on non-existent session returns graceful message')
    r = execute({'session_id': 'no-such-session'}, {'action': 'destroy'})
    assert r.get('result') == 'no_container', r
    passed += 1

    print(f'\nAll {passed} tests passed!')


if __name__ == '__main__':
    test_execute()
