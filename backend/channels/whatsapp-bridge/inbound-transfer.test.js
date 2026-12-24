'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { Readable } = require('node:stream');
const { readBoundedMedia, MediaQueue } = require('./inbound-transfer');
const { deliverInbound } = require('./inbound-delivery');

const policy = { max_bytes: 4, concurrency: 2 };
const payload = { text: 'Please check', jid: '123@g.us', is_group: true, from: '7', bot_mentioned: true };

function simulate(content, downloadMediaMessage, limits = policy) {
    const callbacks = [];
    return deliverInbound({
        content, payload, message: {}, downloadMediaMessage, logger: { warn() {} },
        postCallback: async body => {
            callbacks.push(body);
            return body.event === 'media_preflight' ? limits : { ok: true };
        },
    }).then(() => callbacks);
}

for (const kind of ['image', 'video', 'document', 'audio']) {
    test(kind + ' checks metadata before download and keeps the caption', async () => {
        let attempted = false;
        const [check, result] = await simulate({
            [kind + 'Message']: { fileLength: '1000000000', fileName: 'example.mp4' },
        }, () => { attempted = true; });
        assert.equal(attempted, false);
        assert.equal(check.kind, kind);
        assert.equal(check.bot_mentioned, true);
        assert.equal(check.text, undefined);
        assert.equal(result.text, payload.text);
        assert.deepEqual(result.media_download_failed, [kind]);
        assert.equal(result[kind], undefined);
    });
}

test('unknown and understated sizes stop at the first chunk over budget', async () => {
    for (const fileLength of [undefined, 1]) {
        let closed = false;
        let pulled = 0;
        async function* chunks() {
            try {
                for (let i = 0; i < 5; i++) {
                    pulled++;
                    yield Buffer.from('ab');
                }
            } finally {
                closed = true;
            }
        }
        await assert.rejects(readBoundedMedia({
            downloadMediaMessage: async () => chunks(),
        }, { fileLength }, 4), RangeError);
        assert.equal(pulled, 3);
        assert.equal(closed, true);
    }
});

test('a file exactly at the limit is delivered once via stream', async () => {
    const calls = [];
    const callbacks = await simulate({ documentMessage: { fileLength: 4 } }, async (...args) => {
        calls.push(args);
        return Readable.from([Buffer.from('ab'), Buffer.from('cd')]);
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0][1], 'stream');
    assert.match(calls[0][2].options.headers.Range, /^bytes=0-\d+$/);
    assert.equal(callbacks.length, 2);
    assert.equal(callbacks[1].document.base64, Buffer.from('abcd').toString('base64'));
    assert.equal(callbacks[1].text, payload.text);
});

test('denied, missing or invalid preflight never downloads', async () => {
    for (const limits of [null, { max_bytes: 0 }, { max_bytes: 1, concurrency: 0 }, { ok: true }]) {
        let attempted = false;
        const [, result] = await simulate({ videoMessage: {} }, () => { attempted = true; }, limits);
        assert.equal(attempted, false);
        assert.equal(result.text, payload.text);
        assert.equal(result.video, undefined);
    }
});

test('download failure releases queue capacity and preserves captions', async () => {
    const [, result] = await simulate({ audioMessage: {} }, async () => {
        throw new Error('upstream offline');
    });
    assert.deepEqual(result.media_download_failed, ['audio']);
    assert.equal(result.text, payload.text);
});

test('plain text skips preflight', async () => {
    assert.deepEqual(await simulate({ conversation: 'hi' }), [payload]);
});

test('queue bounds parallel downloads, handles failures and applies new limits', async () => {
    const queue = new MediaQueue();
    for (const limit of [2, 1, 3]) {
        let active = 0;
        let peak = 0;
        const jobs = Array.from({ length: 8 }, (_, i) => queue.run(limit, async () => {
            active++;
            peak = Math.max(active, peak);
            await new Promise(resolve => setImmediate(resolve));
            active--;
            if (!i) throw new Error('stream failed');
        }));
        const results = await Promise.allSettled(jobs);
        assert.equal(results.filter(r => r.status === 'fulfilled').length, 7);
        assert.equal(peak, limit);
    }
});

test('queued media rechecks storage after the previous callback and keeps its caption', async () => {
    const events = [];
    let downloads = 0;
    let full = false;
    const deliver = () => deliverInbound({
        payload, content: { videoMessage: {} }, message: {}, logger: { warn() {} },
        postCallback: async body => {
            if (body.event === 'media_preflight') {
                return { max_bytes: full ? 0 : 4, concurrency: 1 };
            }
            await new Promise(resolve => setImmediate(resolve));
            events.push(body);
            full = true;
        },
        downloadMediaMessage: async () => {
            downloads++;
            return Readable.from([Buffer.from('data')]);
        },
    });
    await Promise.all([deliver(), deliver()]);
    assert.equal(downloads, 1);
    assert.equal(events.length, 2);
    assert.equal(events[1].text, payload.text);
    assert.deepEqual(events[1].media_download_failed, ['video']);
});
