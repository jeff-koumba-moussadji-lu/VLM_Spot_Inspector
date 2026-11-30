"""Readings as Orbit key results: the {name, value, units, roi} list Orbit's own thermal
inspection returns in its output image metadata (seen in the RODI export, 19 Nov 2026).

Orbit shows them under "Key Results" when they are stored on the robot AFTER the photo as
associated metadata that refers to the inspection photo, in the shape
{"metadata": {"key_results": [...]}} (proven on the robot and in Orbit, 23 Nov 2026,
form B of KEYRESULT_TEST). ``roi`` is the heading Orbit groups them under.

Since 1.4.0 every value is reported, READ or REVIEW, because the data platform (Seeq) judges the
values and no person checks the cards. One more key result, "Reading status", carries the kit's
verdict for the inspection as a number: 2 = READ, 1 = REVIEW, 0 = NO READING. An inspection whose
photo shows no instrument (a thermal stop) gets no key results at all.

Values come from the reader's numbers, not from the card text, which is rounded to the dial's
resolution (card "109", reader 109.3). Numbers the reader left out (a second printed scale, stray
OCR digits, screen values not listed in the asset table) are never reported. When two values share
a name, the READ one keeps it and the other becomes "name 2", so a series in the data platform
always follows the same reading.
"""
import math

ROI = 'Gauge AI'


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).replace(',', '').strip())
        except ValueError:
            return None
    return number if math.isfinite(number) else None


STATUS_NAME = 'Reading status'
STATUS_CODES = {'ok': 2, 'needs_review': 1}


def status_code(status):
    return STATUS_CODES.get(status, 0)


def from_result(row):
    """Key results from one reader result row (the worker's answer['result'])."""
    if not isinstance(row, dict) or row.get('instrument') == 'none':
        return []
    out = []
    readings = row.get('readings') if isinstance(row.get('readings'), list) else None
    if row.get('report_values') is False:
        # the photo shows another kind of instrument than the record says (a sign beside the gauge):
        # its numbers are not a reading of this instrument, only the status is reported
        readings = None
    if readings:
        for index, field in enumerate(readings, 1):
            if not isinstance(field, dict) or field.get('display') is False:
                continue
            if field.get('status') not in ('ok', 'needs_review'):
                continue
            value = _number(field.get('value'))
            if value is None:
                value = _number(field.get('candidate_value'))
            if value is None:
                continue
            out.append({'name': str(field.get('label') or 'Reading'), 'value': value,
                        'units': str(field.get('unit') or ''), 'roi': ROI, '_ok': field.get('status') == 'ok'})
    elif row.get('report_values') is not False and row.get('status') in ('ok', 'needs_review'):
        value = _number(row.get('value'))
        if value is None:
            value = _number(row.get('candidate_value'))
        if value is not None:
            out.append({'name': 'Reading', 'value': value, 'units': str(row.get('unit') or ''), 'roi': ROI,
                        '_ok': row.get('status') == 'ok'})
    out = unique_names(out)
    out.append({'name': STATUS_NAME, 'value': float(status_code(row.get('status'))), 'units': '', 'roi': ROI})
    return out


def unique_names(items):
    """Orbit lists key results by name under one heading. Two values with the same name: the READ one, then the
    one with a unit, keeps the name; the others become 'name 2', 'name 3' in screen order."""
    order = sorted(range(len(items)), key=lambda i: (not items[i].get('_ok', True), not items[i].get('units'), i))
    seen = {}
    for i in order:
        name = items[i]['name']
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            items[i]['name'] = '%s %d' % (name, seen[name])
    for item in items:
        item.pop('_ok', None)
    return items


def orbit_record(key_results):
    """The associated-metadata payload Orbit displays as Key Results."""
    return {'metadata': {'key_results': key_results}}


def from_document(document):
    """Key results from a stored result document (reader_output.result); card summary for older documents."""
    if not isinstance(document, dict):
        return []
    reader = document.get('reader_output') if isinstance(document.get('reader_output'), dict) else {}
    row = reader.get('result') if isinstance(reader.get('result'), dict) else None
    if row is not None:
        return from_result(row)
    # Older documents: only the card summary carries the fields.
    summary = document.get('summary') if isinstance(document.get('summary'), dict) else {}
    out = []
    for field in summary.get('readings') or []:
        if not isinstance(field, dict) or field.get('status') not in ('READ', 'REVIEW'):
            continue
        value = _number(field.get('value'))
        if value is None:
            continue
        out.append({'name': str(field.get('label') or 'Reading'), 'value': value,
                    'units': str(field.get('unit') or ''), 'roi': ROI, '_ok': field.get('status') == 'READ'})
    if not out and not summary:
        return []
    out = unique_names(out)
    code = {'READ': 2, 'REVIEW': 1}.get(str(summary.get('status') or '').upper(), 0)
    out.append({'name': STATUS_NAME, 'value': float(code), 'units': '', 'roi': ROI})
    return out
