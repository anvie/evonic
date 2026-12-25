'use strict';

const GROUP_TTL = 60 * 60 * 1000;

function account(jid) {
    return typeof jid === 'string' ? jid.replace(/:\d+@/, '@') : '';
}

function identities(contact) {
    return [...new Set([contact?.id, contact?.lid, contact?.phoneNumber, contact?.pn].map(account)
        .filter(id => id.endsWith('@lid') || id.endsWith('@s.whatsapp.net')))];
}

function displayNames(contact) {
    const names = {};
    for (const key of ['notify', 'name', 'username', 'verifiedName']) {
        if (typeof contact?.[key] === 'string') {
            names[key] = contact[key].trim().replace(/\s+/gu, ' ').replace(/^@/, '').slice(0, 64);
        }
    }
    return names;
}

function matchingAlias(name, body) {
    const first = name.split(' ', 1)[0];
    const aliases = first !== name && first.length >= 3 ? [name, first] : [name];
    for (const alias of aliases) {
        if (!/\p{L}/u.test(alias) || !body.includes(alias.toLowerCase())) continue;
        const escaped = alias.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const word = new RegExp(`(?<![\\p{L}\\p{N}_])${escaped}(?![\\p{L}\\p{N}_])`, 'iu');
        if (word.test(body)) return alias;
    }
}

// One directory per socket. Membership comes from the same query as the group
// subject. Baileys often returns only a LID and/or phone JID for each entry.
class GroupDirectory {
    constructor(socket) {
        this.socket = socket;
        this.contacts = new Map();
        this.groups = new Map();
        const learn = contacts => this.learn(contacts);
        socket.ev.on('messaging-history.set', ({ contacts, lidPnMappings }) => {
            learn(contacts);
            learn(lidPnMappings);
        });
        socket.ev.on('lid-mapping.update', mapping => learn([mapping]));
        socket.ev.on('contacts.upsert', learn);
        socket.ev.on('contacts.update', learn);
        socket.ev.on('group-participants.update', ({ id }) => this.groups.delete(id));
        socket.ev.on('groups.update', updates => {
            for (const { id, subject, participants } of updates) {
                if (subject !== undefined || participants) this.groups.delete(id);
            }
        });
    }

    learn(contacts) {
        for (const contact of contacts || []) {
            const ids = identities(contact);
            const names = displayNames(contact);
            if (!ids.length || (ids.length === 1 && !Object.keys(names).length)) continue;
            // Mapping events can arrive before or after contact sync. Both IDs
            // share one record, including later single-ID contact updates.
            const records = ids.map(id => this.contacts.get(id)).filter(Boolean);
            const record = Object.assign(records[0] || {}, ...records.slice(1), names);
            for (const id of ids) {
                this.contacts.delete(id);
                this.contacts.set(id, record);
                if (this.contacts.size > 10000) this.contacts.delete(this.contacts.keys().next().value);
            }
        }
    }

    async metadata(jid) {
        const cached = this.groups.get(jid);
        if (cached && Date.now() < cached.expires) return cached.result;
        // Cache the promise as well, so concurrent messages share one lookup.
        const entry = { expires: Date.now() + GROUP_TTL };
        entry.result = this.socket.groupMetadata(jid).then(meta => ({
            subject: meta?.subject || null,
            participants: (meta?.participants || []).map(person => ({
                ids: identities(person), names: displayNames(person),
            })),
        })).catch(() => {
            // Continue receiving messages if metadata is temporarily unavailable.
            entry.expires = Date.now() + 30000;
            console.warn('[whatsapp-bridge] Group metadata unavailable, retrying after 30s');
            return cached?.result || { subject: null, participants: [] };
        });
        this.groups.delete(jid);
        this.groups.set(jid, entry);
        if (this.groups.size > 128) this.groups.delete(this.groups.keys().next().value);
        return entry.result;
    }

    async context(jid, text, self) {
        const { subject, participants } = await this.metadata(jid);
        const bot = new Set(self.map(account).filter(Boolean));
        const body = (text || '').toLowerCase().replace(/\s+/gu, ' ');
        const matches = new Set();
        // Keep the roster, JIDs and private contact labels in the bridge. Send
        // only complete aliases actually present in this message, never prefixes.
        if (!body) return { group_name: subject, group_member_names: [] };
        for (const { ids, names } of participants) {
            if (!ids.length || ids.some(id => bot.has(id))) continue;
            const sources = [names, ...ids.map(id => this.contacts.get(id))];
            for (const source of sources) {
                for (const name of Object.values(source || {})) {
                    const alias = matchingAlias(name, body);
                    if (alias) matches.add(alias);
                    if (matches.size === 64) return { group_name: subject, group_member_names: [...matches] };
                }
            }
        }
        return { group_name: subject, group_member_names: [...matches] };
    }
}

module.exports = { GroupDirectory };
