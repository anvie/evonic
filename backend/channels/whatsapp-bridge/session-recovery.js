'use strict';

// Recovery policy for WhatsApp socket closures.
//
// A 401 (`DisconnectReason.loggedOut`) normally means WhatsApp no longer accepts
// the stored linked-device credentials. Reconnecting with them can never
// complete, so Baileys never reaches the QR handshake and the operator UI sits
// on "Preparing QR code..." indefinitely while the bridge keeps retrying.
//
// A 401 can also be collateral damage from a connection conflict (440
// `connectionReplaced`): another socket took the session over and WhatsApp
// invalidates the duplicate's view of it. Wiping credentials on that first 401
// would force an unnecessary re-pair.
//
// This policy therefore forgives one 401 that follows a recent replace, and
// clears the session only after repeated 401s that a conflict cannot explain.

const fs = require('fs');

const DEFAULT_AUTH_FAILURE_THRESHOLD = 2;
const DEFAULT_AUTH_FAILURE_WINDOW_MS = 10 * 60 * 1000;
const DEFAULT_REPLACED_GRACE_MS = 2 * 60 * 1000;

class SessionRecoveryPolicy {
    /**
     * @param {object} [options]
     * @param {number} [options.authFailureThreshold] Consecutive unexplained 401s
     *   required before the stored session is discarded.
     * @param {number} [options.authFailureWindowMs] Maximum gap between 401s for
     *   them to still count as one streak.
     * @param {number} [options.replacedGraceMs] How long after a 440 a 401 is
     *   treated as conflict fallout instead of a genuine logout.
     */
    constructor(options = {}) {
        this.authFailureThreshold = options.authFailureThreshold
            ?? DEFAULT_AUTH_FAILURE_THRESHOLD;
        this.authFailureWindowMs = options.authFailureWindowMs
            ?? DEFAULT_AUTH_FAILURE_WINDOW_MS;
        this.replacedGraceMs = options.replacedGraceMs ?? DEFAULT_REPLACED_GRACE_MS;
        this.authFailures = 0;
        this.lastAuthFailureAt = 0;
        this.replacedAt = 0;
    }

    /** A socket reached `open`, so any earlier failure streak is over. */
    onConnected() {
        this.authFailures = 0;
        this.lastAuthFailureAt = 0;
        this.replacedAt = 0;
    }

    /**
     * Decide what a closed socket needs.
     *
     * @param {'logged_out'|'bad_session'|'connection_replaced'|'transient'} kind
     * @param {number} [now] Epoch milliseconds, injectable for tests.
     * @returns {{action: 'reconnect'|'reset_auth'|'backoff',
     *            kind: string, authFailures: number,
     *            conflict: boolean, reason: string}}
     */
    onClose(kind, now = Date.now()) {
        // A 440 is itself the conflict signal; remember when it happened so a
        // 401 arriving shortly after is not mistaken for a real logout.
        if (kind === 'connection_replaced') {
            this.replacedAt = now;
            return this._decision('backoff', kind, {
                conflict: true,
                reason: 'connection_replaced',
            });
        }

        if (kind !== 'logged_out') {
            return this._decision('reconnect', kind, { reason: kind });
        }

        if (this.replacedAt && now - this.replacedAt <= this.replacedGraceMs) {
            // Forgive exactly one 401 caused by the replace, then require real
            // confirmation if WhatsApp keeps rejecting the credentials.
            this.replacedAt = 0;
            return this._decision('reconnect', kind, {
                conflict: true,
                reason: 'logged_out_after_connection_replaced',
            });
        }

        if (this.lastAuthFailureAt
            && now - this.lastAuthFailureAt > this.authFailureWindowMs) {
            this.authFailures = 0;
        }
        this.authFailures += 1;
        this.lastAuthFailureAt = now;
        this.replacedAt = 0;

        if (this.authFailures >= this.authFailureThreshold) {
            return this._decision('reset_auth', kind, {
                reason: 'repeated_logged_out',
            });
        }
        return this._decision('reconnect', kind, {
            reason: 'logged_out_unconfirmed',
        });
    }

    _decision(action, kind, extra = {}) {
        return {
            action,
            kind,
            authFailures: this.authFailures,
            conflict: false,
            reason: action,
            ...extra,
        };
    }
}

/**
 * Delete every persisted Baileys credential/key file so the next socket starts
 * unpaired and emits a QR instead of retrying a session WhatsApp already
 * rejected. The directory is recreated immediately; its owner lock lives in a
 * sibling directory and is unaffected.
 *
 * @param {string} authDir
 * @returns {Promise<void>}
 */
async function resetAuthState(authDir) {
    await fs.promises.rm(authDir, { recursive: true, force: true });
    await fs.promises.mkdir(authDir, { recursive: true, mode: 0o700 });
}

module.exports = {
    SessionRecoveryPolicy,
    resetAuthState,
    DEFAULT_AUTH_FAILURE_THRESHOLD,
    DEFAULT_AUTH_FAILURE_WINDOW_MS,
    DEFAULT_REPLACED_GRACE_MS,
};
