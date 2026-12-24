'use strict';

const { downloadInboundMedia, MEDIA_MESSAGE_KEYS } = require('./inbound-media');
const { downloadInboundDocument } = require('./inbound-document');
const { MediaQueue } = require('./inbound-transfer');

const queue = new MediaQueue();
const keys = { ...MEDIA_MESSAGE_KEYS, document: 'documentMessage' };

// Wait inside the bounded local queue. The Python coordinator counts all
// numbers and the Telegram and Discord event loops against the same limit.
async function reserveSlot(postCallback, check) {
    const deadline = Date.now() + 10000;
    do {
        const policy = await postCallback({ ...check, reserve: true });
        if (!policy?.busy) return policy;
        await new Promise(resolve => setTimeout(resolve, 250));
    } while (Date.now() < deadline);
    return null;
}

/** Preflight never contains the media itself. A denied or failed download
 * still delivers the original caption and metadata through normal routing. */
async function deliverInbound({ payload, content, message, downloadMediaMessage, logger, postCallback }) {
    const kind = Object.keys(keys).find(key => content?.[keys[key]]);
    if (!kind) return postCallback(payload);

    const skipped = () => postCallback({
        ...payload, media_download_failed: [kind], document_download_failed: kind === 'document',
    });
    const check = {
        event: 'media_preflight', kind, from: payload.from, jid: payload.jid,
        alt_sender: payload.alt_sender, is_group: payload.is_group,
        bot_mentioned: payload.bot_mentioned, quoted_is_bot: payload.quoted_is_bot,
    };
    let media;
    try {
        const policy = await postCallback(check);
        if (!policy?.max_bytes) return skipped();
        return await queue.run(policy.concurrency, async () => {
            const current = await reserveSlot(postCallback, check);
            if (!current?.slot) return skipped();
            try {
                const download = kind === 'document' ? downloadInboundDocument : downloadInboundMedia;
                media = await download({
                    message, content, kind, downloadMediaMessage, logger, maxBytes: current.max_bytes,
                });
                return await postCallback({ ...payload, [kind]: media });
            } finally {
                await postCallback({ event: 'media_release', slot: current.slot });
            }
        });
    } catch (error) {
        // Never resubmit a message whose callback may already have succeeded.
        if (media) throw error;
        logger.warn({ kind, reason: error.message }, 'Skipping WhatsApp media');
        return skipped();
    }
}

module.exports = { deliverInbound };
