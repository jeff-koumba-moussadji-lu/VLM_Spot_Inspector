"""Dial localisation: find gauge faces in a photograph and rectify them.

Pure NumPy/OpenCV (4.x), Python 3.8 compatible. No learned weights.

Geometry conventions used across this package
---------------------------------------------
* Image coordinates: x to the right, y down, pixels of the image passed in.
* "Clock angle" phi: degrees measured CLOCKWISE on screen starting at the
  6 o'clock direction (straight down). 90 = 9 o'clock, 180 = 12 o'clock,
  270 = 3 o'clock. A conventional pressure gauge starts near phi=45 and ends
  near phi=315 with values increasing as phi increases.
* Rectified dial: a square canvas of side ``size`` in which the gauge face is a
  circle of radius ``RECT_RADIUS * size`` centred in the canvas and the gauge's
  vertical axis is the canvas vertical axis.
"""
import math

import cv2
import numpy as np

RECT_RADIUS = 0.36  # dial radius as a fraction of the rectified canvas side


def clock_to_vec(phi_deg):
    p = math.radians(phi_deg)
    return -math.sin(p), math.cos(p)


def vec_to_clock(dx, dy):
    return math.degrees(math.atan2(-dx, dy)) % 360.0


def _work_image(gray, long_side=800):
    h, w = gray.shape[:2]
    scale = min(1.0, float(long_side) / max(h, w))
    if scale < 1.0:
        small = cv2.resize(gray, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
    else:
        small = gray
    return small, scale


def _edge_support(mag, gx, gy, cx, cy, r, samples=96):
    """Per-sample edge strength on a circle where the gradient is radial."""
    h, w = mag.shape
    ang = np.linspace(0, 2 * np.pi, samples, endpoint=False)
    best = np.zeros(samples, dtype=np.float32)
    inside = np.zeros(samples, dtype=bool)
    ca, sa = np.cos(ang), np.sin(ang)
    for dr in (-2, -1, 0, 1, 2):
        xs = cx + (r + dr) * ca
        ys = cy + (r + dr) * sa
        ok = (xs >= 1) & (xs < w - 1) & (ys >= 1) & (ys < h - 1)
        xi = np.clip(xs.astype(int), 0, w - 1)
        yi = np.clip(ys.astype(int), 0, h - 1)
        m = mag[yi, xi]
        dot = np.abs(gx[yi, xi] * ca + gy[yi, xi] * sa) / (m + 1e-6)
        val = np.where(ok, m * (dot > 0.8), 0)
        best = np.maximum(best, val)
        inside |= ok
    return best, inside


def find_circles(gray, min_frac=0.045, max_frac=0.62, max_candidates=10):
    """Candidate gauge rims as circles.

    Returns a list of dicts with cx, cy, r (full-resolution pixels), ``support``
    (fraction of the visible rim lying on a radial edge) and ``visible``
    (fraction of the rim inside the frame).
    """
    small, scale = _work_image(gray)
    h, w = small.shape
    blur = cv2.GaussianBlur(small, (0, 0), 1.6)
    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    thr = float(np.percentile(mag, 80))
    min_r = max(8, int(min_frac * h))
    max_r = int(max_frac * h)
    found = []
    for dp, p2 in ((1.5, 0.80), (1.5, 0.65), (2.0, 0.5)):
        try:
            circles = cv2.HoughCircles(blur, cv2.HOUGH_GRADIENT_ALT, dp=dp, minDist=max(8, min_r),
                                       param1=120, param2=p2, minRadius=min_r, maxRadius=max_r)
        except cv2.error:
            circles = None
        if circles is not None:
            for cx, cy, r in circles.reshape(-1, 3):
                found.append((float(cx), float(cy), float(r)))
    try:
        circles = cv2.HoughCircles(blur, cv2.HOUGH_GRADIENT, dp=1.5, minDist=max(8, min_r),
                                   param1=90, param2=38, minRadius=min_r, maxRadius=max_r)
    except cv2.error:
        circles = None
    if circles is not None:
        for cx, cy, r in circles.reshape(-1, 3)[:40]:
            found.append((float(cx), float(cy), float(r)))
    scored = []
    for cx, cy, r in found:
        sup, inside = _edge_support(mag, gx, gy, cx, cy, r)
        visible = float(inside.mean())
        if visible < 0.55:
            continue
        support = float((sup > thr).sum()) / max(1, int(inside.sum()))
        scored.append((cx, cy, r, support, visible))
    scored.sort(key=lambda c: -(c[3] * (0.6 + 0.4 * c[4])))
    kept = []
    for c in scored:
        dup = None
        for i, k in enumerate(kept):
            d = math.hypot(c[0] - k[0], c[1] - k[1])
            if d < 0.5 * max(c[2], k[2]) and 0.6 < c[2] / k[2] < 1.67:
                dup = i
                break
        if dup is None:
            kept.append(c)
        elif c[2] > kept[dup][2] * 1.04 and c[3] >= 0.8 * kept[dup][3] and c[4] >= 0.85:
            # concentric rims of one gauge: keep the outer one so the whole face is in the crop
            kept[dup] = (c[0], c[1], c[2], kept[dup][3], c[4])
        if len(kept) >= max_candidates:
            break
    return [{'cx': cx / scale, 'cy': cy / scale, 'r': r / scale, 'support': s, 'visible': v}
            for cx, cy, r, s, v in kept]


def _ellipse_points(gray_blur, cx, cy, r, rays=144, lo=0.62, hi=1.30):
    """Strongest radial edges along rays cast from a circle centre."""
    h, w = gray_blur.shape
    pts = []
    radii = np.arange(lo * r, hi * r, 1.0, dtype=np.float32)
    if len(radii) < 6:
        return pts
    for k in range(rays):
        a = 2 * math.pi * k / rays
        ca, sa = math.cos(a), math.sin(a)
        xs = cx + radii * ca
        ys = cy + radii * sa
        ok = (xs >= 0) & (xs < w - 1) & (ys >= 0) & (ys < h - 1)
        if ok.sum() < 6:
            continue
        prof = cv2.remap(gray_blur, xs.reshape(1, -1), ys.reshape(1, -1), cv2.INTER_LINEAR)[0]
        prof = np.where(ok, prof, np.nan)
        grad = np.abs(np.gradient(prof))
        grad[~np.isfinite(grad)] = 0
        order = np.argsort(-grad)
        taken = []
        for idx in order[:12]:
            if grad[idx] < 4:
                break
            if all(abs(idx - t) > 0.06 * r for t in taken):
                taken.append(int(idx))
                pts.append((float(xs[idx]), float(ys[idx]), float(grad[idx])))
            if len(taken) >= 3:
                break
    return pts


def refine_ellipse(gray, cx, cy, r, iters=220, seed=7):
    """Fit the rim ellipse around a circle candidate with RANSAC.

    Returns dict(cx, cy, a, b, theta_deg, inlier_frac) with a >= b, or None when
    no confident ellipse is found (the caller then keeps the circle).
    """
    if r < 10:
        return None
    k = max(1.0, r / 110.0)
    blur = cv2.GaussianBlur(gray, (0, 0), 1.2 * k)
    pts = _ellipse_points(blur, cx, cy, r)
    if len(pts) < 40:
        return None
    P = np.array([(x, y) for x, y, _ in pts], dtype=np.float32)
    W = np.array([g for _, _, g in pts], dtype=np.float32)
    W = np.minimum(W / (np.median(W) + 1e-6), 3.0)
    rng = np.random.RandomState(seed)
    best = None
    tol = max(1.5, 0.025 * r)
    n = len(P)
    for _ in range(iters):
        idx = rng.choice(n, 6, replace=False)
        try:
            (ex, ey), (d1, d2), th = cv2.fitEllipse(P[idx])
        except cv2.error:
            continue
        a, b = max(d1, d2) / 2.0, min(d1, d2) / 2.0
        if not (np.isfinite(a) and np.isfinite(b)) or b < 0.45 * a:
            continue
        if not (0.72 * r < math.sqrt(a * b) < 1.32 * r):
            continue
        if math.hypot(ex - cx, ey - cy) > 0.22 * r:
            continue
        d = _ellipse_distance(P, ex, ey, d1 / 2.0, d2 / 2.0, th)
        inl = d < tol
        score = float(W[inl].sum())
        if best is None or score > best[0]:
            best = (score, inl)
    if best is None or best[1].sum() < 30:
        return None
    try:
        (ex, ey), (d1, d2), th = cv2.fitEllipse(P[best[1]])
    except cv2.error:
        return None
    d = _ellipse_distance(P, ex, ey, d1 / 2.0, d2 / 2.0, th)
    inl = d < tol
    if inl.sum() >= 30:
        try:
            (ex, ey), (d1, d2), th = cv2.fitEllipse(P[inl])
        except cv2.error:
            return None
    # angular coverage of inliers around the centre
    ang = np.arctan2(P[inl, 1] - ey, P[inl, 0] - ex)
    cover = len(np.unique((np.degrees(ang) % 360 // 10).astype(int))) / 36.0
    if d1 >= d2:
        a, b, theta = d1 / 2.0, d2 / 2.0, th
    else:
        a, b, theta = d2 / 2.0, d1 / 2.0, th + 90.0
    if b < 0.45 * a or cover < 0.6 or not (0.7 * r < math.sqrt(a * b) < 1.35 * r):
        return None
    return {'cx': float(ex), 'cy': float(ey), 'a': float(a), 'b': float(b), 'theta_deg': float(theta % 180.0),
            'inlier_frac': float(inl.mean()), 'coverage': float(cover)}


def _ellipse_distance(P, ex, ey, ra, rb, theta_deg):
    """Approximate point-to-ellipse distance (pixels) for an OpenCV ellipse."""
    t = math.radians(theta_deg)
    c, s = math.cos(t), math.sin(t)
    x = P[:, 0] - ex
    y = P[:, 1] - ey
    u = (x * c + y * s) / max(ra, 1e-6)
    v = (-x * s + y * c) / max(rb, 1e-6)
    rad = np.sqrt(u * u + v * v)
    return np.abs(rad - 1.0) * math.sqrt(ra * rb)


def rectify_matrix(shape, size=512):
    """Affine matrix (2x3) mapping source pixels to the rectified canvas.

    ``shape`` is dict(cx, cy, a, b, theta_deg) (ellipse) or dict(cx, cy, r).
    The dial's vertical axis is assumed to project onto the image vertical
    (upright gauge, camera without roll); the residual in-plane rotation of the
    ellipse-to-circle map is chosen accordingly.
    """
    R0 = RECT_RADIUS * size
    cx, cy = shape['cx'], shape['cy']
    if 'a' in shape:
        a, b, th = shape['a'], shape['b'], math.radians(shape['theta_deg'])
    else:
        a = b = shape['r']
        th = 0.0
    c, s = math.cos(th), math.sin(th)
    # unit-circle coords q = D^-1 R(-th) (p - c)
    M = np.array([[c / a, s / a], [-s / b, c / b]], dtype=np.float64)
    up = M.dot(np.array([0.0, -1.0]))
    up /= (np.linalg.norm(up) + 1e-12)
    # rotate so that `up` maps to canvas (0,-1)
    rot = np.array([[-up[1], up[0]], [-up[0], -up[1]]], dtype=np.float64)
    A = R0 * rot.dot(M)
    t = np.array([size / 2.0, size / 2.0]) - A.dot(np.array([cx, cy]))
    return np.hstack([A, t.reshape(2, 1)])


def rectify(image, shape, size=512):
    M = rectify_matrix(shape, size)
    scale = math.sqrt(abs(np.linalg.det(M[:, :2])))
    interp = cv2.INTER_AREA if scale < 0.75 else cv2.INTER_CUBIC
    out = cv2.warpAffine(image, M, (size, size), flags=interp, borderMode=cv2.BORDER_REPLICATE)
    return out, M


def to_source(M, pts):
    """Map rectified-canvas points back to source pixels."""
    A = M[:, :2]
    t = M[:, 2]
    inv = np.linalg.inv(A)
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    return (pts - t).dot(inv.T)
