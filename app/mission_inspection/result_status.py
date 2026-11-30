"""Read recent field readings, robot-store receipts and separate Orbit proof."""
import argparse
import math
import os
from pathlib import Path
from .store import Store
from .daq_publish import receipts


def _text(value):
    return str(value or '').replace('\r', ' ').replace('\n', ' ')


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _reading(row):
    accepted = row.get('status') == 'ok' and _finite(row.get('value'))
    value = row.get('value') if accepted else row.get('candidate_value')
    label = 'reading' if accepted else 'candidate'
    if _finite(value):
        return '%s %s %s' % (label, value, _text(row.get('unit')) or '(unit unknown)')
    if isinstance(row.get('candidate_text'), str) and row['candidate_text']:
        return 'candidate text %s' % _text(row['candidate_text'])
    return 'no reading'


def lines(store, job):
    answer = job.get('result') or {}
    row = answer.get('result') or {}
    sec = answer.get('worker_wall_seconds')
    elapsed = '%.2fs' % sec if _finite(sec) else 'pending'
    publication = receipts(store, job['id'])
    artifacts = ['%s=%s%s' % (k, v.get('state', '?'), '/#%s' % v['robot_capture_id'] if v.get('robot_capture_id') else '')
                 for k, v in publication.get('artifacts', {}).items()]
    orbit = store.get('orbit_delivery:' + job['id']) or {}
    orbit_api = 'verified' if orbit.get('orbit_api_delivery_verified') is True else 'unverified'
    # API retrieval never establishes rendering in Orbit's native inspection UI.
    orbit_ui = 'verified' if orbit.get('native_ui_rendering') == 'verified' else 'unverified'
    action = _text(job['metadata'].get('action_name') or job['id'])
    header = '%s | %s | image status %s | worker %s | marks %s | DAQ %s | Orbit API %s / UI %s' % (
        action, job['state'], row.get('status', 'pending'), elapsed,
        row.get('marks_status', 'pending'), ', '.join(artifacts) or 'no receipt', orbit_api, orbit_ui)
    model_seconds = answer.get('model_request_wall_seconds')
    if model_seconds is None and isinstance(row.get('timings'), dict):
        model_seconds = row['timings'].get('vlm_seconds')
    header += ' | captured %s | model request %s' % (
        _text(answer.get('capture_timestamp') or job['metadata'].get('timestamp')) or 'unknown',
        '%.2fs' % model_seconds if _finite(model_seconds) and model_seconds >= 0 else 'unknown')
    if answer.get('queue_wait_exceeded_300_seconds') is True:
        header += ' | delayed backlog: queue wait exceeded 300s'
    if answer.get('error'):
        header += ' | error %s' % _text(answer['error'])
    fields = row.get('readings')
    if not isinstance(fields, list):
        return [header + ' | ' + _reading(row)]
    result = [header]
    for field in fields:
        if not isinstance(field, dict):
            continue
        result.append('  %s | %s | %s | %s | evidence %s' % (
            _text(field.get('label') or field.get('field_id') or 'unlabelled field'),
            _text(field.get('role') or 'unknown role'), _text(field.get('status') or 'unknown'),
            _reading(field), _text(field.get('marks_evidence') or 'unavailable')))
    if not fields:
        result.append('  No fields returned.')
    if row.get('readings_complete') is False:
        result.append('  Extraction incomplete; omitted fields are not successful readings.')
    return result


def line(store, job):
    """Compatibility entry point, now returning one line per multi-field result."""
    return '\n'.join(lines(store, job))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit', type=int, default=25)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error('--limit must be 1..1000')
    store = Store(os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    jobs = store.jobs(args.limit)
    if not jobs:
        print('No image jobs in the queue. Check capture status or run RECOVER_MISSION.sh.')
    for job in jobs:
        print(line(store, job))


if __name__ == '__main__':
    main()
