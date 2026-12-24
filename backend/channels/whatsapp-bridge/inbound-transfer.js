'use strict';

const MIB = 1024 * 1024;
const MAX_BYTES = 20 * MIB;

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

async function readBoundedMedia({ message, downloadMediaMessage, logger }, media, maxBytes) {
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 1 || maxBytes > MAX_BYTES) {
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
    const options = { options: { headers: { Range: `bytes=0-${maxBytes + 63}` } } };
    const stream = await downloadMediaMessage(message, 'stream', options, { logger });
    if (!stream?.[Symbol.asyncIterator]) throw new TypeError('Expected a WhatsApp media stream');

    const chunks = [];
    let total = 0;
    const timeout = setTimeout(() => stream.destroy?.(new Error('WhatsApp download timed out')), 60000);
    try {
        for await (const chunk of stream) {
            if (!Buffer.isBuffer(chunk)) throw new TypeError('Invalid WhatsApp media chunk');
            total += chunk.length;
            if (total > maxBytes) throw new RangeError('WhatsApp attachment exceeds limit');
            if (chunk.length) chunks.push(chunk);
        }
        if (!total || (declared && declared !== total)) throw new Error('WhatsApp media length mismatch');
        return Buffer.concat(chunks, total);
    } finally {
        clearTimeout(timeout);
        stream.destroy?.();
    }
}

module.exports = { MIB, MAX_BYTES, MediaQueue, readBoundedMedia };
