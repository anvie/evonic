'use strict';

const MIB = 1024 * 1024;
const MAX_BYTES = 20 * MIB;
const DOCUMENT_BYTES = 100 * MIB;

// Only one instance per bridge, including during socket reconnects. Queue
// metadata, never downloaded bytes, and hold a slot through the callback.
class MediaQueue {
    constructor() {
        this.active = 0;
        this.limit = 2;
        this.pending = [];
    }

    run(limit, transfer) {
        if (!Number.isInteger(limit) || limit < 1 || limit > 4) {
            throw new RangeError('Invalid WhatsApp download concurrency');
        }
        this.limit = limit;
        if (this.pending.length >= 32) throw new Error('WhatsApp media queue full');
        return new Promise((resolve, reject) => {
            this.pending.push({ transfer, resolve, reject });
            this.drain();
        });
    }

    drain() {
        while (this.active < this.limit && this.pending.length) {
            const { transfer, resolve, reject } = this.pending.shift();
            this.active++;
            Promise.resolve().then(transfer).then(resolve, reject).finally(() => {
                this.active--;
                this.drain();
            });
        }
    }
}

// Documents use a higher ceiling than other media; callers pass it explicitly.
async function readBoundedMedia({ message, downloadMediaMessage, logger }, media, maxBytes, ceiling = MAX_BYTES) {
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 1 || maxBytes > ceiling) {
        throw new RangeError('Invalid WhatsApp media limit');
    }
    // fileLength may be a protobuf Long. Missing or understated metadata
    // cannot bypass the independent check on each decrypted chunk.
    const declared = Number(media.fileLength ?? 0);
    if (!Number.isSafeInteger(declared) || declared < 0 || declared > maxBytes) {
        throw new RangeError('WhatsApp attachment exceeds limit or has invalid size');
    }

    // Ask for at most the limit plus room for framing and an overflow
    // sentinel. Servers may ignore Range, so always count the stream too.
    const cap = declared || maxBytes;
    const controller = new AbortController();
    const options = { options: { headers: { Range: `bytes=0-${cap + 63}` }, signal: controller.signal } };
    // A stalled connection must not hold a shared slot indefinitely. Close
    // a late stream as well if the upstream client ignores cancellation.
    let openTimer;
    const deadline = new Promise((_, reject) => {
        openTimer = setTimeout(() => {
            controller.abort();
            reject(new Error('WhatsApp connection timed out'));
        }, 30000);
    });
    let stream;
    try {
        const opening = Promise.resolve(downloadMediaMessage(message, 'stream', options, { logger }))
            .then(result => {
                if (controller.signal.aborted) result?.destroy?.();
                return result;
            });
        stream = await Promise.race([opening, deadline]);
    } finally {
        clearTimeout(openTimer);
    }

    const chunks = [];
    let total = 0;
    const timeout = setTimeout(() => {
        controller.abort();
        stream.destroy?.(new Error('WhatsApp download timed out'));
    }, 60000);
    try {
        if (!stream?.[Symbol.asyncIterator]) throw new TypeError('Expected a WhatsApp media stream');
        for await (const chunk of stream) {
            if (!Buffer.isBuffer(chunk)) throw new TypeError('Invalid WhatsApp media chunk');
            total += chunk.length;
            if (total > cap) throw new RangeError('WhatsApp attachment exceeds limit');
            if (chunk.length) chunks.push(chunk);
        }
        if (!total || (declared && declared !== total)) throw new Error('WhatsApp media length mismatch');
        return Buffer.concat(chunks, total);
    } finally {
        clearTimeout(timeout);
        stream?.destroy?.();
    }
}

module.exports = { MIB, MAX_BYTES, DOCUMENT_BYTES, MediaQueue, readBoundedMedia };
