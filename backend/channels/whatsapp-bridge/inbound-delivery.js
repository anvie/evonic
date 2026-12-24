'use strict';

const { downloadInboundMedia, MEDIA_MESSAGE_KEYS } = require('./inbound-media');
const { downloadInboundDocument } = require('./inbound-document');
const { MediaQueue } = require('./inbound-transfer');

const queue = new MediaQueue();
const keys = { ...MEDIA_MESSAGE_KEYS, document: 'documentMessage' };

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
        const queued = queue.active >= policy.concurrency;
        return await queue.run(policy.concurrency, async () => {
            // Earlier transfers may have exhausted this agent's remaining quota.
            const current = queued ? await postCallback(check) : policy;
            if (!current?.max_bytes) return skipped();
            const download = kind === 'document' ? downloadInboundDocument : downloadInboundMedia;
            media = await download({
                message, content, kind, downloadMediaMessage, logger, maxBytes: current.max_bytes,
            });
            return postCallback({ ...payload, [kind]: media });
        });
    } catch (error) {
        // Never resubmit a message whose callback may already have succeeded.
        if (media) throw error;
        logger.warn({ kind, reason: error.message }, 'Skipping WhatsApp media');
        return skipped();
    }
}

module.exports = { deliverInbound };
