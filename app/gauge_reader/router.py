"""Choose the reader for a photograph: analog dial, numeric display, or neither.

Graduation marks converging on one centre are what makes a photograph a dial;
no display in the reviewed development images shows them. Without that
evidence the display reader looks first; unless it confirms a display that is
not on a round face, the dial reader looks too and wins when it measures a
numbered scale. A photograph with neither marks, a numbered scale, display
text nor a clear round rim yields no value at all. Each reader keeps its own
acceptance rules. A commissioned instrument type bypasses the decision.
"""
import math
import time

VERSION = '1.0.0'
TICK_EVIDENCE = 12
RIM_EVIDENCE = 0.7
KINDS = ('dial', 'display')


def dial_evidence(image):
    """Graduation-mark evidence of the two best round rims. Cheap: no text recognition."""
    import cv2
    from . import dial as dial_mod, reader, ticks as ticks_mod
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    cands = reader._dial_candidates(gray)
    best = 0
    for cand in cands[:2]:
        if cand.get('whole_frame'):
            continue
        rect, _ = dial_mod.rectify(image, cand['circle'], reader.NEEDLE_SIZE)
        tk = ticks_mod.find_ticks(rect)
        best = max(best, 0 if tk is None else int(tk['n']))
    return {'ticks': best, 'candidates': [c for c in cands if not c.get('whole_frame')]}


def _fit_circle(points):
    import numpy as np
    p = np.asarray(points, dtype=float)
    A = np.column_stack([2 * p[:, 0], 2 * p[:, 1], np.ones(len(p))])
    b = (p ** 2).sum(axis=1)
    try:
        sol = np.linalg.lstsq(A, b, rcond=None)[0]
    except np.linalg.LinAlgError:
        return None
    cx, cy = float(sol[0]), float(sol[1])
    r2 = float(sol[2] + cx * cx + cy * cy)
    if r2 <= 0:
        return None
    r = math.sqrt(r2)
    d = np.hypot(p[:, 0] - cx, p[:, 1] - cy)
    return cx, cy, r, float(np.sqrt(np.mean((d - r) ** 2)))


def inside_round_rim(fields, candidates, support=RIM_EVIDENCE):
    """True when every field found by the display reader sits on a clearly round face."""
    pts = [(sum(p[0] for p in f['box']) / 4.0, sum(p[1] for p in f['box']) / 4.0) for f in fields]
    if not pts:
        return False
    for cand in candidates[:3]:
        c = cand['circle']
        if c.get('support', 0.0) >= support and all(math.hypot(x - c['cx'], y - c['cy']) <= 0.95 * c['r'] for x, y in pts):
            return True
    return False


def has_dial_evidence(result):
    """Graduation marks or a ring of scale numbers were measured by the dial reader."""
    centre = result.get('scale_centre') or {}
    return (centre.get('ticks') or 0) >= TICK_EVIDENCE or bool(centre.get('numbers_ring'))


def _nothing(result, routing, shown=None):
    """No instrument: no value, no candidate and no geometry may leave the router."""
    timings = dict(result.get('timings') or {})
    if shown is not None:
        timings['display_attempt_seconds'] = (shown.get('timings') or {}).get('total_seconds')
    routing.update(decision='nothing_found', instrument=None)
    return {'version': result.get('version'), 'instrument': None, 'status': 'unreadable', 'value': None, 'unit': None,
            'readings': [], 'fields': [], 'confidence': 0.0, 'geometry': None, 'timings': timings, 'routing': routing,
            'reasons': ['Neither an analog dial (graduation marks, numbered scale or a clear round rim) nor a '
                        'numeric display was found in this photograph']}


def read_as(image, instrument, calibration=None, ocr_fn=None, line_ocr_fn=None, threads=2, template=None):
    """Read with a named reader ('dial' or 'display'); no routing decision is made."""
    if instrument == 'display':
        from . import display
        result = display.read_display(image, ocr_fn=line_ocr_fn, threads=threads, template=template)
    elif instrument == 'dial':
        from . import reader
        result = reader.read_gauge(image, calibration=calibration, ocr_fn=ocr_fn, threads=threads)
        result['instrument'] = 'dial'
    else:
        raise ValueError('Unknown instrument reader: %r' % (instrument,))
    return result


def read_instrument(image, instrument=None, calibration=None, ocr_fn=None, line_ocr_fn=None, threads=2,
                    template=None, budget_seconds=None):
    """Route and read. ``instrument`` ('dial' / 'display'), a dial ``calibration`` or a display
    ``template`` fixes the reader. ``budget_seconds`` bounds the work on a slow machine: once it
    is spent, the second reader is not started and what the first one found is kept for review."""
    started = time.time()
    if instrument not in KINDS and instrument not in (None, 'auto'):
        raise ValueError('Unknown instrument: %r' % (instrument,))
    if calibration is not None or template is not None or instrument in KINDS:
        kind = 'dial' if calibration is not None else 'display' if template is not None else instrument
        result = read_as(image, kind, calibration, ocr_fn, line_ocr_fn, threads, template)
        result['routing'] = {'decision': 'commissioned', 'instrument': kind}
        return result
    evidence = dial_evidence(image)
    routing = {'graduation_marks': evidence['ticks'], 'seconds': time.time() - started}
    if evidence['ticks'] >= TICK_EVIDENCE:
        result = read_as(image, 'dial', None, ocr_fn, line_ocr_fn, threads)
        routing.update(decision='graduation_marks', instrument='dial')
        result['routing'] = routing
        return result
    shown = read_as(image, 'display', None, ocr_fn, line_ocr_fn, threads)
    fields = shown.get('fields') or []
    on_round_face = inside_round_rim(fields, evidence['candidates'])
    if shown['status'] == 'ok' and not on_round_face:
        routing.update(decision='display_confirmed', instrument='display')
        shown['routing'] = routing
        return shown
    if budget_seconds is not None and time.time() - started > budget_seconds:
        note = 'Time budget of %.0f s was spent before the dial reader could look' % budget_seconds
        routing['time_budget_reached'] = True
        if not fields:
            nothing = _nothing({'version': shown.get('version'), 'timings': shown.get('timings')}, routing)
            nothing['reasons'].append(note)
            return nothing
        if shown['status'] == 'ok':
            shown['status'] = 'needs_review'
        shown['reasons'] = list(shown.get('reasons') or []) + [note + '; display text kept for review']
        routing.update(decision='display_text', instrument='display')
        shown['routing'] = routing
        return shown
    # Not settled by the display reader: let the dial reader look for a numbered scale.
    result = read_as(image, 'dial', None, ocr_fn, line_ocr_fn, threads)
    result.setdefault('timings', {})['display_attempt_seconds'] = (shown.get('timings') or {}).get('total_seconds')
    if has_dial_evidence(result):
        routing.update(decision='numbered_scale', instrument='dial')
        result['routing'] = routing
        return result
    rim = ((result.get('geometry') or {}).get('dial') or {}).get('rim_support') or 0.0
    if fields and on_round_face and result.get('value') is not None and rim >= RIM_EVIDENCE:
        # numbers on a clearly round face: the dial candidate is the better guess, for review
        routing.update(decision='round_rim_only', instrument='dial')
        result['routing'] = routing
        return result
    if fields:
        if on_round_face and shown['status'] == 'ok':
            shown['status'] = 'needs_review'
            shown['reasons'] = list(shown.get('reasons') or []) + [
                'The text sits on a round dial face whose scale could not be measured; kept for review']
        shown.setdefault('timings', {})['dial_attempt_seconds'] = (result.get('timings') or {}).get('total_seconds')
        routing.update(decision='display_text', instrument='display')
        shown['routing'] = routing
        return shown
    if result.get('value') is not None and rim >= RIM_EVIDENCE:
        routing.update(decision='round_rim_only', instrument='dial')
        result['routing'] = routing
        return result
    return _nothing(result, routing, shown)
