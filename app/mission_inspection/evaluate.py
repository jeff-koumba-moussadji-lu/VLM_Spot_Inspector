"""Offline evaluation. Labels are read only here, never by an inference worker.

No accuracy is inferred from queue completion, model confidence or reader agreement.
Python 3.8+; standard library only.
"""
import argparse
import datetime as dt
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

TRUSTED_CAPTURE_CLOCKS = frozenset(('local_utc', 'orbit_api_utc'))


def finite(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def timestamp(value):
    if finite(value):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None  # Never assume a timezone for a local date string.
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def key(record):
    digest = record.get('source_sha256')
    target = record.get('target_id') or record.get('element_id')
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Each evaluation record requires the original source_sha256 (64 lowercase hex characters)')
    if not isinstance(target, str) or not target.strip():
        raise ValueError('Each evaluation record requires target_id or element_id')
    field = record.get('field_id', '')
    if not isinstance(field, str) or ('field_id' in record and not field.strip()):
        raise ValueError('field_id, when supplied, must be a nonempty string')
    return digest, target, field


def validate_label(label):
    key(label)
    if type(label.get('readable')) is not bool:
        raise ValueError('Labels require readable:true or readable:false')
    if label.get('split') not in ('development', 'held_out'):
        raise ValueError('Labels require split: development or held_out')
    if label['readable']:
        if not finite(label.get('value')):
            raise ValueError('Readable labels require a finite numeric value')
        if not isinstance(label.get('unit'), str) or not label['unit'].strip():
            raise ValueError('Readable labels require an explicit unit')
        if not finite(label.get('tolerance')) or label['tolerance'] < 0:
            raise ValueError('Readable labels require an explicit finite nonnegative absolute tolerance')
    elif label.get('value') is not None:
        raise ValueError('Unreadable labels must have value:null; no guessed ground truth')


def normalize_prediction(record):
    """Accept a Store.job export or an explicitly normalized prediction object.

    Store job.updated is the persisted completion time. row.processed_at from the
    older reader is a start time and is deliberately NOT used as completion time.
    """
    if 'image_sha256' not in record or 'metadata' not in record:
        out = dict(record)
        out.setdefault('state', 'done')
        out.setdefault('ok', True)
        return out
    answer = record.get('result') or {}
    row = answer.get('result') or {}
    meta = record.get('metadata') or {}
    timing = row.get('timings') or {}
    clock = answer.get('capture_clock') or meta.get('timestamp_clock') or 'unknown'
    if clock == 'unknown':
        clock = meta.get('timestamp_clock') or 'unknown'
    if clock == 'unknown' and meta.get('provenance') == 'live_orbit':
        # Orbit returns an API UTC timestamp. Clock synchronization with the
        # sidecar still needs the explicit evaluation declaration for qualification.
        clock = 'orbit_api_utc'
    out = {
        'source_sha256': record['image_sha256'],
        'target_id': row.get('target_id') or row.get('element_id') or meta.get('target_id') or meta.get('element_id'),
        'state': record.get('state'), 'status': row.get('status'),
        'ok': answer.get('ok', record.get('state') == 'done'),
        'value': row.get('value'), 'candidate_value': row.get('candidate_value'),
        'unit': row.get('unit'), 'mode': record.get('mode'),
        'inference_seconds': answer.get('worker_wall_seconds', timing.get('total_seconds')),
        'capture_at': meta.get('timestamp') or row.get('capture_timestamp'),
        'ready_at': record.get('updated') if record.get('state') == 'done' else None,
        'capture_clock': clock,
        'labels_used': (answer.get('provenance') or {}).get('labels_used'),
        'job_id': record.get('id'),
    }
    if 'field_id' in row:
        out['field_id'] = row['field_id']
    if 'capture_to_result_seconds' in answer:
        out['capture_to_result_seconds'] = answer['capture_to_result_seconds']
    if row.get('source_sha256') not in (None, record['image_sha256']):
        raise ValueError('Prediction source checksum disagrees with queued original checksum')
    return out


def normalize_predictions(record):
    """Expand a multi-field image without guessing field or physical asset identity.

    Timing is shared image processing time, not independent time per field. Every
    label remains in the denominator if a field is missing or unreadable.
    """
    base = normalize_prediction(record)
    row = ((record.get('result') or {}).get('result') or {}) if 'image_sha256' in record and 'metadata' in record else record
    if 'readings' not in row:
        return [base]
    fields = row['readings']
    if not isinstance(fields, list):
        raise ValueError('Multi-field readings must be a list')
    result = []
    for field in fields:
        if not isinstance(field, dict) or not isinstance(field.get('field_id'), str) or not field['field_id'].strip():
            raise ValueError('Each multi-field reading requires an explicit field_id')
        if field.get('source_sha256') not in (None, base.get('source_sha256')):
            raise ValueError('Field prediction source checksum disagrees with queued original checksum')
        value = dict(base)
        # Never inherit an aggregate or another field's reading.
        for name in ('status', 'value', 'candidate_value', 'unit'):
            value[name] = field.get(name)
        value['target_id'] = field.get('target_id') or field.get('element_id') or base.get('target_id')
        value['field_id'] = field['field_id']
        value['field_label'] = field.get('label')
        value['field_role'] = field.get('role')
        value['shared_image_timing'] = True
        result.append(value)
    return result


def wilson(correct, total):
    if not total:
        return {'lower': None, 'upper': None, 'confidence': 0.95}
    z = 1.959963984540054
    p = correct / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    delta = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return {'lower': max(0.0, center - delta), 'upper': min(1.0, center + delta), 'confidence': 0.95}


def metric(correct, total):
    return {'correct': correct, 'denominator': total,
            'fraction': correct / total if total else None,
            'wilson_95': wilson(correct, total)}


def time_summary(values):
    ordered = sorted(values)
    return {'n': len(ordered),
            'median_seconds': statistics.median(ordered) if ordered else None,
            'p95_nearest_rank_seconds': ordered[math.ceil(.95 * len(ordered)) - 1] if ordered else None,
            'max_seconds': ordered[-1] if ordered else None}


def matches(value, unit, label):
    # Case is meaningful: mA and MA, for example, cannot be silently equated.
    # Unit conversions belong in a separately reviewed normalizer, not the scorer.
    return (finite(value) and isinstance(unit, str) and unit.strip() == label['unit'].strip()
            and abs(value - label['value']) <= label['tolerance'])


def evaluate_one(label, prediction):
    p = prediction or {}
    returned = (prediction is not None and p.get('state') == 'done'
                and p.get('ok') is True and p.get('status') in ('ok', 'needs_review', 'conflict', 'unreadable'))
    accepted = returned and p.get('status') == 'ok' and finite(p.get('value'))
    candidate = p.get('candidate_value')
    if candidate is None:
        candidate = p.get('value')
    candidate_present = returned and finite(candidate)
    readable = label['readable']
    strict_correct = bool(readable and accepted and matches(p.get('value'), p.get('unit'), label))
    candidate_correct = bool(readable and candidate_present and matches(candidate, p.get('unit'), label))
    inference = p.get('inference_seconds')
    inference = float(inference) if returned and finite(inference) and inference >= 0 else None
    clock = p.get('capture_clock', 'unknown')
    elapsed, elapsed_basis = None, 'unavailable_unsynchronized_or_unknown_clock'
    if returned and clock in TRUSTED_CAPTURE_CLOCKS:
        if 'capture_to_result_seconds' in p:
            measured = p['capture_to_result_seconds']
            if finite(measured) and measured >= 0:
                elapsed, elapsed_basis = float(measured), 'worker_measured_capture_to_result'
            else:
                elapsed_basis = 'invalid_worker_capture_to_result'
        else:
            capture, ready = timestamp(p.get('capture_at')), timestamp(p.get('ready_at'))
            if capture is not None and ready is not None and ready >= capture:
                elapsed, elapsed_basis = ready - capture, 'capture_to_persisted_completion'
            else:
                elapsed_basis = 'missing_or_invalid_timestamps'
    return {
        'source_sha256': label['source_sha256'], 'target_id': key(label)[1],
        'field_id': label.get('field_id'), 'field_label': p.get('field_label'),
        'field_role': p.get('field_role'), 'shared_image_timing': p.get('shared_image_timing', False),
        'split': label['split'], 'instrument_class': str(label.get('instrument_class', 'unspecified')),
        'readable': readable, 'prediction_present': prediction is not None,
        'returned': returned, 'status': p.get('status'),
        'accepted_reading': accepted, 'strict_correct': strict_correct,
        'candidate_present': candidate_present, 'candidate_correct': candidate_correct,
        'correct_unreadable_abstention': bool(not readable and returned and p.get('status') == 'unreadable'
                                            and not finite(p.get('value')) and not finite(candidate)),
        'false_accepted_reading_on_unreadable': bool(not readable and accepted),
        'inference_seconds': inference, 'capture_to_ready_seconds': elapsed,
        'capture_clock': clock, 'capture_to_ready_basis': elapsed_basis,
        'inference_under_300_seconds': inference is not None and inference < 300,
        'capture_to_ready_under_300_seconds': elapsed is not None and elapsed < 300,
        'mode': p.get('mode', 'unknown'),
        'labels_used': p.get('labels_used'),
        'label_approved': label.get('approved') is True and isinstance(label.get('approved_by'), str)
                          and bool(label['approved_by'].strip()),
    }


def summarize(rows):
    n = len(rows)
    readable = [r for r in rows if r['readable']]
    unreadable = [r for r in rows if not r['readable']]
    strict = sum(r['strict_correct'] for r in rows)
    candidate = sum(r['candidate_correct'] for r in rows)
    infer = [r['inference_seconds'] for r in rows if r['inference_seconds'] is not None]
    elapsed = [r['capture_to_ready_seconds'] for r in rows if r['capture_to_ready_seconds'] is not None]
    return {
        'n_targets': n, 'n_readable': len(readable), 'n_unreadable': len(unreadable),
        'strict_accepted_accuracy_all_targets': metric(strict, n),
        'candidate_accuracy_all_targets': metric(candidate, n),
        'strict_accepted_accuracy_readable_targets': metric(strict, len(readable)),
        'candidate_accuracy_readable_targets': metric(candidate, len(readable)),
        'accepted_reading_coverage': metric(sum(r['accepted_reading'] for r in rows), n),
        'candidate_coverage': metric(sum(r['candidate_present'] for r in rows), n),
        'returned_targets': sum(r['returned'] for r in rows),
        'missing_predictions': sum(not r['prediction_present'] for r in rows),
        'status_counts': dict(Counter(r['status'] or 'missing_or_no_status' for r in rows)),
        'unreadable_detection': metric(sum(r['correct_unreadable_abstention'] for r in unreadable), len(unreadable)),
        'false_accepted_readings_on_unreadable': sum(r['false_accepted_reading_on_unreadable'] for r in rows),
        'inference_time_returned_only': time_summary(infer),
        'capture_to_ready_time_returned_only': time_summary(elapsed),
        'inference_deadline': {
            'under_300_seconds': sum(r['inference_under_300_seconds'] for r in rows),
            'at_or_above_300_seconds': sum(t >= 300 for t in infer),
            'missing_failed_or_unknown': n - len(infer),
            'total_not_demonstrated_under_300': sum(not r['inference_under_300_seconds'] for r in rows),
            'denominator': n},
        'capture_to_ready_deadline': {
            'under_300_seconds': sum(r['capture_to_ready_under_300_seconds'] for r in rows),
            'at_or_above_300_seconds': sum(t >= 300 for t in elapsed),
            'missing_failed_or_unknown': n - len(elapsed),
            'total_not_demonstrated_under_300': sum(not r['capture_to_ready_under_300_seconds'] for r in rows),
            'denominator': n},
    }


def evaluate(labels, predictions, declaration=None):
    """Score a frozen target list. Duplicate attempts must be resolved before scoring."""
    if not labels:
        raise ValueError('Evaluation needs at least one labelled target')
    label_keys, split_by_image = set(), {}
    for label in labels:
        validate_label(label)
        k = key(label)
        if k in label_keys:
            raise ValueError('Duplicate label key: an original image/target must count once')
        label_keys.add(k)
        old_split = split_by_image.setdefault(k[0], label['split'])
        if old_split != label['split']:
            raise ValueError('Targets from the same image cannot be split between development and held_out')
    indexed, unmapped = {}, 0
    for raw in predictions:
        for p in normalize_predictions(raw):
            # Error/unconfigured Store jobs may lack a resolved element. Their
            # labelled targets remain missing failures, not exclusions.
            if not p.get('target_id') and not p.get('element_id'):
                unmapped += 1
                continue
            k = key(p)
            if k in indexed:
                raise ValueError('Duplicate prediction key: select the predetermined attempt, never the best result')
            indexed[k] = p
    rows = [evaluate_one(label, indexed.get(key(label))) for label in labels]
    report = {'schema_version': '1.0', 'target_accuracy_exclusive': 0.85,
              'deadline_seconds_exclusive': 300,
              'all_targets': summarize(rows), 'by_split': {}, 'by_class': {},
              'extra_predictions_not_in_denominator': len(set(indexed) - label_keys),
              'unmapped_predictions': unmapped, 'targets': rows,
              'notes': [
                  'All labelled targets remain in the main denominator, including missing/error/review/unreadable targets.',
                  'Correct unreadable abstentions are reported separately and do not inflate numeric reading accuracy.',
                  'Candidate accuracy is provisional reading quality, not autonomous accepted accuracy.',
                  'Time percentiles include returned measured targets only; deadline totals also count missing/error/unknown targets.',
                  'Multi-field matches use source_sha256 + target_id + field_id exactly. Field IDs are capture-scoped and are not physical asset identities.',
                  'Multi-field targets share one image inference duration. Target timing summaries are field-weighted, not independent image runtimes.',
                  'Capture-to-ready uses an explicitly identified local_utc or orbit_api_utc clock; unknown/unsynchronized clocks are not scored as fast.',
                  'Valid worker capture_to_result_seconds is preferred; otherwise identified-clock capture and persisted completion timestamps are compared.',
                  'A held_out label is a declaration, not proof of independence; freeze labels and configuration before the test.',
              ]}
    for split in ('development', 'held_out'):
        report['by_split'][split] = summarize([r for r in rows if r['split'] == split])
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['instrument_class']].append(row)
    report['by_class'] = {name: summarize(items) for name, items in sorted(grouped.items())}
    held = [r for r in rows if r['split'] == 'held_out']
    h = report['by_split']['held_out']
    accuracy = h['strict_accepted_accuracy_all_targets']
    declaration = declaration or {}
    if not isinstance(declaration, dict):
        raise ValueError('Evaluation declaration must be a JSON object')
    required = ('held_out_frozen_before_run', 'no_tuning_on_held_out', 'labels_never_used_as_inference_inputs', 'representative_missions',
                'same_deployed_configuration', 'capture_clocks_synchronized')
    gates = {
        'held_out_targets_present': bool(held),
        'held_out_point_estimate_above_85_percent': accuracy['fraction'] is not None and accuracy['fraction'] > .85,
        'held_out_wilson_lower_above_85_percent': accuracy['wilson_95']['lower'] is not None and accuracy['wilson_95']['lower'] > .85,
        'all_held_out_labels_approved': bool(held) and all(r['label_approved'] for r in held),
        'all_held_out_are_live_mission_data': bool(held) and all(r['mode'] == 'live' for r in held),
        'no_declared_label_input_leakage': all(r['labels_used'] is not True for r in held),
        'all_held_out_inference_under_300_seconds': bool(held) and h['inference_deadline']['total_not_demonstrated_under_300'] == 0,
        'all_held_out_capture_to_ready_under_300_seconds': bool(held) and h['capture_to_ready_deadline']['total_not_demonstrated_under_300'] == 0,
        'evaluation_declaration_complete': all(declaration.get(x) is True for x in required)
                                           and isinstance(declaration.get('declared_by'), str)
                                           and bool(declaration['declared_by'].strip()),
    }
    report['qualification'] = {
        'gates': gates, 'passes_measured_accuracy_and_timing_gate': all(gates.values()),
        'declaration': declaration,
        'orbit_native_display_verified': False,
        'note': 'This evaluates readings and timing only. It cannot establish robot safety, native Orbit display, or future accuracy.'}
    return report


def read_records(path):
    text = Path(path).read_text(encoding='utf-8')
    stripped = text.lstrip()
    if stripped.startswith('['):
        records = json.loads(text)
    else:
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
        raise ValueError('Expected a JSON list or JSONL objects')
    return records


def main(argv=None):
    p = argparse.ArgumentParser(description='Score labelled originals separately from runtime inference')
    p.add_argument('--labels', required=True)
    p.add_argument('--predictions', required=True, help='jobs.json from diagnostic export or normalized JSONL')
    p.add_argument('--declaration', help='Optional evaluation independence/deployment declaration JSON')
    p.add_argument('--output', required=True)
    args = p.parse_args(argv)
    declaration = json.loads(Path(args.declaration).read_text()) if args.declaration else None
    report = evaluate(read_records(args.labels), read_records(args.predictions), declaration)
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation keeps an existing scored run from being silently replaced.
    with destination.open('x', encoding='utf-8') as out:
        json.dump(report, out, indent=2, allow_nan=False)
        out.write('\n')
    print(json.dumps({'report': str(destination), 'held_out': report['by_split']['held_out'],
                      'qualification': report['qualification']}, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
