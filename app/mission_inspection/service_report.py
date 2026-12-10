"""Plain-language status and results for the person looking after the robot."""
import argparse
import getpass
import json
import os
import time
from pathlib import Path

from .store import Store
from .util import atomic_json, read_json

WORDS = {'ok': 'READ', 'needs_review': 'REVIEW', 'unreadable': 'NO READING', 'error': 'NO READING'}


def _read(path):
    try:
        return read_json(path)
    except (OSError, ValueError):
        return {}


def _ago(stamp, now=None):
    if not isinstance(stamp, (int, float)):
        return 'never'
    seconds = max(0, (now or time.time()) - stamp)
    if seconds < 90:
        return '%d s ago' % seconds
    if seconds < 5400:
        return '%d min ago' % (seconds / 60)
    return '%.1f h ago' % (seconds / 3600.0)


def _fields(row):
    parts = []
    for f in row.get('readings') or []:
        if f.get('display', True) is False:
            continue
        value = f.get('value') if f.get('value') is not None else f.get('candidate_value')
        text = f.get('text') if f.get('text') not in (None, '') else ('%g' % value if isinstance(value, (int, float)) else '-')
        label = f.get('label') or 'Reading'
        parts.append('%s%s %s' % ('' if label in ('Pointer reading', 'Reading') else label + ' ', text, f.get('unit') or ''))
    return '; '.join(p.strip() for p in parts) or '-'


def service_line(boot, session, now):
    state = boot.get('state')
    fresh = isinstance(boot.get('at'), (int, float)) and now - boot['at'] < 120
    if not boot:
        return 'NOT INSTALLED (no boot service has run here)'
    if not fresh and state == 'session_running' and session.get('state') == 'running' \
            and isinstance(session.get('at'), (int, float)) and now - session['at'] < 120:
        fresh = True    # the session refreshes its own stamp every poll; the boot stamp may be older
    if not fresh:
        return 'STOPPED (last seen %s, state %s)' % (_ago(boot.get('at'), now), state)
    if state == 'session_running' and session.get('state') == 'running':
        return 'RUNNING since %s, robot login: %s' % (_ago(session.get('since'), now).replace(' ago', ''), boot.get('credential'))
    if state == 'session_running':
        return 'STARTING (%s)' % (session.get('state') or 'connecting')
    if state == 'waiting_for_robot':
        return 'WAITING FOR THE ROBOT at %s (it is off or not reachable); will connect by itself' % boot.get('robot')
    if state == 'no_credential':
        return 'NEEDS A ROBOT LOGIN: %s' % boot.get('detail')
    if state == 'restarting':
        return 'RESTARTING in %s s (last session ended: %s)' % (boot.get('retry_in'), boot.get('last_reason') or 'unknown')
    return str(state).upper()


def live_line(live, now):
    """One line on the inspection-time service that gives Orbit its Key Results."""
    if not live:
        return 'not started (inspections that use spot-gauge-ai-reader get no answer)'
    fresh = isinstance(live.get('at'), (int, float)) and now - live['at'] < 120
    if live.get('phase') == 'stopped' or not fresh:
        return 'STOPPED (last seen %s)' % _ago(live.get('at'), now)
    if live.get('phase') == 'retrying':
        return 'NOT REGISTERED, retrying in %s s: %s' % (live.get('retry_in'), str(live.get('error') or '')[:90])
    if live.get('phase') != 'running':
        return str(live.get('phase') or 'starting').upper()
    reaches = live.get('robot_reaches_service')
    reach = 'yes' if reaches is True else ('NO' if reaches is False else str(reaches)[:160])
    text = 'registered as %s on port %s | robot reaches it: %s | %d request(s)' % (
        live.get('service_name'), live.get('port'), reach, live.get('requests') or 0)
    if live.get('last_status'):
        text += ' | last: %s in %s s, %s key result(s)' % (live.get('last_status'), live.get('last_seconds'),
                                                         live.get('last_key_results') if live.get('last_key_results')
                                                         is not None else 0)
        if live.get('last_error'):
            text += ' (%s)' % str(live['last_error'])[:70]
    return text


def status(data, config):
    now = time.time()
    data = Path(data)
    boot, session = _read(data / 'service-boot-status.json'), _read(data / 'service-session-status.json')
    cfg = _read(config)
    version = (Path(__file__).resolve().parents[1] / 'VERSION').read_text().strip() \
        if (Path(__file__).resolve().parents[1] / 'VERSION').is_file() else '1.0.0'
    lines = ['VLM_Spot_Inspector %s' % version, '']
    lines.append('Service    %s' % service_line(boot, session, now))
    if not data.is_dir():
        lines.append('Data       no data folder yet (%s)' % data)
        return '\n'.join(lines)
    store = Store(str(data))
    collector = store.get('collector_status') or {}
    lines.append('Robot      %s, last answered %s' % (cfg.get('robot', '?'), _ago(collector.get('last_poll'), now)))
    states = store.summary()['states']
    read_count = states.get('done', 0)
    lines.append('Photos     %d received | %d read | %d waiting | %d reading now | %d set aside' % (
        sum(states.values()), read_count, states.get('queued', 0), states.get('processing', 0),
        states.get('blocked', 0) + states.get('error', 0)))
    pub = store.publication_summary()['states']
    lines.append('To Orbit   %d stored on the robot for Orbit | %d waiting | %d need attention' % (
        pub.get('stored_on_robot', 0), pub.get('pending', 0), pub.get('blocked', 0) + pub.get('uncertain', 0)))
    model = _read(data / 'vlm/state.json')
    if not model or not isinstance(model.get('at'), (int, float)) or now - model['at'] > 30:
        lines.append('Model      off (the classical readers work without it)')
    else:
        lines.append('Model      %s%s | installed: %s | free memory %.1f GiB%s' % (
            model.get('state'), (' (Qwen3-VL %s)' % str(model.get('model')).upper()) if model.get('model') else '',
            ', '.join(model.get('installed') or []) or 'none', model.get('available_gib') or 0,
            (' | ' + str(model['detail'])) if model.get('detail') and model.get('state') != 'ready' else ''))
    if cfg.get('live_service') is True:
        lines.append('Live       %s' % live_line(store.get('live_status') or {}, now))
    keyed = store.get('key_results_published') or {}
    if keyed:
        lines.append('Key Res.   %d inspection(s) stored for Orbit Key Results, last %s' % (
            keyed.get('count', 0), _ago(keyed.get('at'), now)))
    else:
        lines.append('Key Res.   none yet')
    lines.append('Assets     %s' % asset_line(data / 'assets.csv'))
    halt = store.get('worker_halt')
    if halt:
        lines.append('Note       the reader paused itself: %s (it restarts by itself)' % str(halt.get('reason'))[:120])
    lines.append('')
    lines.append('Latest readings')
    lines.extend(result_lines(store, 8) or ['  none yet'])
    return '\n'.join(lines)


def asset_line(path):
    """One line on the asset table: how many inspections it describes and whether any row was refused."""
    from .asset_table import AssetTable
    table = AssetTable(path)
    table.lookup(None, None)
    if not Path(path).is_file():
        return 'no asset table (types come from the inspection names; units from the photo)'
    kinds = {}
    for entry in table.entries.values():
        kinds[entry['instrument']] = kinds.get(entry['instrument'], 0) + 1
    text = '%d inspections in the table (%s)' % (len(table.entries), ', '.join('%d %s' % (n, k) for k, n in sorted(kinds.items())))
    if table.problems:
        text += ' | %d row(s) refused: %s' % (len(table.problems), table.problems[0][:90])
    return text


def result_lines(store, limit):
    lines = []
    for job in store.jobs(limit):
        meta = job['metadata']
        when = str(meta.get('timestamp') or '')[11:19]
        name = str(meta.get('action_name') or '?')[:26]
        if job['state'] == 'done' and job.get('result'):
            row = job['result'].get('result') or {}
            seconds = (row.get('timings') or {}).get('total_seconds')
            if row.get('instrument') == 'none':
                lines.append('  %s  %-26s %-10s %s' % (when, name, 'SKIPPED', ('; '.join(row.get('reasons') or [])
                                                                             or 'No instrument at this inspection')[:70]))
                continue
            lines.append('  %s  %-26s %-10s %s%s' % (when, name, WORDS.get(row.get('status'), '?'), _fields(row),
                                                    '   (%.0f s)' % seconds if isinstance(seconds, (int, float)) else ''))
        else:
            lines.append('  %s  %-26s %-10s %s' % (when, name, job['state'].upper(), (job.get('error') or '')[:70]))
    return lines


def save_account(config):
    """Fallback login for robots that do not accept the Core I/O payload credential."""
    config = Path(config)
    cfg = read_json(config)
    print('This saves a Spot ROBOT account (not the Core I/O SSH login, not Orbit) so the service can')
    print('log in by itself after every power-up. It is kept in a private file on the encrypted /data volume.')
    print('Use an account made for this purpose if you can.')
    username = input('Spot robot username: ').strip()
    password = getpass.getpass('Spot robot password (not shown): ')
    if not username or not password:
        raise SystemExit('Nothing saved.')
    import bosdyn.client
    robot = bosdyn.client.create_standard_sdk('gauge-ai-account-check').create_robot(cfg['robot'])
    try:
        robot.authenticate(username, password, timeout=15)
    except Exception as error:
        raise SystemExit('The robot did not accept this account (%s). Nothing saved.' % type(error).__name__)
    path = config.parent / 'robot_account.json'
    old = os.umask(0o077)
    try:
        atomic_json(path, {'robot': cfg['robot'], 'username': username, 'password': password})
        os.chmod(str(path), 0o600)
    finally:
        os.umask(old)
    print('Saved and verified: %s. The service uses it at its next start (RESTART.sh).' % path)


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='command', required=True)
    a = sub.add_parser('status'); a.add_argument('--data', required=True); a.add_argument('--config', required=True)
    a = sub.add_parser('results'); a.add_argument('--data', required=True); a.add_argument('--limit', type=int, default=30)
    a.add_argument('--json', action='store_true')
    a = sub.add_parser('save-account'); a.add_argument('--config', required=True)
    args = ap.parse_args(argv)
    if args.command == 'status':
        print(status(args.data, args.config))
    elif args.command == 'results':
        store = Store(args.data)
        if args.json:
            print(json.dumps([{'action': j['metadata'].get('action_name'), 'time': j['metadata'].get('timestamp'), 'state': j['state'],
                               'result': (j.get('result') or {}).get('result')} for j in store.jobs(args.limit)], indent=1))
        else:
            print('\n'.join(result_lines(store, args.limit) or ['No readings yet.']))
    else:
        save_account(args.config)


if __name__ == '__main__':
    main()
