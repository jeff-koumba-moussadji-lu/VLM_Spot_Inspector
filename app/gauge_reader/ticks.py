"""Scale geometry from the graduation marks themselves.

Tick marks are short straight segments that all point at the pointer pivot.
Line segments found in the rectified dial vote for their common convergence
point (the scale centre). The tick midpoints lie on a circle of the dial face,
which an oblique camera sees as an ellipse; fitting that ellipse gives the
linear map from image offsets to the dial's own (undistorted) frame, in which
equal value steps are equal angles. The angles of the ticks in that frame give
the first and last graduation mark. No text is needed for any of this.
"""
import math

import cv2
import numpy as np

from .dial import RECT_RADIUS, vec_to_clock

_LSD = None


def _segments(gray):
    global _LSD
    if _LSD is None:
        try:
            _LSD = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
        except Exception:
            _LSD = False
    if _LSD is False:
        return np.zeros((0, 4), dtype=np.float32)
    lines = _LSD.detect(gray)[0]
    if lines is None:
        return np.zeros((0, 4), dtype=np.float32)
    return lines.reshape(-1, 4)


def _fit_centred_ellipse(P):
    """Least-squares ellipse x'Qx = 1 centred at the origin. Returns Q (2x2) or None."""
    x, y = P[:, 0], P[:, 1]
    A = np.stack([x * x, 2 * x * y, y * y], axis=1)
    try:
        sol, _, _, _ = np.linalg.lstsq(A, np.ones(len(P)), rcond=None)
    except np.linalg.LinAlgError:
        return None
    Q = np.array([[sol[0], sol[1]], [sol[1], sol[2]]], dtype=np.float64)
    vals = np.linalg.eigvalsh(Q)
    if vals[0] <= 0:
        return None
    return Q


def _dial_transform(Q):
    """2x2 map T: image offset -> dial frame (tick ring = unit circle, dial vertical = image vertical)."""
    vals, vecs = np.linalg.eigh(Q)
    A = vecs.dot(np.diag(np.sqrt(vals))).dot(vecs.T)       # symmetric square root: |A p| = 1 on the ellipse
    up = A.dot(np.array([0.0, -1.0]))
    up /= (np.linalg.norm(up) + 1e-12)
    rot = np.array([[-up[1], up[0]], [-up[0], -up[1]]], dtype=np.float64)   # rot . up = (0, -1)
    return rot.dot(A)


def find_ticks(rect_bgr, center=None, seed=11):
    """Locate the graduation marks.

    Returns None or dict with
      center      scale centre (rectified pixels)
      radius      mean tick radius in pixels
      transform   2x2 list T; clock angles in the dial frame come from T.(p - center)
      axis_ratio  minor/major axis of the tick ellipse (1.0 = viewed head-on)
      start, end  clock angles (dial frame) of the first and last graduation mark
      gap_deg     empty angle between end and start
      n           number of 2-degree bins that contain a tick
    """
    size = rect_bgr.shape[0]
    R0 = RECT_RADIUS * size
    if center is None:
        center = (size / 2.0, size / 2.0)
    gray = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    seg = _segments(clahe.apply(gray))
    if len(seg) < 12:
        return None
    x1, y1, x2, y2 = seg[:, 0], seg[:, 1], seg[:, 2], seg[:, 3]
    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    length = np.hypot(x2 - x1, y2 - y1)
    dx, dy = (x2 - x1) / (length + 1e-9), (y2 - y1) / (length + 1e-9)
    rx, ry = mx - center[0], my - center[1]
    rad = np.hypot(rx, ry)
    radial = np.abs(dx * rx + dy * ry) / (rad + 1e-9)
    # short segments anywhere on the face; the radial test is loose because the
    # prior centre (the rim centre) can be well off the pivot on an oblique view
    keep = (length > 0.035 * R0) & (length < 0.30 * R0) & (rad > 0.30 * R0) & (rad < 1.30 * R0) & (radial > 0.60)
    if keep.sum() < 10:
        return None
    mx, my, dx, dy, length, rad = mx[keep], my[keep], dx[keep], dy[keep], length[keep], rad[keep]
    nx, ny = -dy, dx                     # line normals
    off = nx * mx + ny * my              # line: n . p = off
    n = len(mx)
    rng = np.random.RandomState(seed)
    best = None
    tol = 0.022 * R0
    for _ in range(900):
        i, j = rng.randint(0, n, 2)
        det = nx[i] * ny[j] - nx[j] * ny[i]
        if abs(det) < 0.15:
            continue
        cx = (off[i] * ny[j] - off[j] * ny[i]) / det
        cy = (nx[i] * off[j] - nx[j] * off[i]) / det
        if math.hypot(cx - center[0], cy - center[1]) > 0.40 * R0:
            continue
        dist = np.abs(nx * cx + ny * cy - off)
        rc = np.hypot(mx - cx, my - cy)
        inl = (dist < tol) & (rc > 0.40 * R0) & (rc < 1.20 * R0)
        if inl.sum() < 9:
            continue
        # both edges of one tick are two segments: count angular bins, not segments
        ang = (np.degrees(np.arctan2(-(mx[inl] - cx), my[inl] - cy)) % 360.0)
        score = len(np.unique((ang / 3.0).astype(int)))
        if best is None or score > best[0]:
            best = (score, inl.copy(), cx, cy)
    if best is None or best[0] < 9:
        return None
    inl = best[1]
    for _ in range(2):
        A = np.stack([nx[inl], ny[inl]], axis=1)
        sol, _, _, _ = np.linalg.lstsq(A, off[inl], rcond=None)
        cx, cy = float(sol[0]), float(sol[1])
        rc = np.hypot(mx - cx, my - cy)
        inl = (np.abs(nx * cx + ny * cy - off) < tol) & (rc > 0.40 * R0) & (rc < 1.20 * R0)
        if inl.sum() < 9:
            return None
    P = np.stack([mx[inl] - cx, my[inl] - cy], axis=1).astype(np.float64)
    r_mid = np.hypot(P[:, 0], P[:, 1])
    # the graduation ring is the dominant radius among the converging segments
    hist, edges = np.histogram(r_mid, bins=16, range=(0.30 * R0, 1.30 * R0))
    k = int(np.argmax(hist))
    ring = (r_mid > edges[max(0, k - 2)]) & (r_mid < edges[min(len(edges) - 1, k + 3)])
    if ring.sum() < 8:
        return None
    r0 = float(np.median(r_mid[ring]))
    Q = np.eye(2) / (r0 * r0)
    axis_ratio = 1.0
    ang_cover = len(np.unique((np.degrees(np.arctan2(P[ring, 1], P[ring, 0])) % 360 // 20).astype(int)))
    if ring.sum() >= 14 and ang_cover >= 8:
        # an ellipse needs ticks spread over a good part of the turn
        for _ in range(3):
            fit = _fit_centred_ellipse(P[ring])
            if fit is None:
                break
            vals = np.linalg.eigvalsh(fit)
            ratio = math.sqrt(vals[0] / vals[1])
            mean_r = (vals[0] * vals[1]) ** -0.25
            if ratio < 0.50 or not 0.6 * r0 < mean_r < 1.5 * r0:
                break
            Q, axis_ratio = fit, ratio
            rho = np.sqrt(np.einsum('ij,jk,ik->i', P, Q, P))
            again = np.abs(rho - 1.0) < 0.085
            if again.sum() < 10:
                break
            ring = again
    T = _dial_transform(Q)
    D = P[ring].dot(T.T)
    phis = np.sort(np.array([vec_to_clock(a, b) for a, b in D]))
    if len(phis) < 8:
        return None
    occupied = np.unique((phis / 2.0).astype(int)) * 2.0
    start, end, extent, count = _main_arc(occupied)
    result = {'center': (cx, cy), 'radius': float(np.median(np.hypot(P[ring, 0], P[ring, 1]))),
              'transform': T.tolist(), 'axis_ratio': float(axis_ratio), 'phis': phis.tolist(),
              'n': int(count), 'start': start, 'end': end, 'gap_deg': float(360.0 - extent),
              'segments': int(ring.sum()), 'arc_from': 'segments'}
    # radial band occupied by the ticks (dial frame), then a denser look at the same band
    rho = np.hypot(D[:, 0], D[:, 1])
    half_len = 0.5 * float(np.median(length[inl][ring])) * math.sqrt(abs(np.linalg.det(T)))
    band = (float(np.percentile(rho, 20)) - half_len, float(np.percentile(rho, 80)) + half_len)
    dense = _arc_from_band(gray, (cx, cy), T, band)
    if dense is not None:
        d_start, d_end, d_extent = dense
        # accept the dense arc when it agrees with the segment arc or extends it
        if d_extent >= extent - 6.0 and d_extent <= 345.0 and \
                _within(d_start, start, 40.0) and _within(d_end, end, 40.0):
            result.update(start=d_start, end=d_end, gap_deg=float(360.0 - d_extent), arc_from='tick_band')
    return result


def _within(a, b, tol):
    return abs(((a - b + 180.0) % 360.0) - 180.0) <= tol


def _arc_from_band(gray, center, T, band, step=0.5):
    """Angular extent of the tick band from image contrast along the ring.

    Ticks are dark radial strokes: along the ring they make the intensity
    alternate rapidly with angle. The local alternation energy marks the
    graduated part of the ring more completely than individual line segments.
    Returns (start, end, extent_deg) in dial-frame clock angles, or None.
    """
    Ti = np.linalg.inv(T)
    phis = np.arange(0.0, 360.0, step, dtype=np.float32)
    lo, hi = max(0.5, band[0]), min(1.5, band[1])
    if hi - lo < 0.02:
        return None
    rhos = np.linspace(lo, hi, 7, dtype=np.float32)
    ang = np.radians(phis)
    ux, uy = -np.sin(ang), np.cos(ang)                           # clock convention
    X = center[0] + rhos[:, None] * (Ti[0, 0] * ux + Ti[0, 1] * uy)[None, :]
    Y = center[1] + rhos[:, None] * (Ti[1, 0] * ux + Ti[1, 1] * uy)[None, :]
    h, w = gray.shape
    inside = ((X >= 1) & (X < w - 1) & (Y >= 1) & (Y < h - 1)).all(axis=0)
    samp = cv2.remap(gray.astype(np.float32), X.astype(np.float32), Y.astype(np.float32), cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)
    prof = samp.mean(axis=0)                                     # ticks are radial: average across the band
    # alternation energy: absolute angular derivative, smoothed over ~8 degrees
    d = np.abs(np.diff(np.concatenate([prof, prof[:1]])))
    k = int(round(8.0 / step))
    pad = np.concatenate([d[-k:], d, d[:k]])
    energy = np.convolve(pad, np.ones(k) / k, mode='same')[k:-k]
    energy[~inside] = 0.0
    ref = float(np.percentile(energy, 75))
    floor = float(np.percentile(energy, 10))
    if ref - floor < 1.0:
        return None
    on = energy > floor + 0.38 * (ref - floor)
    occupied = phis[on]
    if len(occupied) < 60:
        return None
    start, end, extent, _ = _main_arc(np.unique((occupied / 2.0).astype(int)) * 2.0, max_step=14.0)
    if extent < 120.0:
        return None
    # the smoothing window widens the arc by about half its width at each end
    shrink = 0.5 * 8.0 - 1.0
    return float((start + shrink) % 360.0), float((end - shrink) % 360.0), float(extent - 2 * shrink)


def _main_arc(occupied, max_step=22.0):
    """Longest run of tick bins without a hole wider than ``max_step`` degrees.

    Stray segments (label text, a stop pin) form short separate runs and are
    ignored. Returns (start, end, extent_deg, bins_in_run).
    """
    occ = np.sort(np.asarray(occupied, dtype=np.float64))
    n = len(occ)
    if n == 0:
        return 0.0, 0.0, 0.0, 0
    steps = np.diff(np.concatenate([occ, [occ[0] + 360.0]]))
    breaks = [i for i in range(n) if steps[i] > max_step]
    if not breaks:
        # a full ring: cut it at its widest hole
        g = int(np.argmax(steps))
        return float(occ[(g + 1) % n] % 360.0), float(occ[g] % 360.0), float(360.0 - steps[g]), n
    best = None
    for bi, b in enumerate(breaks):
        first = (b + 1) % n
        last = breaks[(bi + 1) % len(breaks)]
        count = (last - first) % n + 1
        extent = (occ[last] - occ[first]) % 360.0
        if best is None or extent > best[2]:
            best = (float(occ[first] % 360.0), float(occ[last] % 360.0), float(extent), int(count))
    return best
