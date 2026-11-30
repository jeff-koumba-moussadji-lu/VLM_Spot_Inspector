"""Rendered analog gauge used by the gauge tests. A drawing, not a photograph:
it establishes that the code path works, never reading accuracy on real gauges."""
import math


def clock_point(center, radius, clock_deg):
    """Point at ``clock_deg`` degrees clockwise from 6 o'clock (image coordinates)."""
    a = math.radians(clock_deg)
    return (center[0] - radius * math.sin(a), center[1] + radius * math.cos(a))


def render(value, lo=0.0, hi=10.0, majors=11, unit='bar', size=(1066, 600), center=None, radius=None,
           start=45.0, end=315.0, background=(128, 110, 96)):
    """Return (BGR image, pivot, radius) of a dial whose pointer shows ``value``."""
    import cv2
    import numpy as np
    w, h = size
    image = np.full((h, w, 3), background, dtype=np.uint8)
    cx, cy = center or (w // 2, h // 2)
    r = radius or int(0.40 * h)
    cv2.circle(image, (cx, cy), int(r * 1.08), (40, 40, 40), -1, cv2.LINE_AA)
    cv2.circle(image, (cx, cy), r, (245, 245, 245), -1, cv2.LINE_AA)
    minors = (majors - 1) * 5
    for i in range(minors + 1):
        phi = start + (end - start) * i / float(minors)
        major = i % 5 == 0
        p0 = clock_point((cx, cy), r * 0.90, phi)
        p1 = clock_point((cx, cy), r * (0.76 if major else 0.82), phi)
        cv2.line(image, (int(round(p0[0])), int(round(p0[1]))), (int(round(p1[0])), int(round(p1[1]))),
                 (15, 15, 15), 3 if major else 1, cv2.LINE_AA)
    scale = r / 330.0
    for j in range(majors):
        number = lo + (hi - lo) * j / float(majors - 1)
        text = ('%g' % number)
        phi = start + (end - start) * j / float(majors - 1)
        px, py = clock_point((cx, cy), r * 0.62, phi)
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 1.0 * scale, 2)
        cv2.putText(image, text, (int(px - tw / 2.0), int(py + th / 2.0)), cv2.FONT_HERSHEY_SIMPLEX, 1.0 * scale,
                    (10, 10, 10), 2, cv2.LINE_AA)
    (tw, th), _ = cv2.getTextSize(unit, cv2.FONT_HERSHEY_SIMPLEX, 0.9 * scale, 2)
    cv2.putText(image, unit, (int(cx - tw / 2.0), int(cy + r * 0.42)), cv2.FONT_HERSHEY_SIMPLEX, 0.9 * scale,
                (10, 10, 10), 2, cv2.LINE_AA)
    phi = start + (end - start) * (value - lo) / float(hi - lo)
    tip = clock_point((cx, cy), r * 0.80, phi)
    tail = clock_point((cx, cy), r * 0.18, phi + 180.0)
    cv2.line(image, (int(round(tail[0])), int(round(tail[1]))), (int(round(tip[0])), int(round(tip[1]))),
             (20, 20, 20), max(3, int(6 * scale)), cv2.LINE_AA)
    cv2.circle(image, (cx, cy), max(4, int(14 * scale)), (30, 30, 30), -1, cv2.LINE_AA)
    return image, (cx, cy), r


def png_bytes(image):
    import cv2
    ok, data = cv2.imencode('.png', image)
    assert ok
    return data.tobytes()


def render_display(rows=(('Motor speed used', 'rpm', '893.45'), ('Output frequency', 'Hz', '45.00'),
                         ('Motor current', 'A', '45.29')), size=(1920, 1080), header='Auto   PUMP-7   11:07'):
    """A drawn LCD keypad screen: per row a label (top left), its unit (below it) and a large value (right)."""
    import cv2
    import numpy as np
    w, h = size
    image = np.full((h, w, 3), (52, 50, 48), dtype=np.uint8)
    x0, y0, x1, y1 = int(0.22 * w), int(0.14 * h), int(0.78 * w), int(0.86 * h)
    cv2.rectangle(image, (x0 - 30, y0 - 30), (x1 + 30, y1 + 30), (25, 25, 25), -1)
    cv2.rectangle(image, (x0, y0), (x1, y1), (250, 240, 225), -1)
    ink = (120, 40, 40)
    s = h / 1080.0
    cv2.putText(image, header, (x0 + 20, y0 + int(50 * s)), cv2.FONT_HERSHEY_SIMPLEX, 1.2 * s, ink, 2, cv2.LINE_AA)
    top = y0 + int(80 * s)
    step = (y1 - top - int(20 * s)) // max(1, len(rows))
    for index, (label, unit, value) in enumerate(rows):
        ry = top + index * step
        cv2.rectangle(image, (x0 + 14, ry + 8), (x1 - 14, ry + step - 8), ink, 2)
        cv2.putText(image, label, (x0 + 30, ry + int(0.36 * step)), cv2.FONT_HERSHEY_SIMPLEX, 1.25 * s, ink, 2, cv2.LINE_AA)
        cv2.putText(image, unit, (x0 + 30, ry + int(0.80 * step)), cv2.FONT_HERSHEY_SIMPLEX, 1.25 * s, ink, 2, cv2.LINE_AA)
        (tw, th), _ = cv2.getTextSize(value, cv2.FONT_HERSHEY_SIMPLEX, 3.4 * s, 6)
        cv2.putText(image, value, (x1 - 40 - tw, ry + int(0.5 * step) + th // 2), cv2.FONT_HERSHEY_SIMPLEX, 3.4 * s, ink, 6, cv2.LINE_AA)
    return image
