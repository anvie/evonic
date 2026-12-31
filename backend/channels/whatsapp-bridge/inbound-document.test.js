'use strict';

const { Readable } = require('node:stream');

const assert = require('node:assert/strict');
const test = require('node:test');
const { downloadInboundDocument, extractInboundText } = require('./inbound-document');


test('document caption participates in inbound text extraction', () => {
    assert.equal(extractInboundText({
        documentMessage: { caption: 'Please review this PDF' },
    }), 'Please review this PDF');
});


test('document download preserves bytes and bounded callback metadata', async () => {
    const bytes = Buffer.from('%PDF-1.7\nexample');
    const calls = [];
    const document = await downloadInboundDocument({
        message: { key: { id: 'message-1' } },
        content: {
            documentMessage: {
                mimetype: 'application/pdf',
                fileName: 'meeting-notes.pdf',
            },
        },
        downloadMediaMessage: async (...args) => {
            calls.push(args);
            return Readable.from([bytes]);
        },
        logger: { level: 'warn' },
    });

    assert.equal(calls.length, 1);
    assert.equal(calls[0][1], 'stream');
    assert.equal(document.base64, bytes.toString('base64'));
    assert.equal(document.mimetype, 'application/pdf');
    assert.equal(document.filename, 'meeting-notes.pdf');
    assert.equal(document.file_length, bytes.length);
});


test('document download uses stable metadata defaults', async () => {
    const document = await downloadInboundDocument({
        message: {},
        content: { documentMessage: {} },
        downloadMediaMessage: async () => Readable.from([Buffer.from('document')]),
        logger: {},
    });

    assert.equal(document.mimetype, 'application/octet-stream');
    assert.equal(document.filename, 'document');
});


test('document download rejects non-stream media results', async () => {
    await assert.rejects(
        downloadInboundDocument({
            message: {},
            content: { documentMessage: {} },
            downloadMediaMessage: async () => 'not-a-buffer',
            logger: {},
        }),
        /Expected a WhatsApp media stream/
    );
});


test('non-document messages do not invoke media download', async () => {
    let called = false;
    const result = await downloadInboundDocument({
        message: {},
        content: { conversation: 'hello' },
        downloadMediaMessage: async () => {
            called = true;
            return Buffer.from('unexpected');
        },
        logger: {},
    });

    assert.equal(result, null);
    assert.equal(called, false);
});

test('WhatsApp documents allow 100 MiB but reject larger declarations before download', async () => {
    const max = 100 * 1024 * 1024;
    const args = {
        content: { documentMessage: { fileLength: max } },
        downloadMediaMessage: async () => { throw new Error('download attempted'); },
    };
    await assert.rejects(downloadInboundDocument(args), /download attempted/);
    args.content.documentMessage.fileLength++;
    await assert.rejects(downloadInboundDocument(args), /exceeds limit/);
});
