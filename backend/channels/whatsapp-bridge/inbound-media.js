'use strict';

const MEDIA_MESSAGE_KEYS = {
    image: 'imageMessage',
    audio: 'audioMessage',
    video: 'videoMessage',
};
const DEFAULT_MIMETYPES = {
    image: 'image/jpeg',
    audio: 'audio/ogg',
    video: 'video/mp4',
};
const { MIB, MAX_BYTES, readBoundedMedia } = require('./inbound-transfer');

/**
 * Download an inbound image, audio or video and normalize it for the bridge callback.
 *
 * Returns null when the message carries no media of that kind. Throws when the
 * download fails or the media exceeds maxBytes, so the caller can report which
 * kind failed instead of silently dropping it.
 */
async function downloadInboundMedia(args) {
    const { content, kind, maxBytes = kind === 'image' ? 10 * MIB : MAX_BYTES } = args;
    const media = content?.[MEDIA_MESSAGE_KEYS[kind]];
    if (!media) return null;
    const buffer = await readBoundedMedia(args, media, maxBytes);
    return {
        base64: buffer.toString('base64'),
        mimetype: media.mimetype || DEFAULT_MIMETYPES[kind],
    };
}

module.exports = { downloadInboundMedia, MEDIA_MESSAGE_KEYS };
