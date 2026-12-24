"""Regression checks for WhatsApp credential durability across restarts."""

from pathlib import Path


BRIDGE = Path(__file__).parents[1] / "backend/channels/whatsapp-bridge/index.js"


def _source():
    return BRIDGE.read_text()


def test_credentials_are_saved_atomically_and_flushed_on_shutdown():
    source = _source()
    assert "await handle.sync()" in source
    assert "await fs.promises.rename(temp, target)" in source
    assert "await flushCreds()" in source
    assert "queueCredsSave(saveCreds)" in source


def test_auth_directory_has_single_process_owner():
    source = _source()
    assert "const OWNER_DIR = `${AUTH_DIR}.owner`;" in source
    assert "acquireOwner();" in source
    assert "auth directory is already owned by bridge PID" in source
    assert "releaseOwner();" in source


def test_a_reused_pid_does_not_lock_the_bridge_out():
    source = _source()
    assert "function ownerProcessCommand(pid)" in source
    assert "if (ownerCmd === null || ownerIsBridge)" in source


def test_disconnects_only_discard_credentials_on_policy_reset():
    # session-recovery.test.js covers the failure threshold and conflict grace
    # window. Check that the bridge actually follows the policy's decision.
    source = _source()
    connection_handler = source[source.index("sock.ev.on('connection.update'"):source.index("sock.ev.on('messages.upsert'")]
    assert "sessionRecovery.onConnected()" in connection_handler
    assert "readdirSync(AUTH_DIR)" not in connection_handler
    assert "'Logged out (unconfirmed)'" in connection_handler
    assert "requestRepair('Bad session')" in connection_handler
    assert "Connection replaced — backing off, creds preserved" in connection_handler
    assert "resetAuthState(" not in connection_handler
    assert connection_handler.count("discardRejectedSession(") == 1

    def branch(condition):
        _, marker, tail = connection_handler.partition(f"if ({condition}) {{")
        assert marker, f"Missing recovery branch for {condition}"
        return tail.partition("}")[0]

    assert "const decision = sessionRecovery.onClose(closeKind)" in connection_handler
    assert "discardRejectedSession(decision)" in branch("decision.action === 'reset_auth'")
    assert "scheduleRestart()" in branch("closeKind === 'connection_replaced'")
    assert "requestRepair(" in branch("closeKind === 'logged_out'")
    assert "requestRepair(" in branch("closeKind === 'bad_session'")


def test_authenticated_socket_can_send_despite_optional_init_query_timeouts():
    source = _source()
    connection_handler = source[source.index("sock.ev.on('connection.update'"):source.index("sock.ev.on('messages.upsert'")]
    send_handler = source[source.index("app.post('/send'"):source.index("app.post('/send-buttons'")]
    assert "messageSendReady = !!(botId && botId.includes('@'))" in connection_handler
    assert "messageSendReady = false" in connection_handler
    assert "if (!messageSendReady)" in send_handler
    assert "initQueriesOk" not in source
    assert "initCheckScheduled" not in source
