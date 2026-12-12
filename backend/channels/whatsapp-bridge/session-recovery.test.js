'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { SessionRecoveryPolicy, resetAuthState } = require('./session-recovery');

test('a single 401 preserves credentials and reconnects', () => {
    const policy = new SessionRecoveryPolicy();
    const decision = policy.onClose('logged_out', 1_000);

    assert.equal(decision.action, 'reconnect');
    assert.equal(decision.reason, 'logged_out_unconfirmed');
    assert.equal(decision.authFailures, 1);
    assert.equal(decision.conflict, false);
});

test('two consecutive 401s request a credential reset', () => {
    const policy = new SessionRecoveryPolicy();

    assert.equal(policy.onClose('logged_out', 1_000).action, 'reconnect');
    const decision = policy.onClose('logged_out', 7_000);

    assert.equal(decision.action, 'reset_auth');
    assert.equal(decision.reason, 'repeated_logged_out');
    assert.equal(decision.authFailures, 2);
});

test('a 401 immediately after a 440 is forgiven once as conflict fallout', () => {
    const policy = new SessionRecoveryPolicy();

    const replaced = policy.onClose('connection_replaced', 1_000);
    assert.equal(replaced.action, 'backoff');
    assert.equal(replaced.reason, 'connection_replaced');

    const fallout = policy.onClose('logged_out', 4_000);
    assert.equal(fallout.action, 'reconnect');
    assert.equal(fallout.conflict, true);
    assert.equal(fallout.authFailures, 0);

    // The replace is consumed, so the next 401 counts toward the threshold.
    assert.equal(policy.onClose('logged_out', 30_000).action, 'reconnect');
    assert.equal(policy.onClose('logged_out', 60_000).action, 'reset_auth');
});

test('a 401 outside the replace grace window counts as a real failure', () => {
    const policy = new SessionRecoveryPolicy({ replacedGraceMs: 5_000 });

    policy.onClose('connection_replaced', 1_000);
    const decision = policy.onClose('logged_out', 60_000);

    assert.equal(decision.action, 'reconnect');
    assert.equal(decision.conflict, false);
    assert.equal(decision.authFailures, 1);
});

test('a successful connection clears the failure streak and replace marker', () => {
    const policy = new SessionRecoveryPolicy();

    policy.onClose('logged_out', 1_000);
    policy.onClose('connection_replaced', 2_000);
    policy.onConnected();

    const decision = policy.onClose('logged_out', 5_000);
    assert.equal(decision.action, 'reconnect');
    assert.equal(decision.authFailures, 1);
    assert.equal(decision.conflict, false);
});

test('401s separated by more than the failure window do not accumulate', () => {
    const policy = new SessionRecoveryPolicy({ authFailureWindowMs: 10_000 });

    policy.onClose('logged_out', 1_000);
    const decision = policy.onClose('logged_out', 60_000);

    assert.equal(decision.action, 'reconnect');
    assert.equal(decision.authFailures, 1);
});

test('transient closes reconnect without touching the failure streak', () => {
    const policy = new SessionRecoveryPolicy();

    policy.onClose('logged_out', 1_000);
    assert.equal(policy.onClose('transient', 2_000).action, 'reconnect');
    assert.equal(policy.onClose('bad_session', 3_000).action, 'reconnect');

    const decision = policy.onClose('logged_out', 4_000);
    assert.equal(decision.action, 'reset_auth');
    assert.equal(decision.authFailures, 2);
});

test('resetAuthState removes every persisted credential and recreates the directory', async () => {
    const authDir = await fs.promises.mkdtemp(path.join(os.tmpdir(), 'wa-auth-'));
    try {
        await fs.promises.writeFile(path.join(authDir, 'creds.json'), '{"me":{}}');
        await fs.promises.writeFile(path.join(authDir, 'app-state-sync-key-1.json'), '{}');
        await fs.promises.writeFile(path.join(authDir, 'pre-key-1.json'), '{}');

        await resetAuthState(authDir);

        assert.deepEqual(await fs.promises.readdir(authDir), []);
        assert.ok(fs.statSync(authDir).isDirectory());
    } finally {
        await fs.promises.rm(authDir, { recursive: true, force: true });
    }
});

test('resetAuthState tolerates a missing auth directory', async () => {
    const parent = await fs.promises.mkdtemp(path.join(os.tmpdir(), 'wa-auth-'));
    const authDir = path.join(parent, 'auth_info');
    try {
        await resetAuthState(authDir);
        assert.ok(fs.statSync(authDir).isDirectory());
    } finally {
        await fs.promises.rm(parent, { recursive: true, force: true });
    }
});
