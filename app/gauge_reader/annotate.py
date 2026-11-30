"""Marked image: draw only geometry that was measured in this photograph.

Green  : pointer, from the measured pivot to the measured tip.
Cyan   : scale numbers that were recognised and used (or commissioned anchors,
         drawn as hollow squares and labelled as commissioned).
Yellow : the detected dial rim.
Nothing is drawn for a reading that has no geometric support.
"""
import cv2
import numpy as np

GREEN = (60, 220, 60)
CYAN = (230, 200, 40)
YELLOW = (40, 210, 255)
WHITE = (255, 255, 255)
DARK = (35, 25, 16)
RED = (60, 60, 235)


def _fmt(value):
    if value is None:
        return 'no reading'
    a = abs(value)
    if a >= 100:
        return '%.0f' % value
    if a >= 10:
        return '%.1f' % value
    return '%.2f' % value


def _ascii(unit):
    """The built-in drawing font has no degree sign or superscripts."""
    if not unit:
        return unit
    for a, b in (('\u00b0', 'deg'), ('\u00b2', '2'), ('\u00b3', '3'), ('\u2103', 'degC'), ('\u2109', 'degF'),
                 ('\u00b5', 'u')):
        unit = unit.replace(a, b)
    return unit.encode('ascii', 'replace').decode('ascii')


def summary_line(result):
    status = result.get('status', 'unreadable')
    parts = []
    for r in (result.get('readings') or [])[:3]:
        parts.append('%s %s' % (_fmt(r.get('value')), _ascii(r.get('unit')) or '(unit?)'))
    text = ' | '.join(parts) if parts else 'no reading'
    tag = {'ok': 'READ', 'needs_review': 'REVIEW', 'unreadable': 'UNREADABLE'}.get(status, status.upper())
    return '%s  %s' % (tag, text)


def draw(image_bgr, result, max_side=1600):
    """Return an annotated copy (BGR). Works for every status."""
    img = image_bgr.copy()
    h, w = img.shape[:2]
    k = max(1.0, max(h, w) / 1100.0)
    thick = max(2, int(round(2 * k)))
    geo = result.get('geometry') or {}
    dial = geo.get('dial')
    if dial:
        cv2.circle(img, (int(round(dial['cx'])), int(round(dial['cy']))), int(round(dial['r'])), YELLOW, max(1, thick - 1), cv2.LINE_AA)
    for a in geo.get('anchors') or []:
        x, y = a['xy']
        if a.get('commissioned'):
            s = int(5 * k)
            cv2.rectangle(img, (int(x - s), int(y - s)), (int(x + s), int(y + s)), CYAN, max(1, thick - 1))
        elif a.get('box'):
            cv2.polylines(img, [np.asarray(a['box'], dtype=np.int32)], True, CYAN, max(1, thick - 1), cv2.LINE_AA)
        else:
            cv2.circle(img, (int(x), int(y)), int(4 * k), CYAN, max(1, thick - 1), cv2.LINE_AA)
    for e in geo.get('scale_ends') or []:
        x, y = e['xy']
        cv2.drawMarker(img, (int(x), int(y)), CYAN, cv2.MARKER_TILTED_CROSS, int(12 * k), max(1, thick - 1))
    if geo.get('pivot') and geo.get('tip') and result.get('status') != 'unreadable':
        p = tuple(int(round(v)) for v in geo['pivot'])
        t = tuple(int(round(v)) for v in geo['tip'])
        cv2.line(img, p, t, DARK, thick + 2, cv2.LINE_AA)
        cv2.line(img, p, t, GREEN, thick, cv2.LINE_AA)
        cv2.circle(img, p, int(5 * k), GREEN, max(1, thick - 1), cv2.LINE_AA)
    text = summary_line(result)
    scale = 0.75 * k
    (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, max(1, thick - 1))
    bar = th + base + int(14 * k)
    color = {'ok': (40, 110, 40), 'needs_review': (20, 110, 170)}.get(result.get('status'), (60, 60, 60))
    canvas = np.zeros((h + bar, w, 3), dtype=np.uint8)
    canvas[:bar] = color
    canvas[bar:] = img
    cv2.putText(canvas, text, (int(8 * k), th + int(7 * k)), cv2.FONT_HERSHEY_SIMPLEX, scale, WHITE, max(1, thick - 1), cv2.LINE_AA)
    if max(canvas.shape[:2]) > max_side:
        f = max_side / float(max(canvas.shape[:2]))
        canvas = cv2.resize(canvas, (int(canvas.shape[1] * f), int(canvas.shape[0] * f)), interpolation=cv2.INTER_AREA)
    return canvas


def draw_display(image_bgr, result, max_side=1600):
    """Marked image for a display reading: the region that was read and every field with its value."""
    import cv2
    import numpy as np
    image = image_bgr.copy()
    scale = min(1.0, max_side / float(max(image.shape[:2])))
    if scale < 1.0:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok = result.get('status') == 'ok'
    region = (result.get('geometry') or {}).get('display')
    if region:
        cv2.rectangle(image, (int(region['x0'] * scale), int(region['y0'] * scale)),
                      (int(region['x1'] * scale), int(region['y1'] * scale)), (0, 215, 255), 2, cv2.LINE_AA)
    thickness = max(2, int(round(image.shape[1] / 640.0)))
    for field in result.get('fields') or []:
        quad = np.array([[p[0] * scale, p[1] * scale] for p in field['box']], dtype=np.int32)
        cv2.polylines(image, [quad], True, (0, 200, 0) if ok else (255, 200, 0), thickness, cv2.LINE_AA)
    parts = ['%s %s' % (f.get('text'), _ascii(f.get('unit')) or '(unit?)') for f in (result.get('fields') or [])[:6]]
    text = ('READ   ' if ok else 'REVIEW   ' if parts else 'NO READING') + '   |   '.join(parts)
    bar = max(28, int(image.shape[0] * 0.045))
    out = np.zeros((image.shape[0] + bar, image.shape[1], 3), dtype=np.uint8)
    out[:bar] = (34, 120, 34) if ok else ((20, 110, 175) if parts else (60, 60, 60))
    out[bar:] = image
    size = bar / 46.0
    while size > 0.3 and cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, size, 1)[0][0] > image.shape[1] - 12:
        size *= 0.92
    cv2.putText(out, text, (6, int(bar * 0.72)), cv2.FONT_HERSHEY_SIMPLEX, size, (255, 255, 255), max(1, int(size * 2)), cv2.LINE_AA)
    return out
