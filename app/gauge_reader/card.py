"""The result card stored next to the original photo and shown in Orbit.

One JPEG: the photo with the reading marks on top, and under it a clean panel
with the reading, unit, status, inference time and inspection details. The
card is made from a plain dictionary (see ``render``) so every reader, and a
failed read, produce the same layout.
"""
import math
from pathlib import Path

import cv2
import numpy as np

try:  # Pillow gives proper type; without it the card falls back to OpenCV lettering
    from PIL import Image, ImageDraw, ImageFont
    _PIL = True
except Exception:  # pragma: no cover - exercised only on a host without Pillow
    _PIL = False

WIDTH = 1920
FONT_DIR = Path(__file__).with_name('fonts')
STATUS = {'ok': ('READ', (30, 142, 62)), 'needs_review': ('REVIEW', (204, 112, 0)),
          'unreadable': ('NO READING', (197, 34, 31)), 'error': ('NO READING', (197, 34, 31))}
INK, MUTED, FAINT, PAPER, RULE = (24, 28, 33), (96, 104, 115), (140, 147, 158), (255, 255, 255), (226, 229, 234)
_fonts = {}


def _font(size, bold=False):
    key = (int(size), bold)
    if key not in _fonts:
        path = FONT_DIR / ('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf')
        try:
            _fonts[key] = ImageFont.truetype(str(path), int(size))
        except Exception:
            _fonts[key] = None
    return _fonts[key]


def _size(font, text):
    if hasattr(font, 'getbbox'):
        box = font.getbbox(text)
        return box[2], box[3]
    return font.getsize(text)


def _fit(text, size, bold, width, smallest=18):
    """Largest font not above ``size`` whose rendering of ``text`` fits ``width``."""
    while size > smallest and _size(_font(size, bold), text)[0] > width:
        size = int(size * 0.92)
    return _font(size, bold)


def _clip(text, font, width):
    text = str(text)
    if _size(font, text)[0] <= width:
        return text
    while len(text) > 1 and _size(font, text + '…')[0] > width:
        text = text[:-1]
    return text.rstrip() + '…'


def _wrap(text, font, width, lines):
    words, out, line = str(text).split(), [], ''
    for word in words:
        trial = (line + ' ' + word).strip()
        if _size(font, trial)[0] <= width or not line:
            line = trial
        else:
            out.append(line)
            line = word
    if line:
        out.append(line)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = _clip(out[-1] + ' …', font, width)
    return out


def _pill(draw, x, y, w, h, colour):
    r = h // 2
    draw.ellipse([x, y, x + h, y + h], fill=colour)
    draw.ellipse([x + w - h, y, x + w, y + h], fill=colour)
    draw.rectangle([x + r, y, x + w - r, y + h], fill=colour)


def format_value(value, span=None):
    """Digits a person can trust: the printed scale decides how many decimals are shown."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    resolution = (abs(span) if span else max(abs(value), 1.0)) / 200.0
    decimals = int(min(3, max(0, math.floor(-math.log10(resolution) + 0.5))))
    text = '%.*f' % (decimals, value)
    return '0' if float(text) == 0 and decimals == 0 else text


def round_value(value, span=None):
    if value is None or isinstance(value, str):
        return value
    resolution = (abs(span) if span else max(abs(value), 1.0)) / 200.0
    return round(float(value), int(min(4, max(0, math.floor(-math.log10(resolution) + 0.5))) + 1))


def _bgr(rgb):
    return (rgb[2], rgb[1], rgb[0])


def _badge(img, x, y, text, colour, k):
    r = int(17 * k)
    cv2.circle(img, (int(x), int(y)), r + 2, (255, 255, 255), -1, cv2.LINE_AA)
    cv2.circle(img, (int(x), int(y)), r, _bgr(colour), -1, cv2.LINE_AA)
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.62 * k, max(1, int(2 * k)))
    cv2.putText(img, text, (int(x - tw / 2), int(y + th / 2)), cv2.FONT_HERSHEY_SIMPLEX, 0.62 * k, (255, 255, 255),
                max(1, int(2 * k)), cv2.LINE_AA)


def draw_marks(photo, marks, scale, numbered):
    """Reading marks on the (already resized) photo. Coordinates in ``marks`` are source pixels."""
    k = photo.shape[1] / 1920.0
    P = lambda p: (int(round(p[0] * scale)), int(round(p[1] * scale)))
    for item in marks.get('dials') or []:
        g, colour = item.get('geometry') or {}, STATUS.get(item.get('status'), STATUS['needs_review'])[1]
        dial = g.get('dial')
        # the scale numbers the reading rests on: a small ring at each one
        for anchor in g.get('anchors') or []:
            if anchor.get('xy'):
                cv2.circle(photo, P(anchor['xy']), max(5, int(11 * k)), (255, 255, 255), max(2, int(4 * k)), cv2.LINE_AA)
                cv2.circle(photo, P(anchor['xy']), max(5, int(11 * k)), _bgr(colour), max(1, int(2 * k)), cv2.LINE_AA)
        if g.get('pivot') and g.get('tip') and item.get('status') != 'unreadable':
            a, b = P(g['pivot']), P(g['tip'])
            cv2.line(photo, a, b, (255, 255, 255), max(3, int(8 * k)), cv2.LINE_AA)
            cv2.line(photo, a, b, _bgr(colour), max(2, int(4 * k)), cv2.LINE_AA)
            cv2.circle(photo, a, max(4, int(9 * k)), (255, 255, 255), -1, cv2.LINE_AA)
            cv2.circle(photo, a, max(3, int(6 * k)), _bgr(colour), -1, cv2.LINE_AA)
        if numbered and item.get('index') and (g.get('pivot') or dial):
            px, py = g['pivot'] if g.get('pivot') else (dial['cx'], dial['cy'])
            _badge(photo, px * scale - 44 * k, py * scale + 44 * k, str(item['index']), colour, k)
    region = marks.get('region')
    if region:
        a, b = P(region[:2]), P(region[2:])
        cv2.rectangle(photo, a, b, (255, 255, 255), max(2, int(4 * k)), cv2.LINE_AA)
        cv2.rectangle(photo, a, b, (60, 60, 60), max(1, int(1.5 * k)), cv2.LINE_AA)
    for item in marks.get('boxes') or []:
        colour = STATUS.get(item.get('status'), STATUS['needs_review'])[1]
        quad = np.array([P(p) for p in item['quad']], dtype=np.int32)
        cv2.polylines(photo, [quad], True, (255, 255, 255), max(3, int(6 * k)), cv2.LINE_AA)
        cv2.polylines(photo, [quad], True, _bgr(colour), max(2, int(3 * k)), cv2.LINE_AA)
        if numbered and item.get('index'):
            x, y = quad[:, 0].min(), quad[:, 1].min()
            _badge(photo, max(20 * k, x - 6 * k), max(20 * k, y - 6 * k), str(item['index']), colour, k)
    return photo


def _panel_pil(card, k):
    W = WIDTH
    fields = card.get('fields') or []
    pad, left_w = int(56 * k), int(0.60 * W)
    cols = 1 if len(fields) <= 2 else (2 if len(fields) <= 6 else 3)
    rows = max(1, int(math.ceil(len(fields) / float(cols))))
    row_h = int((150 if cols == 1 else 132) * k)
    head_h = int(96 * k)
    details = [(a, b) for a, b in card.get('details') or [] if b not in (None, '')]
    notes = [n for n in card.get('notes') or [] if n][:3]
    right_h = head_h + len(details) * int(40 * k) + (int(18 * k) + len(notes) * int(58 * k) if notes else 0)
    left_h = head_h + rows * row_h
    H = max(left_h, right_h) + int(84 * k)
    img = Image.new('RGB', (W, H), PAPER)
    d = ImageDraw.Draw(img)
    numbered = len(fields) > 1
    # status chip and title
    label, colour = STATUS.get(card.get('status'), STATUS['needs_review'])
    chip_font = _font(27 * k, True)
    cw, ch = _size(chip_font, label)[0] + int(44 * k), int(50 * k)
    y = int(34 * k)
    _pill(d, pad, y, cw, ch, colour)
    d.text((pad + int(22 * k), y + int(9 * k)), label, font=chip_font, fill=PAPER)
    title_font = _font(38 * k, True)
    title = _clip(card.get('title') or 'Inspection', title_font, left_w - cw - pad - int(40 * k))
    d.text((pad + cw + int(22 * k), y + int(2 * k)), title, font=title_font, fill=INK)
    # readings
    col_w = (left_w - pad) // cols
    if not fields:
        d.text((pad, head_h + int(18 * k)), 'No reading', font=_font(70 * k, True), fill=FAINT)
    for i, f in enumerate(fields):
        x, yy = pad + (i % cols) * col_w, head_h + (i // cols) * row_h
        f_label, f_colour = STATUS.get(f.get('status'), STATUS['needs_review'])
        tag = ('%d  ' % (i + 1) if numbered else '') + str(f.get('label') or 'Reading').upper()
        lab_font = _font(23 * k, True)
        d.text((x, yy), _clip(tag, lab_font, col_w - int(170 * k)), font=lab_font, fill=MUTED)
        if f.get('status') != card.get('status') or f.get('status') != 'ok':
            small = _font(19 * k, True)
            tx = x + _size(lab_font, _clip(tag, lab_font, col_w - int(170 * k)))[0] + int(14 * k)
            d.text((tx, yy + int(3 * k)), f_label, font=small, fill=f_colour)
        text = f.get('text')
        unit = f.get('unit') or ''
        big = 86 if cols == 1 else 70
        if text in (None, ''):
            d.text((x, yy + int(34 * k)), '—', font=_font(big * k, True), fill=FAINT)
            continue
        unit_font = _font((44 if cols == 1 else 36) * k)
        unit_w = _size(unit_font, unit)[0] + int(16 * k) if unit else 0
        val_font = _fit(str(text), int(big * k), True, col_w - unit_w - int(30 * k))
        d.text((x, yy + int(30 * k)), str(text), font=val_font, fill=INK if f.get('status') == 'ok' else (70, 76, 86))
        vw, vh = _size(val_font, str(text))
        if unit:
            d.text((x + vw + int(14 * k), yy + int(30 * k) + vh - _size(unit_font, unit)[1] - int(2 * k)), unit,
                   font=unit_font, fill=MUTED)
    # details
    x0 = left_w + int(24 * k)
    d.line([(left_w - int(8 * k), int(34 * k)), (left_w - int(8 * k), H - int(84 * k))], fill=RULE, width=max(1, int(2 * k)))
    key_font, val_font = _font(21 * k, True), _font(24 * k)
    yy = int(40 * k)
    key_w = int(196 * k)
    for key, value in details:
        d.text((x0, yy + int(3 * k)), str(key).upper(), font=key_font, fill=FAINT)
        d.text((x0 + key_w, yy), _clip(value, val_font, W - x0 - key_w - pad), font=val_font, fill=INK)
        yy += int(40 * k)
    if notes:
        yy += int(14 * k)
        note_font = _font(21 * k)
        for note in notes:
            for line in _wrap(note, note_font, W - x0 - pad, 2):
                d.text((x0, yy), line, font=note_font, fill=MUTED)
                yy += int(27 * k)
            yy += int(6 * k)
    # footer
    fy = H - int(58 * k)
    d.line([(pad, fy - int(14 * k)), (W - pad, fy - int(14 * k))], fill=RULE, width=max(1, int(2 * k)))
    foot = _font(19 * k)
    d.text((pad, fy), _clip(card.get('footer') or '', foot, W - 2 * pad), font=foot, fill=FAINT)
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def _panel_cv(card, k):  # pragma: no cover - plain fallback
    fields = card.get('fields') or []
    H = int((150 + 70 * max(1, len(fields)) + 40 * len(card.get('details') or [])) * k)
    img = np.full((H, WIDTH, 3), 255, np.uint8)
    label, colour = STATUS.get(card.get('status'), STATUS['needs_review'])
    y = int(50 * k)
    cv2.putText(img, '%s   %s' % (label, card.get('title') or ''), (int(40 * k), y), cv2.FONT_HERSHEY_SIMPLEX, 1.1 * k,
                _bgr(colour), max(2, int(3 * k)), cv2.LINE_AA)
    for f in fields:
        y += int(70 * k)
        unit = (f.get('unit') or '').replace('°', 'deg ').encode('ascii', 'replace').decode()
        cv2.putText(img, '%s: %s %s' % (f.get('label') or 'Reading', f.get('text') or '-', unit), (int(40 * k), y),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4 * k, (30, 30, 30), max(2, int(3 * k)), cv2.LINE_AA)
    for key, value in card.get('details') or []:
        y += int(40 * k)
        cv2.putText(img, ('%s: %s' % (key, value)).encode('ascii', 'replace').decode(), (int(40 * k), y),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7 * k, (110, 110, 110), max(1, int(2 * k)), cv2.LINE_AA)
    return img


def render(image_bgr, card):
    """Card image (BGR). ``card`` keys: title, status, fields[{label,text,unit,status}],
    details[(key, value)], notes[str], footer, marks{dials[{geometry,status,index}], boxes[{quad,status,index}], region}."""
    h, w = image_bgr.shape[:2]
    scale = WIDTH / float(w)
    photo = cv2.resize(image_bgr, (WIDTH, int(round(h * scale))),
                       interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    numbered = len(card.get('fields') or []) > 1
    draw_marks(photo, card.get('marks') or {}, scale, numbered)
    usable = _PIL and _font(20) is not None
    panel = _panel_pil(card, 1.0) if usable else _panel_cv(card, 1.0)
    return np.vstack([photo, panel])


def encode(card_image, quality=88):
    ok, data = cv2.imencode('.jpg', card_image, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise RuntimeError('Result card could not be encoded')
    return data.tobytes()
