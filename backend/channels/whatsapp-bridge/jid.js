'use strict';

function normalizeRecipientJid(value) {
    const jid = String(value || '').trim();
    if (!jid) return '';
    if (!jid.includes('@')) return `${jid}@s.whatsapp.net`;

    const separator = jid.lastIndexOf('@');
    const user = jid.slice(0, separator);
    const server = jid.slice(separator + 1);
    // Device-qualified PN JIDs identify a participant device, not the chat.
    // Preserve LID and group namespaces because their identifiers are canonical.
    return server === 's.whatsapp.net'
        ? `${user.split(':', 1)[0]}@${server}`
        : jid;
}

function groupMentions(mentionedJids, text, botId, botLid, areJidsSameUser) {
    const self = [botId, botLid].filter(Boolean);
    const targets = (mentionedJids || []).filter(jid => typeof jid === 'string' && jid);
    if (targets.length) {
        // WhatsApp's actual target wins over similar display names or phone prefixes.
        const matches = targets.map(jid => self.some(id => areJidsSameUser(jid, id)));
        return { botMentioned: matches.includes(true), otherMentioned: matches.includes(false) };
    }
    // Older clients can omit mention metadata. Match complete numeric tags only.
    const digits = self.map(id => id.split('@')[0].split(':')[0]);
    const tags = Array.from((text || '').matchAll(/(?:^|[^\w@])@(\d+)\b/g), m => m[1]);
    return {
        botMentioned: tags.some(tag => digits.includes(tag)),
        otherMentioned: tags.some(tag => !digits.includes(tag)),
    };
}

module.exports = { normalizeRecipientJid, groupMentions };
