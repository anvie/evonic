'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { normalizeRecipientJid } = require('./jid');

test('normalizes a device-qualified phone JID to its account JID', () => {
    assert.equal(
        normalizeRecipientJid('628111:0@s.whatsapp.net'),
        '628111@s.whatsapp.net',
    );
});

test('preserves canonical LID and group JIDs', () => {
    assert.equal(normalizeRecipientJid('131902740668594@lid'), '131902740668594@lid');
    assert.equal(normalizeRecipientJid('120363000000000001@g.us'), '120363000000000001@g.us');
});

test('adds the phone namespace to bare recipient digits', () => {
    assert.equal(normalizeRecipientJid('628111'), '628111@s.whatsapp.net');
});

const { groupMentions } = require('./jid');
const mentions = (jids, text = '') => groupMentions(
    jids, text, '123:1@s.whatsapp.net', '456:2@lid',
    (a, b) => a.split(/[:@]/)[0] === b.split(/[:@]/)[0],
);

test('member mention takes precedence over numeric text fallback', () => {
    assert.deepEqual(mentions(['1234@lid'], '@123 tolong cek'), {
        botMentioned: false, otherMentioned: true,
    });
    assert.equal(mentions([], '@1234 tolong cek').botMentioned, false);
    assert.equal(mentions([], 'halo @456, cek').botMentioned, true);
});

test('bot mentions work in both namespaces, including a mixed mention', () => {
    assert.equal(mentions(['123@s.whatsapp.net']).botMentioned, true);
    assert.deepEqual(mentions(['888@lid', '456@lid']), {
        botMentioned: true, otherMentioned: true,
    });
});
