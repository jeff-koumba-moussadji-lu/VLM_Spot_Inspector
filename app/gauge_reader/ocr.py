"""Optional CPU OCR (RapidOCR / PP-OCR ONNX models that ship inside the wheel).

Nothing is downloaded. When the package is not installed the reader still
works for commissioned gauges, which do not need text recognition.
"""
import math
import os
import threading

_ENGINE = None
_LOCK = threading.Lock()
_STATE = {'state': 'not_loaded'}
REVISION = 'ocr-r2'  # cache key of the benchmark harness; unchanged behaviour for dials  # bump when token post-processing changes (invalidates caches)
_NUMERIC = '0123456789.-'


def available():
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def engine(threads=2):
    global _ENGINE
    with _LOCK:
        if _ENGINE is not None:
            return _ENGINE
        try:
            import rapidocr_onnxruntime
        except Exception as error:  # pragma: no cover - depends on the host
            _STATE.update(state='unavailable', reason=str(error)[:160])
            return None
        models = os.path.join(os.path.dirname(rapidocr_onnxruntime.__file__), 'models')
        if not os.path.isdir(models) or len([f for f in os.listdir(models) if f.endswith('.onnx')]) < 3:
            _STATE.update(state='unavailable', reason='bundled OCR models missing; no download attempted')
            return None
        try:
            _ENGINE = rapidocr_onnxruntime.RapidOCR(
                det_use_cuda=False, cls_use_cuda=False, rec_use_cuda=False,
                intra_op_num_threads=int(threads), inter_op_num_threads=1, print_verbose=False)
        except TypeError:
            _ENGINE = rapidocr_onnxruntime.RapidOCR()
        _STATE.update(state='ready', backend='rapidocr_onnxruntime_cpu',
                      version=getattr(rapidocr_onnxruntime, '__version__', 'unknown'))
        return _ENGINE


def state():
    return dict(_STATE)


def self_test(threads=2):
    """Load the engine and read a rendered test card. No file or network access."""
    import cv2
    import numpy as np
    card = np.full((160, 520, 3), 255, dtype=np.uint8)
    cv2.putText(card, '0  50  100  psi', (18, 105), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 3, cv2.LINE_AA)
    try:
        items = read_text(card, threads=threads)
    except Exception as error:  # pragma: no cover - depends on the host
        return {'ready': False, 'state': state(), 'error': str(error)[:200]}
    texts = [i['text'] for i in items]
    joined = ' '.join(texts)
    return {'ready': bool('50' in joined and '100' in joined), 'state': state(), 'read': texts[:8]}


def _split_words(box, text, chars, char_boxes, char_scores, score):
    """Split one detected line into tokens using per-character boxes.

    Adjacent scale numbers on a dial ("60 80 100") are frequently detected as
    one text line. Characters separated by a visible gap become separate tokens,
    each with its own box, so that every number keeps its own position.
    """
    n = len(chars)
    if n == 0 or n != len(char_boxes):
        return [{'text': text, 'score': score, 'box': box}]
    cx = [sum(p[0] for p in b) / 4.0 for b in char_boxes]
    cy = [sum(p[1] for p in b) / 4.0 for b in char_boxes]
    widths = [max(1e-3, math.hypot(b[1][0] - b[0][0], b[1][1] - b[0][1])) for b in char_boxes]
    med = sorted(widths)[n // 2]
    groups = [[0]]
    for i in range(1, n):
        step = math.hypot(cx[i] - cx[i - 1], cy[i] - cy[i - 1])
        gap = step - 0.5 * (widths[i] + widths[i - 1])
        if chars[i] == ' ' or chars[i - 1] == ' ' or gap > 0.75 * med:
            groups.append([i])
        else:
            groups[-1].append(i)
    out = []
    for g in groups:
        token = ''.join(chars[i] for i in g).strip()
        if not token:
            continue
        xs = [p[0] for i in g for p in char_boxes[i]]
        ys = [p[1] for i in g for p in char_boxes[i]]
        # keep the oriented quad spanned by first/last character boxes
        first, last = char_boxes[g[0]], char_boxes[g[-1]]
        quad = [list(map(float, first[0])), list(map(float, last[1])),
                list(map(float, last[2])), list(map(float, first[3]))]
        if len(set(xs)) < 2 or len(set(ys)) < 2:
            quad = box
        sc = [float(char_scores[i]) for i in g if i < len(char_scores)]
        out.append({'text': token, 'score': float(min(sc)) if sc else score, 'box': quad})
    if len(out) <= 1:
        return [{'text': text.strip(), 'score': score, 'box': box}]
    return out


def read_lines(image_bgr, threads=2, text_score=0.3, box_thresh=0.35, unclip_ratio=1.5):
    """Run OCR and return whole text lines with per-character boxes.

    Each line: dict(text, score, box, chars, char_boxes, char_scores). The
    character lists are empty when the engine did not report them.
    """
    eng = engine(threads)
    if eng is None:
        return []
    try:
        result, _ = eng(image_bgr, use_cls=False, return_word_box=True, text_score=text_score,
                        box_thresh=box_thresh, unclip_ratio=unclip_ratio)
    except Exception as error:  # pragma: no cover - backend specific
        _STATE.update(last_error=str(error)[:160])
        return []
    lines = []
    for item in result or []:
        if len(item) < 3:
            continue
        try:
            box = [[float(x), float(y)] for x, y in item[0]]
            score = float(item[2])
        except (TypeError, ValueError):
            continue
        if len(box) != 4 or not math.isfinite(score):
            continue
        line = {'text': str(item[1])[:120], 'score': score, 'box': box, 'chars': [], 'char_boxes': [], 'char_scores': []}
        if len(item) >= 6 and isinstance(item[3], list) and isinstance(item[4], list) and len(item[3]) == len(item[4]):
            try:
                line['chars'] = [str(c) for c in item[4]]
                line['char_boxes'] = [[[float(x), float(y)] for x, y in b] for b in item[3]]
                line['char_scores'] = [float(v) for v in item[5]] if isinstance(item[5], list) else []
            except (TypeError, ValueError):
                line['chars'], line['char_boxes'], line['char_scores'] = [], [], []
        lines.append(line)
    return lines


def _crop_quad(image, box):
    """Perspective crop of a text quad, upright (same rule as the OCR engine)."""
    import cv2
    import numpy as np
    pts = np.asarray(box, dtype=np.float32)
    w = int(max(np.linalg.norm(pts[0] - pts[1]), np.linalg.norm(pts[2] - pts[3])))
    h = int(max(np.linalg.norm(pts[0] - pts[3]), np.linalg.norm(pts[1] - pts[2])))
    if w < 4 or h < 4:
        return None
    dst = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
    M = cv2.getPerspectiveTransform(pts, dst)
    crop = cv2.warpPerspective(image, M, (w, h), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC)
    if h * 1.0 / w >= 1.5:
        crop = np.rot90(crop)
    return np.ascontiguousarray(crop)


def numeric_reread(eng, image_bgr, boxes):
    """Re-read text quads allowing only digits, '.' and '-' (constrained CTC decode).

    The bundled recogniser has a 6,000+ character alphabet and often answers an
    isolated scale digit with a look-alike ideograph. Restricting the decode to
    the numeric alphabet recovers the digit; the returned score is the mean raw
    probability of the emitted characters, so a far-fetched reading scores low.
    Returns a list aligned with ``boxes`` of (text, score) or None.
    """
    import numpy as np
    rec = getattr(eng, 'text_rec', None)
    if rec is None or not boxes:
        return [None] * len(boxes)
    chars = list(rec.postprocess_op.character)
    allowed = [0] + [chars.index(c) for c in _NUMERIC if c in chars]
    names = ['']+ [c for c in _NUMERIC if c in chars]
    out = [None] * len(boxes)
    crops, where = [], []
    for i, box in enumerate(boxes):
        crop = _crop_quad(image_bgr, box)
        if crop is not None:
            crops.append(crop)
            where.append(i)
    imgC, imgH, imgW = rec.rec_image_shape[:3]
    for start in range(0, len(crops), 6):
        chunk = crops[start:start + 6]
        ratio = max([imgW / float(imgH)] + [c.shape[1] / float(c.shape[0]) for c in chunk])
        batch = np.concatenate([rec.resize_norm_img(c, ratio)[np.newaxis, :] for c in chunk]).astype(np.float32)
        try:
            preds = rec.session(batch)[0]
        except Exception:
            continue
        sub = preds[:, :, allowed]                      # [B, T, |allowed|]
        best = sub.argmax(axis=2)
        prob = sub.max(axis=2)
        for b in range(len(chunk)):
            text, ps, prev = '', [], 0
            for t in range(best.shape[1]):
                k = int(best[b, t])
                if k != 0 and k != prev:
                    text += names[k]
                    ps.append(float(prob[b, t]))
                prev = k
            if text and ps:
                out[where[start + b]] = (text, float(sum(ps) / len(ps)))
    return out


def _looks_numeric(text):
    t = text.strip().replace(' ', '')
    return bool(t) and all(ch in _NUMERIC for ch in t) and any(ch.isdigit() for ch in t)


def _needs_reread(text):
    """Short tokens that are neither a clean number nor ordinary Latin text."""
    t = text.strip()
    if not t or len(t) > 4 or _looks_numeric(t):
        return False
    if any(ord(ch) > 127 for ch in t):
        return True
    # one or two characters, or digit/letter mixtures such as '1o', 'D', 'l5'
    return len(t) <= 2 or any(ch.isdigit() for ch in t)


def read_text(image_bgr, threads=2, use_cls=False, text_score=0.3, box_thresh=0.35, unclip_ratio=1.5,
              digits_reread=True):
    """Run OCR. Returns list of dict(text, score, box[[x,y]*4]) in image pixels.

    ``digits_reread`` re-reads short non-numeric tokens as digits (right for dial
    scales, wrong for displays where "Hz" or "A" are units and must stay text).
    """
    eng = engine(threads)
    if eng is None:
        return []
    try:
        result, _ = eng(image_bgr, use_cls=use_cls, return_word_box=True, text_score=text_score,
                        box_thresh=box_thresh, unclip_ratio=unclip_ratio)
    except Exception as error:  # pragma: no cover - backend specific
        _STATE.update(last_error=str(error)[:160])
        return []
    out = []
    for item in result or []:
        if len(item) < 3:
            continue
        pts, text, score = item[0], item[1], item[2]
        try:
            box = [[float(x), float(y)] for x, y in pts]
            score = float(score)
        except (TypeError, ValueError):
            continue
        if len(box) != 4 or not math.isfinite(score):
            continue
        text = str(text)[:80]
        if len(item) >= 6 and isinstance(item[3], list) and isinstance(item[4], list):
            try:
                out.extend(_split_words(box, text, list(item[4]), list(item[3]), list(item[5]), score))
                continue
            except Exception:
                pass
        out.append({'text': text, 'score': score, 'box': box})
    # second opinion, digits only, for short tokens the recogniser did not read as a number
    todo = [i for i, it in enumerate(out) if _needs_reread(it['text'])] if digits_reread else []
    if todo:
        reread = numeric_reread(eng, image_bgr, [out[i]['box'] for i in todo])
        for i, alt in zip(todo, reread):
            if alt is None:
                continue
            text, conf = alt
            if conf >= 0.04 and len(text) <= 5:
                out[i] = dict(out[i], raw_text=out[i]['text'], text=text, score=min(out[i]['score'], 1.0) * 0.5 + conf * 0.5,
                              numeric_reread=round(conf, 4))
    return out
