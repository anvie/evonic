"""Bounded photo inputs for local layout and creative image generation."""
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

MAX_BYTES = 5 * 1024 * 1024


def load_photo(agent, attachment_id):
    from models.db import db

    if type(attachment_id) is not int or not 0 < attachment_id < 2**63:
        raise ValueError("Expected a positive numeric attachment ID.")
    row = db.get_attachment(attachment_id)
    if (not row or not agent.get('id') or not agent.get('session_id')
            or row['agent_id'] != agent['id'] or row['session_id'] != agent['session_id']):
        raise ValueError("Photo unavailable in this session.")
    try:
        with open(row['file_path'], 'rb') as source:
            data = source.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Photo exceeds 5 MiB.")
        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as photo:
            mime = Image.MIME[photo.format]
            if mime != row.get('mime_type') or getattr(photo, 'n_frames', 1) != 1:
                raise ValueError("Expected a single photo matching its MIME type.")
            if max(photo.size) > 8192 or photo.width * photo.height > 16_000_000:
                raise ValueError("Photo dimensions exceed the safety limit.")
            photo.load()
        return mime, data
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Unable to decode photo attachment.") from exc


def _font(size):
    for name in ('DejaVuSans-Bold.ttf', 'Arial Bold.ttf'):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def _draw_text(draw, text, box, color, max_size):
    x, y, width, height = box
    for size in range(max_size, 13, -2):
        font = _font(size)
        lines = []
        for word in text.split():
            if lines and draw.textlength(lines[-1] + ' ' + word, font=font) <= width:
                lines[-1] += ' ' + word
            else:
                lines.append(word)
        label = '\n'.join(lines)
        left, top, right, bottom = draw.multiline_textbbox((0, 0), label, font=font)
        if right - left <= width and bottom - top <= height:
            draw.multiline_text((x - left, y - top), label, font=font, fill=color)
            return
    raise ValueError("Text does not fit the banner. Shorten the copy.")


def compose_banner(data, headline, organization, size):
    """Lay out literal copy and a proportional photo, with no generative edits."""
    w, h = map(int, size.split('x'))
    if not (512 <= min(w, h) and max(w, h) <= 2048):
        raise ValueError("Local banner dimensions must be 512–2048 px per side.")
    if not headline.strip() or len(headline) > 160 or not organization or len(organization) > 80:
        raise ValueError("Provide a short headline and organization name.")
    canvas = Image.new('RGB', (w, h), '#053f38')
    draw = ImageDraw.Draw(canvas)
    pad = min(w, h) // 16
    gold = '#f1ca79'
    draw.rectangle((pad, pad, pad * 2, pad + 5), fill=gold)
    text_width = w - 2 * pad if h > w else w // 2 - 2 * pad
    _draw_text(draw, organization, (pad, pad + 18, text_width, h // 10), gold, pad // 2)
    text_y = pad + 24 + h // 10
    end = h * 45 // 100 if h > w else h - pad
    _draw_text(draw, headline, (pad, text_y, text_width, end - text_y), 'ivory', pad * 2)
    x, y = (pad, end + pad) if h > w else (w // 2, pad)
    available = (w - x - pad, h - y - pad)
    with Image.open(BytesIO(data)) as source:
        photo = ImageOps.contain(ImageOps.exif_transpose(source).convert('RGBA'), available,
                                 method=Image.Resampling.LANCZOS)
    x += (available[0] - photo.width) // 2
    y += (available[1] - photo.height) // 2
    box = (x, y, x + photo.width, y + photo.height)
    region = Image.new('RGB', photo.size, '#053f38')
    region.paste(photo, mask=photo.getchannel('A'))
    canvas.paste(region, (x, y))
    output = BytesIO()
    canvas.save(output, format='PNG')
    with Image.open(output) as decoded:
        if decoded.crop(box).tobytes() != region.tobytes():
            raise ValueError("Banner photo verification failed.")
    return output.getvalue(), box
