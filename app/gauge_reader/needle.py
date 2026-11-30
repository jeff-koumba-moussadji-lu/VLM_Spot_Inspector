"""Pointer (needle) measurement on a rectified dial.

A live pointer is a straight structure that leaves the pivot and stays darker
(or lighter) than its angular surroundings ALONG ITS WHOLE LENGTH. For a grid of
candidate pivots the dial is sampled along rays; the contrast of each ray
against the dial on both sides of it is computed at every radius, and a low
percentile of that contrast along the ray is the ray's score. Text, tick marks
and stickers cover only part of a ray and score near zero; the short broad
counterweight covers only the inner part and loses to the long tip.

The direction is refined by fitting the contrast ridge with
angle(r) = angle0 + e / r, whose asymptote angle0 is the pointer direction even
when the pivot guess is a few pixels off. Angles use the clock convention of
dial.py.
"""
import math

import cv2
import numpy as np

from .dial import RECT_RADIUS, clock_to_vec

ANGLE_STEP = 0.5
_SIDE_NEAR = 3.5     # degrees: start of the side windows used as local background
_SIDE_FAR = 16.0     # degrees: end of the side windows


def _polar(img, pivots, radii, phis):
    """Sample ``img`` (float32, 1 or 3 channels) along rays: [n_pivot, n_phi, n_r(, c)]."""
    vx = np.array([clock_to_vec(p)[0] for p in phis], dtype=np.float32)
    vy = np.array([clock_to_vec(p)[1] for p in phis], dtype=np.float32)
    px = np.array([p[0] for p in pivots], dtype=np.float32)
    py = np.array([p[1] for p in pivots], dtype=np.float32)
    X = px[:, None, None] + radii[None, None, :] * vx[None, :, None]
    Y = py[:, None, None] + radii[None, None, :] * vy[None, :, None]
    shape = X.shape
    Xf = np.ascontiguousarray(X.reshape(-1, shape[2]))
    Yf = np.ascontiguousarray(Y.reshape(-1, shape[2]))
    out = np.empty(Xf.shape, dtype=np.float32)
    # cv2.remap limits a map to 32767 rows: process in blocks
    for s in range(0, Xf.shape[0], 20000):
        out[s:s + 20000] = cv2.remap(img, Xf[s:s + 20000], Yf[s:s + 20000], cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_REPLICATE)
    return out.reshape(shape)


def _side_background(G, near_deg=_SIDE_NEAR, far_deg=_SIDE_FAR):
    """Mean of the two angular side windows for every ray sample. G: [P, A, N]."""
    A = G.shape[1]
    near = int(round(near_deg / ANGLE_STEP))
    far = int(round(far_deg / ANGLE_STEP))
    width = far - near + 1
    pad = np.concatenate([G[:, -far:], G, G[:, :far]], axis=1)
    csum = np.cumsum(pad, axis=1, dtype=np.float64)
    csum = np.concatenate([np.zeros_like(csum[:, :1]), csum], axis=1)
    idx = np.arange(A) + far                      # position of sample a in `pad`
    left = (csum[:, idx - near + 1] - csum[:, idx - far]) / width
    right = (csum[:, idx + far + 1] - csum[:, idx + near]) / width
    return left.astype(np.float32), right.astype(np.float32)


def _contrast(gray, pivots, radii, phis):
    """Ridge contrast of every ray sample against both angular sides: (dark, bright, G)."""
    G = _polar(gray, pivots, radii, phis)                       # [P, A, N]
    # contrast against the nearer of the two sides: a step edge (sticker, shadow) is not a ridge.
    # Two window widths: slim pointers and broad tapered ones.
    left, right = _side_background(G)
    dark = np.minimum(left, right) - G
    bright = G - np.maximum(left, right)
    left, right = _side_background(G, 9.0, 28.0)
    dark = np.maximum(dark, np.minimum(left, right) - G)
    bright = np.maximum(bright, G - np.maximum(left, right))
    return dark, bright, G


def find_needle(rect_bgr, center=None, ref_radius=None, max_candidates=4, search=0.10, reach=1.30):
    """Return pointer candidates, best first.

    center      expected pivot in rectified pixels (default: canvas centre)
    ref_radius  radius of the graduation ring in rectified pixels
    Each candidate: phi, pivot, tip, length_frac (tip distance / ref_radius),
    tail_frac, contrast, polarity, redness, colourful, ambiguous, score.
    """
    size = rect_bgr.shape[0]
    if center is None:
        center = (size / 2.0, size / 2.0)
    if ref_radius is None:
        ref_radius = 0.80 * RECT_RADIUS * size
    Rr = float(ref_radius)
    img = cv2.GaussianBlur(rect_bgr, (0, 0), 1.0).astype(np.float32)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    phis = np.arange(0.0, 360.0, ANGLE_STEP, dtype=np.float32)
    step = max(1.0, Rr / 80.0)
    radii = np.arange(0.12 * Rr, reach * Rr, step, dtype=np.float32)
    frac = radii / Rr
    core = (frac >= 0.24) & (frac <= 0.74)
    offs = np.linspace(-search, search, 7) * Rr
    grid = float(offs[1] - offs[0])
    coarse = [(center[0] + dx, center[1] + dy) for dy in offs for dx in offs]
    two_stage = grid > 3.0
    # a wide pivot grid cannot hit a slim pointer exactly: search it on a blurred image first
    first = cv2.GaussianBlur(gray, (0, 0), 0.45 * grid) if two_stage else gray
    dark, bright, G = _contrast(first, coarse, radii, phis)
    mid_p = len(coarse) // 2
    face = float(np.median(G[mid_p][:, core]))
    prefer = 'dark' if face >= 95 else 'bright'
    out = []
    for polarity, C in (('dark', dark), ('bright', bright)):
        S = np.percentile(C[:, :, core], 25, axis=2)            # [P, A]
        best_p = int(np.argmax(S.max(axis=1)))
        pivots, Cp, Sp = coarse, C, S
        if two_stage:
            fine_offs = np.linspace(-grid, grid, 5)
            pivots = [(coarse[best_p][0] + dx, coarse[best_p][1] + dy) for dy in fine_offs for dx in fine_offs]
            d2, b2, _ = _contrast(gray, pivots, radii, phis)
            Cp = d2 if polarity == 'dark' else b2
            Sp = np.percentile(Cp[:, :, core], 25, axis=2)
            best_p = int(np.argmax(Sp.max(axis=1)))
        noise = float(np.median(np.abs(Cp[best_p][:, core]))) + 1.0
        s = Sp[best_p].copy()
        n_ang = len(phis)
        for _ in range(max_candidates + 1):
            a = int(np.argmax(s))
            if s[a] < max(2.5, 1.6 * noise):
                break
            item = _describe(Cp[best_p], Sp[best_p], a, phis, radii, frac, Rr, pivots[best_p], polarity, noise, img)
            w = int(round(8.0 / ANGLE_STEP))
            s[(np.arange(a - w, a + w + 1)) % n_ang] = -1e9
            if item is None:
                continue
            if polarity != prefer:
                item['score'] *= 0.55
            out.append(item)
    out.sort(key=lambda z: -z['score'])
    final = []
    for it in out:
        if any(abs(((it['phi'] - f['phi'] + 180) % 360) - 180) < 7 for f in final):
            continue
        final.append(it)
    # a coloured pointer (red, orange, yellow) is normally a set-point or drag marker:
    # the live pointer is the neutral one when both exist
    neutral = [f for f in final if not f['colourful']]
    if neutral and final and final[0]['colourful'] and neutral[0]['score'] > 0.35 * final[0]['score']:
        final = neutral + [f for f in final if f['colourful']]
    return final[:max_candidates]


def _run_end(on, frac, start_frac, gap):
    """Index of the last sample of the run that starts near the pivot; None if no run."""
    end, miss, started = None, 0, False
    for i, v in enumerate(on):
        if frac[i] < start_frac:
            continue
        if v:
            end, miss, started = i, 0, True
        else:
            miss += 1
            if started and miss > gap:
                break
            if not started and frac[i] > 0.45:
                break
    return end


def _describe(C, S, a, phis, radii, frac, Rr, pivot, polarity, noise, img):
    """Measure one candidate ray: refined direction, length, tail, thickness, colour."""
    n_ang = len(phis)
    level = float(S[a])
    w = int(round(4.0 / ANGLE_STEP))
    idx = (np.arange(a - w, a + w + 1)) % n_ang
    seg = np.clip(C[idx], 0, None)                              # [2w+1, N]
    offs_deg = (np.arange(-w, w + 1)) * ANGLE_STEP
    ridge = seg.max(axis=0)
    thr = max(0.35 * level, 1.2 * noise)
    on = ridge > thr
    gap = max(2, int(round(0.08 * len(radii))))
    end = _run_end(on, frac, 0.20, gap)
    if end is None:
        return None
    length_frac = float(frac[end])
    if length_frac < 0.45:
        return None
    # unbiased direction: angle(r) = angle0 + e / r  (e = perpendicular pivot error)
    use = (frac >= 0.22) & (np.arange(len(radii)) <= end) & on
    if use.sum() < 6:
        return None
    wsum = seg[:, use].sum(axis=0)
    cen = (seg[:, use] * offs_deg[:, None]).sum(axis=0) / np.maximum(wsum, 1e-6)
    r_use = radii[use].astype(np.float64)
    A = np.stack([np.ones_like(r_use), 1.0 / r_use], axis=1)
    wt = np.sqrt(np.minimum(wsum, np.median(wsum) * 2.0))
    sol, _, _, _ = np.linalg.lstsq(A * wt[:, None], cen * wt, rcond=None)
    d_phi, e_deg = float(sol[0]), float(sol[1])
    if abs(d_phi) > 4.0:
        d_phi, e_deg = 0.0, 0.0
    phi = float(phis[a] + d_phi) % 360.0
    vx, vy = clock_to_vec(phi)
    e_px = max(-0.12 * Rr, min(0.12 * Rr, math.radians(e_deg)))
    # the unit vector of increasing clock angle is (-vy, vx)
    px, py = pivot[0] + e_px * (-vy), pivot[1] + e_px * vx
    # opposite end (counterweight)
    opp = int(round(((phis[a] + 180.0) % 360.0) / ANGLE_STEP)) % n_ang
    span = int(round(8.0 / ANGLE_STEP))
    opp_idx = (np.arange(opp - span, opp + span + 1)) % n_ang
    opp_on = np.clip(C[opp_idx], 0, None).max(axis=0) > thr
    tail_end = _run_end(opp_on, frac, 0.16, gap)
    tail_frac = float(frac[tail_end]) if tail_end is not None else 0.0
    # thickness from the angular width of the ridge at mid length
    mid = int(np.argmin(np.abs(frac - 0.5 * length_frac)))
    prof = np.clip(C[:, mid], 0, None)
    half = 0.5 * float(prof[a])
    width = 1
    for d in range(1, int(round(14.0 / ANGLE_STEP))):
        if prof[(a + d) % n_ang] > half:
            width += 1
        else:
            break
    for d in range(1, int(round(14.0 / ANGLE_STEP))):
        if prof[(a - d) % n_ang] > half:
            width += 1
        else:
            break
    thickness = math.radians(width * ANGLE_STEP) * float(radii[mid]) / Rr
    # both ends at one common radius near the hub: a pointer tapers towards its tip, the counterweight does not
    common = int(np.argmin(np.abs(frac - 0.5 * max(0.2, min(length_frac, tail_frac or length_frac)))))

    def _width_at(centre):
        col = np.clip(C[:, common], 0, None)
        peak = float(col[centre])
        if peak <= 0:
            return 0.0
        count = 1
        for sign in (1, -1):
            for d in range(1, int(round(20.0 / ANGLE_STEP))):
                if col[(centre + sign * d) % n_ang] > 0.5 * peak:
                    count += 1
                else:
                    break
        return math.radians(count * ANGLE_STEP) * float(radii[common]) / Rr
    tip_width = _width_at(a)
    opp_centre = int(opp_idx[int(np.argmax(np.clip(C[opp_idx, common], 0, None)))])
    tail_width = _width_at(opp_centre) if tail_frac > 0 else 0.0
    # colour along the pointer
    ts = np.linspace(0.30, 0.90, 24) * length_frac * Rr
    xs = np.clip((px + vx * ts).astype(int), 0, img.shape[1] - 1)
    ys = np.clip((py + vy * ts).astype(int), 0, img.shape[0] - 1)
    bgr = img[ys, xs]
    mx = bgr.max(axis=1)
    mn = bgr.min(axis=1)
    sat = float(np.median((mx - mn) / (mx + 1.0)))
    redness = float(np.median(bgr[:, 2] - np.maximum(bgr[:, 1], bgr[:, 0])))
    warm = float(np.median(bgr[:, 2] - bgr[:, 0]))
    colourful = bool(sat > 0.42 and warm > 35)
    tip = (px + vx * length_frac * Rr, py + vy * length_frac * Rr)
    ambiguous = tail_frac > 0.75 * length_frac
    score = (level / (noise + 1e-6)) ** 0.5 * min(1.0, length_frac / 0.85)
    if thickness > 0.20:
        score *= 0.7
    return {'phi': phi, 'pivot': [float(px), float(py)], 'tip': [float(tip[0]), float(tip[1])],
            'length_frac': length_frac, 'tail_frac': tail_frac, 'contrast': level, 'polarity': polarity,
            'redness': redness, 'saturation': sat, 'colourful': colourful, 'thickness_frac': float(thickness),
            'tip_width': float(tip_width), 'tail_width': float(tail_width),
            'ambiguous': bool(ambiguous), 'score': float(score), 'noise': noise}


def thin_tip_opposite(rect_bgr, needle, ref_radius):
    """A long thin pointer tip on the far side of the hub, when the ray search locked on a broad counterweight.

    Bimetal thermometers (Ashcroft Maxivision and similar) carry a broad counterweight almost as long as the
    thin tip. The ray search can lock on the broad part, and from an oblique view the hub is not where the
    scale centre puts it, so the opposite ray misses the thin tip. This looks for a long, thin straight line
    on the other side of the hub, nearly in line with the chosen part, while the chosen part is broad.
    Returns {'end': (x, y) far end in rect pixels, 'length_frac', 'width_frac', 'angle_off_deg'} or None.
    """
    Rr = float(ref_radius)
    if needle.get('tip_width', 0.0) < 0.06:            # the chosen part is already a thin pointer
        return None
    gray = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY)
    if needle.get('polarity') == 'bright':
        gray = 255 - gray
    gf = gray.astype(np.float32)
    k = max(5, int(round(0.08 * Rr)) | 1)
    bg = cv2.morphologyEx(gf, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    diff = np.clip(bg - gf, 0, 255).astype(np.uint8)
    _, mask = cv2.threshold(diff, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    lines = cv2.HoughLinesP(mask, 1, np.pi / 360, threshold=max(10, int(0.25 * Rr)),
                            minLineLength=max(8, int(0.45 * Rr)), maxLineGap=max(2, int(0.06 * Rr)))
    if lines is None:
        return None
    ux, uy = clock_to_vec(needle['phi'])
    px, py = needle['pivot']
    best = None
    for x1, y1, x2, y2 in lines[:, 0, :]:
        d = np.array([x2 - x1, y2 - y1], dtype=np.float64)
        length = float(np.hypot(d[0], d[1]))
        if length <= 0:
            continue
        d /= length
        off_deg = math.degrees(math.acos(min(1.0, abs(d[0] * ux + d[1] * uy))))
        if off_deg > 20.0:                            # oblique views bend the apparent line through the hub
            continue
        t1 = (x1 - px) * ux + (y1 - py) * uy
        t2 = (x2 - px) * ux + (y2 - py) * uy
        if min(t1, t2) > -0.45 * Rr or max(t1, t2) > 0.25 * Rr:   # reaches well past the hub, on the other side
            continue
        if abs(-d[1] * (px - x1) + d[0] * (py - y1)) > 0.20 * Rr:     # its line passes near the hub
            continue
        r1, r2 = math.hypot(x1 - px, y1 - py), math.hypot(x2 - px, y2 - py)
        if max(r1, r2) > 1.40 * Rr:                   # stays on the dial
            continue
        end = (float(x1), float(y1)) if r1 > r2 else (float(x2), float(y2))
        # thickness of the mask across the segment's middle
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        width = 0
        for o in np.arange(-0.10 * Rr, 0.10 * Rr, 1.0):
            x, y = int(round(cx - d[1] * o)), int(round(cy + d[0] * o))
            if 0 <= x < mask.shape[1] and 0 <= y < mask.shape[0] and mask[y, x]:
                width += 1
        width_frac = width / Rr
        if width_frac > 0.045 or needle['tip_width'] < 1.8 * width_frac:
            continue
        if best is None or length > best['length_frac'] * Rr:
            best = {'end': end, 'length_frac': length / Rr, 'width_frac': width_frac, 'angle_off_deg': off_deg,
                    'reach_frac': max(r1, r2) / Rr}
    return best
