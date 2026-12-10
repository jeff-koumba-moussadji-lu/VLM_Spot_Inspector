"""Queue-worker adapter for the CPU instrument readers (analog dial, numeric display).

No language model is required.

One capture in, one result row out. The row keeps the publication contract of
the other readers: a ``value`` only with status ``ok``; otherwise the measured
number is a ``candidate_value`` for review. The marked image is drawn only from
geometry measured in this photograph.

An optional language-model assistant can be supplied by the child process. It
is consulted only when the geometry reader did not accept its own reading, and
it can confirm a measured value or supply review candidates for an image with
no dial. It never replaces an accepted geometry reading.
"""
import hashlib
import math
import time
from pathlib import Path

from .util import atomic_bytes, atomic_json, clean_error, confined, read_json

SCHEMA = 'project-gauge-ai/gauge-reading/1'
BUDGET_SECONDS = 90.0       # after this, an undecided photo is not handed to a second reader (deadline 240 s)
MAX_IMAGE_BYTES = 40 * 1024 ** 2
MAX_IMAGE_PIXELS = 40 * 1000 ** 2


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def plain(value):
    """Convert numpy scalars/arrays and tuples into JSON-native values."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if hasattr(value, 'tolist') and not isinstance(value, (str, bytes)):
        return plain(value.tolist())
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return str(value)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _display_row(result, commissioned):
    """Row for a numeric display: one reading per field, in screen order."""
    status = result.get('status', 'unreadable')
    fields = []
    for field in result.get('fields') or []:
        if not _number(field.get('value')):
            continue
        # a reader that checks each value on its own (keypad, 1.6.2) gives each field its status
        own = field.get('status') if field.get('status') in ('ok', 'needs_review') and status != 'unreadable' else status
        ok = own == 'ok'
        fields.append({'field_id': 'field-%d' % (len(fields) + 1),
                       'label': field.get('label') or 'Display value %d' % (len(fields) + 1),
                       'role': 'primary' if not fields else 'secondary',
                       'value': float(field['value']) if ok else None,
                       'candidate_value': None if ok else float(field['value']),
                       'unit': field.get('unit'), 'status': own,
                       'method': 'keypad_rows' if result.get('version') == 'keypad-1' else 'display_text',
                       'text': field.get('text'), 'source': 'display', 'marks_evidence': 'recognised_text'})
    if not fields and status != 'unreadable':
        status = 'unreadable'
    accepted = status == 'ok'
    first = fields[0] if fields else {}
    region = (result.get('geometry') or {}).get('display')
    marks = ([{'type': 'display_region', 'box': [region['x0'], region['y0'], region['x1'], region['y1']]}] if region else [])
    marks += [{'type': 'display_field', 'label': f.get('label'), 'text': f.get('text'), 'unit': f.get('unit'),
               'box': f.get('box')} for f in result.get('fields') or []]
    measured = first.get('value') if accepted else first.get('candidate_value')
    return {'schema': SCHEMA, 'reader': 'display_text', 'instrument': 'display', 'status': status,
            'value': float(measured) if accepted and measured is not None else None,
            'candidate_value': None if accepted or measured is None else float(measured),
            'unit': first.get('unit'), 'confidence': result.get('confidence'),
            'confidence_basis': 'heuristic_evidence_score_not_a_probability',
            'physical_asset_id': None, 'identity_scope': 'commissioned_action' if commissioned else 'capture',
            'readings': fields, 'readings_complete': bool(fields) and not (result.get('template') or {}).get('missing'),
            'reading_marks': marks, 'marks_status': 'available' if fields else 'unavailable',
            'marks_evidence': 'recognised_text' if fields else 'unavailable',
            'annotation_status': 'unavailable', 'vlm_called': False,
            'reasons': [str(r) for r in result.get('reasons') or []], 'timings': dict(result.get('timings') or {}),
            'calibrated': bool(commissioned), 'calibration': None, 'routing': result.get('routing'),
            'display': {'version': result.get('version'), 'template': result.get('template'),
                        'fields': result.get('fields')}}


def build_row(result, commissioned):
    """Shape a reader result (dial or display) as a pipeline result row."""
    if result.get('instrument') == 'display':
        return plain(_display_row(result, commissioned))
    status = result.get('status', 'unreadable')
    measured = result.get('value') if _number(result.get('value')) else None
    accepted = status == 'ok' and measured is not None
    if measured is None and status != 'unreadable':
        status = 'unreadable'
    fields = []
    for index, reading in enumerate(result.get('readings') or []):
        if not _number(reading.get('value')):
            continue
        primary = not fields
        if primary:
            field_status = status
        else:
            field_status = 'ok' if accepted and reading.get('method') == 'converted_from_primary' else 'needs_review'
        ok = field_status == 'ok'
        unit = reading.get('unit')
        fields.append({'field_id': 'pointer-%d' % (len(fields) + 1),
                       'label': 'Pointer reading' if primary else 'Pointer reading (%s)' % (unit or 'second scale'),
                       'role': 'primary' if primary else 'secondary',
                       'value': float(reading['value']) if ok else None,
                       'candidate_value': None if ok else float(reading['value']),
                       'unit': unit, 'status': field_status, 'method': reading.get('method'),
                       'source': reading.get('source'), 'marks_evidence': 'measured_geometry'})
    geometry = result.get('geometry') or {}
    marks = []
    if geometry.get('dial'):
        marks.append({'type': 'dial_rim', 'center': [geometry['dial']['cx'], geometry['dial']['cy']],
                      'radius': geometry['dial']['r']})
    if geometry.get('pivot') and geometry.get('tip') and status != 'unreadable':
        marks.append({'type': 'pointer', 'pivot': geometry['pivot'], 'tip': geometry['tip']})
    for anchor in geometry.get('anchors') or []:
        marks.append({'type': 'scale_number', 'value': anchor.get('value'), 'point': anchor.get('xy')})
    has_pointer = any(m['type'] == 'pointer' for m in marks)
    row = {'schema': SCHEMA, 'reader': 'gauge_geometry', 'instrument': result.get('instrument', 'dial'), 'status': status,
           'value': float(measured) if accepted else None,
           'candidate_value': None if accepted or measured is None else float(measured),
           'unit': result.get('unit'), 'confidence': result.get('confidence'),
           'confidence_basis': 'heuristic_evidence_score_not_a_probability',
           'physical_asset_id': None, 'identity_scope': 'commissioned_action' if commissioned else 'capture',
           'readings': fields, 'readings_complete': bool(fields),
           'reading_marks': marks, 'marks_status': 'available' if has_pointer else 'unavailable',
           'marks_evidence': 'measured_geometry' if has_pointer else 'unavailable',
           'annotation_status': 'unavailable', 'vlm_called': False,
           'reasons': [str(r) for r in result.get('reasons') or []],
           'timings': dict(result.get('timings') or {}),
           'calibrated': bool(result.get('calibrated')), 'calibration': result.get('calibration'),
           'routing': result.get('routing'),
           'gauge': {key: result.get(key) for key in ('version', 'geometry', 'pointer', 'scale_centre',
                                                      'units_seen', 'ocr')}}
    return plain(row)


def _candidates(other):
    found = []
    for field in other.get('readings') or []:
        value = field.get('value') if _number(field.get('value')) else field.get('candidate_value')
        if _number(value):
            found.append({'value': float(value), 'unit': field.get('unit'), 'label': field.get('label')})
    return found


def fuse(row, other, same_unit=None):
    """Combine a not-accepted geometry row with the language model's row.

    * No measured value at all: the model's row is returned (its own review
      status), carrying a note of the geometry attempt.
    * A measured candidate: a model candidate within 3 % of the scale span and
      with a compatible unit confirms it (status ok). Anything else leaves the
      geometry candidate for review with the model candidates attached.
    """
    candidates = _candidates(other)
    note = {'used': True, 'model_status': other.get('status'), 'candidates': candidates, 'decision': None}
    seconds = (other.get('timings') or {}).get('vlm_seconds')
    measured = row.get('candidate_value')
    if row.get('status') == 'ok' or (measured is None and row.get('value') is not None):
        note['decision'] = 'ignored_geometry_reading_already_accepted'
        row['vlm_assist'] = note
        return row
    if measured is None:
        merged = dict(other)
        note['decision'] = 'model_candidates_published_for_review'
        merged['vlm_assist'] = note
        merged['gauge_attempt'] = {'status': row.get('status'), 'reasons': row.get('reasons'),
                                   'timings': row.get('timings')}
        merged.setdefault('reasons', [])
        merged['reasons'] = list(merged['reasons']) + ['No dial reading was measured; the values are the local '
                                                       'language model\'s candidates for review']
        return merged
    span = row.get('scale_span')
    tolerance = 0.03 * span if _number(span) and span > 0 else max(0.03 * abs(measured), 1e-9)
    same_unit = same_unit or (lambda a, b: a is None or b is None or a == b)
    agreeing = [c for c in candidates if abs(c['value'] - measured) <= tolerance and same_unit(row.get('unit'), c['unit'])]
    row['vlm_called'] = True
    if _number(seconds):
        row.setdefault('timings', {})['vlm_seconds'] = seconds
    if agreeing:
        note['decision'] = 'confirmed_geometry_reading'
        row.update(status='ok', value=measured, candidate_value=None)
        if row.get('unit') is None and agreeing[0].get('unit'):
            row['unit'] = agreeing[0]['unit']
            note['unit_from_model'] = True
        for field in row.get('readings') or []:
            if field.get('role') == 'primary':
                field.update(status='ok', value=measured, candidate_value=None, unit=row['unit'])
        row['reasons'] = list(row.get('reasons') or []) + [
            'Measured value confirmed by the local language model within %.3g' % tolerance]
    else:
        note['decision'] = 'not_confirmed'
        row['reasons'] = list(row.get('reasons') or []) + [
            'The local language model did not confirm the measured value; kept for review']
    row['vlm_assist'] = note
    return row


class GaugeAdapter(object):
    def __init__(self, root, strategy='fast', assist=None):
        self.root = Path(root)
        settings = self.root / 'config/gauge.json'
        self.settings = read_json(settings) if settings.is_file() else {}
        import cv2
        import numpy
        import gauge_reader
        from gauge_reader import annotate, display, ocr, reader, router, scale
        self._cv2, self._np, self._reader, self._annotate, self._scale = cv2, numpy, reader, annotate, scale
        self._router, self._display = router, display
        cv2.setNumThreads(2)
        package = Path(gauge_reader.__file__).resolve().parent
        self.identity = {'reader': 'instrument_router', 'version': reader.VERSION,
                         'router': router.VERSION, 'display_reader': display.VERSION,
                         'opencv': cv2.__version__, 'numpy': numpy.__version__, 'ocr': ocr.state(),
                         'code_sha256': {p.name: _sha(p.read_bytes()) for p in sorted(package.glob('*.py'))},
                         'language_model': 'optional_assistant' if assist is not None else None}
        self.assist = assist

    def _same_unit(self, a, b):
        if a is None or b is None:
            return True
        return a == b or self._scale.canonical_unit(str(b)) == a

    def inspect(self, capture, outdir):
        started = time.monotonic()
        output = Path(outdir)
        output.mkdir(parents=True, exist_ok=True)
        source = confined(self.root, capture['image'])
        raw = source.read_bytes()
        calibration = self.settings.get('calibration')
        image = None
        if len(raw) <= MAX_IMAGE_BYTES:
            image = self._cv2.imdecode(self._np.frombuffer(raw, dtype=self._np.uint8), self._cv2.IMREAD_COLOR)
            if image is not None and image.shape[0] * image.shape[1] > MAX_IMAGE_PIXELS:
                image = None
        if image is None:
            result = {'status': 'unreadable', 'value': None, 'unit': None, 'readings': [], 'confidence': 0.0,
                      'reasons': ['Capture is not a decodable image within the size limits'], 'timings': {}}
        else:
            result = self._router.read_instrument(image, instrument=self.settings.get('instrument'),
                                                  calibration=calibration, template=self.settings.get('display'),
                                                  threads=2, budget_seconds=BUDGET_SECONDS)
        commissioned = bool(calibration is not None or self.settings.get('display') or self.settings.get('instrument'))
        row = build_row(result, commissioned)
        scale = ((result.get('readings') or [{}])[0] or {}).get('scale') or {}
        if _number(scale.get('min_number')) and _number(scale.get('max_number')):
            row['scale_span'] = float(scale['max_number'] - scale['min_number'])
        row['source_sha256'] = _sha(raw)
        row['gauge_selector'] = self.settings.get('selector')
        if self.assist is not None and row['status'] != 'ok':
            try:
                row = fuse(row, self.assist(capture, output / 'assistant'), self._same_unit)
            except Exception as error:      # the assistant is optional: its failure never costs the measured row
                row['vlm_assist'] = {'used': False, 'error': clean_error(error)}
                row['reasons'] = list(row.get('reasons') or []) + ['Language-model assistant unavailable for this image']
        if row.get('reader') in ('gauge_geometry', 'display_text') and image is not None:
            drawn = dict(result, status=row['status'])
            if row['reader'] == 'display_text':
                picture = self._annotate.draw_display(image, drawn)
            elif result.get('instrument') is None:
                # nothing was found: never draw a rim or a pointer that was not measured
                picture = self._annotate.draw(image, {'status': 'unreadable', 'readings': [], 'geometry': None})
            else:
                picture = self._annotate.draw(image, drawn)
            ok, encoded = self._cv2.imencode('.jpg', picture, [int(self._cv2.IMWRITE_JPEG_QUALITY), 92])
            if ok:
                marked = output / 'gauge-reading.jpg'
                atomic_bytes(marked, encoded.tobytes())
                row['marked_image'] = str(marked.relative_to(self.root))
                row['marked_image_sha256'] = _sha(marked.read_bytes())
                row['annotation_status'] = 'available'
        row.setdefault('timings', {})['total_seconds'] = time.monotonic() - started
        row['reader_provenance'] = self.identity
        row = plain(row)
        atomic_json(output / 'gauge-reading.json', row)
        return row

    def close(self):
        return None
