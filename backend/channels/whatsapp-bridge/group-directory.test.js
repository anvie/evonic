'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const test = require('node:test');
const { GroupDirectory } = require('./group-directory');

function setup(participants) {
    const ev = new EventEmitter();
    let calls = 0;
    const socket = { ev, async groupMetadata(jid) {
        calls++;
        return { subject: 'Demo', participants: jid === '1@g.us' ? participants : [] };
    } };
    const directory = new GroupDirectory(socket);
    const context = (text, group = '1@g.us') => directory.context(
        group, text, ['100:4@s.whatsapp.net', '900:2@lid']);
    return { ev, context, socket, calls: () => calls };
}

test('joins group participants to contact history by phone or LID before their first message', async () => {
    const { ev, context, calls } = setup([
        { id: '901@lid', phoneNumber: '101@s.whatsapp.net' },
        { id: '102@s.whatsapp.net', lid: '902@lid' },
        { id: '903@lid', username: 'Niko' },
        { id: '904@lid', notify: 'Ria' },
    ]);
    ev.emit('messaging-history.set', { contacts: [
        { id: '101:1@s.whatsapp.net', name: 'Mira Private' },
        { id: '902@lid', notify: 'Mirna Example' },
        { id: '905@lid', name: 'Unrelated' },
    ] });
    const [first, second] = await Promise.all([
        context('mira, tolong cek pipeline'), context('Niko, Mirna, Ria, Unrelated'),
    ]);
    assert.deepEqual(first, { group_name: 'Demo', group_member_names: ['Mira'] });
    assert.deepEqual(second.group_member_names, ['Mirna', 'Niko', 'Ria']);
    assert.equal(calls(), 1);
    assert.deepEqual((await context('Mira?', '2@g.us')).group_member_names, []);
});

test('new contacts and renames work with cached membership, removed members stop matching', async () => {
    const participants = [{ id: '901@lid' }];
    const { ev, context, calls } = setup(participants);
    assert.deepEqual((await context('Mira?')).group_member_names, []);
    ev.emit('contacts.upsert', [{ id: '901@lid', notify: 'Mira' }]);
    assert.deepEqual((await context('Mira?')).group_member_names, ['Mira']);
    ev.emit('contacts.update', [{ id: '901@lid', notify: 'Mira2' }]);
    assert.deepEqual((await context('Mira?')).group_member_names, []);
    assert.equal(calls(), 1);
    participants.length = 0;
    ev.emit('group-participants.update', { id: '1@g.us', action: 'remove' });
    assert.deepEqual((await context('Mira2?')).group_member_names, []);
    assert.equal(calls(), 2);
});

test('excludes bot, numeric labels and partial names and escapes punctuation', async () => {
    const { context } = setup([
        { id: '900@lid', notify: 'Assistant' },
        { id: '100@s.whatsapp.net', name: 'Bot' },
        { id: '101@s.whatsapp.net', name: 'Mira' },
        { id: '102@s.whatsapp.net', name: '+12345' },
        { id: '103@s.whatsapp.net', name: 'A+B' },
    ]);
    const result = await context('Assistant Bot Miranda émira +12345 A+B');
    assert.deepEqual(result.group_member_names, ['A+B']);
});

test('unavailable metadata does not interrupt inbound messages or retry per fragment', async () => {
    const { context, socket } = setup([]);
    let attempts = 0;
    socket.groupMetadata = async () => { attempts++; throw new Error('offline'); };
    assert.deepEqual(await context('Mira'), { group_name: null, group_member_names: [] });
    await context('tolong cek');
    assert.equal(attempts, 1);
});

test('matches LID-only participants when mappings arrive separately from contacts', async () => {
    const { ev, context } = setup([{ id: '901@lid' }, { id: '902@lid' }]);
    ev.emit('messaging-history.set', {
        contacts: [{ id: '101@s.whatsapp.net', name: 'Niko' }],
        lidPnMappings: [{ lid: '901@lid', pn: '101@s.whatsapp.net' }],
    });
    ev.emit('lid-mapping.update', { lid: '902@lid', pn: '102@s.whatsapp.net' });
    ev.emit('contacts.update', [{ id: '102@s.whatsapp.net', notify: 'Mira' }]);
    assert.deepEqual((await context('Mira dan Niko')).group_member_names, ['Niko', 'Mira']);
});
