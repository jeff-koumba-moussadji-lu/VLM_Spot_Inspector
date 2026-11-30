"""Read-only, bounded automatic Orbit delivery verification (Python 3.8+).

Run discovery is only a candidate filter. Exact source identity, exported nested
metadata and image hashes are proved by orbit_verify.verify_delivery. Neither a
DAQ write receipt nor a matching mission/action name is an Orbit delivery proof.
"""
import json
import time
from pathlib import Path

from .daq_publish import receipts
from .orbit import API, OrbitClient, OrbitContractError, OrbitHTTPError
from .orbit_probe import check_schema, envelope, identifier, origin
from .orbit_verify import local_evidence, stamp, verify_delivery
from .util import encode, lock, read_json, sha, utcnow

STATUS_KEY = 'orbit-monitor_status'


def configuration(path):
    """Resolve credential/trust paths identically in the parent and child."""
    path = Path(path).expanduser().resolve()
    value = read_json(path)
    if not isinstance(value, dict):
        raise ValueError('Orbit configuration must be a JSON object')
    cfg = dict(value)
    if 'url' in cfg:
        cfg['url'] = origin(cfg['url'])
    for key in ('token_file', 'ca_file', 'spec_file'):
        if cfg.get(key):
            item = Path(cfg[key]).expanduser()
            cfg[key] = str((path.parent / item).resolve() if not item.is_absolute() else item.resolve())
    return cfg


def configuration_fingerprint(config):
    """Identify loaded settings and file contents without exposing credentials."""
    evidence = {'config': config, 'files': {}}
    for key, limit in (('token_file', 16384), ('ca_file', 1024 ** 2), ('spec_file', 12 * 1024 ** 2)):
        if config.get(key):
            with Path(config[key]).open('rb') as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError('Orbit ' + key + ' exceeds the configuration size limit')
            evidence['files'][key] = sha(raw)
    return sha(encode(evidence).encode())


def _integer(config, key, default, lower, upper):
    value = config.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise ValueError('monitor.' + key + ' must be an integer')
    if not lower <= value <= upper:
        raise ValueError('monitor.' + key + ' is outside its supported bounds')
    return int(value)


class _BufferedStore:
    """Do not publish an intermediate candidate's success before ambiguity checks."""
    def __init__(self, store):
        self.store = store

    def __getattr__(self, key):
        return getattr(self.store, key)

    def set(self, key, value):
        if not key.startswith('orbit_delivery:'):
            raise RuntimeError('Unexpected mutation from read-only delivery verifier')


class _HeartbeatClient:
    def __init__(self, client, heartbeat):
        self.client, self.heartbeat = client, heartbeat

    def __getattr__(self, key):
        return getattr(self.client, key)

    def get_json(self, *args, **kwargs):
        value = self.client.get_json(*args, **kwargs)
        self.heartbeat()
        return value

    def get_bytes(self, *args, **kwargs):
        value = self.client.get_bytes(*args, **kwargs)
        self.heartbeat()
        return value


class DeliveryMonitor:
    def __init__(self, store, client, config=None, now=time.time):
        self.store, self.client, self.now = store, client, now
        cfg = config if config is not None else client.config.get('monitor', {})
        if not isinstance(cfg, dict):
            raise ValueError('orbit.monitor must be an object')
        self.max_runs = _integer(cfg, 'max_runs', 100, 1, 100)
        self.max_jobs = _integer(cfg, 'max_jobs', 25, 1, 100)
        self.lookback = _integer(cfg, 'lookback_seconds', 86400, 300, 604800)
        self.tolerance = _integer(cfg, 'clock_tolerance_seconds', 120, 0, 600)
        self.namespace = 'orbit-monitor:' + sha(client.url.encode())[:16] + ':'
        self.cursor_key = self.namespace + 'job_cursor'
        self.verified_prefix = self.namespace + 'verified:'

    def _jobs(self):
        # Keyset iteration is fair to older pending publications without loading
        # the full history. Successfully verified attempts are excluded in SQL.
        cursor = self.store.get(self.cursor_key, '')
        with self.store.connection() as db:
            query = ("SELECT j.id,p.value AS publication FROM jobs j "
                     "JOIN kv p ON p.key='daq_publish:' || j.id "
                     "LEFT JOIN kv v ON v.key=? || j.id || ':' || j.attempts "
                     "WHERE j.mode='live' AND j.state='done' AND v.key IS NULL AND j.id>? "
                     "ORDER BY j.id LIMIT ?")
            rows = db.execute(query, (self.verified_prefix, cursor, self.max_jobs)).fetchall()
            if not rows and cursor:
                rows = db.execute(query, (self.verified_prefix, '', self.max_jobs)).fetchall()
        jobs = []
        for row in rows:
            publication = json.loads(row['publication'])
            job = self.store.job(row['id'])
            if (publication.get('state') == 'stored_on_robot' and job is not None and
                    job.get('metadata', {}).get('provenance') == 'live_daq_store'):
                jobs.append(job)
        # Advance only after the full poll succeeds; failures retry the same batch.
        return jobs, rows[-1]['id'] if rows else ''

    def _runs(self, robot_serial=None):
        params = {'types': 0, 'orderBy': 'newest', 'limit': self.max_runs}
        if robot_serial:
            params['robotSerial'] = robot_serial
        rows, total = envelope(self.client.get_json(API + 'runs/', params))
        if len(rows) > self.max_runs:
            raise OrbitContractError('Orbit ignored the bounded run limit')
        seen, selected = set(), []
        floor = int((self.now() - self.lookback) * 10 ** 9)
        for run in rows:
            key = identifier(run.get('uuid'), 'run UUID')
            if key in seen or not isinstance(run.get('robotSerial'), str) or not run['robotSerial']:
                raise OrbitContractError('Run list contains duplicate identity or missing robot serial')
            if robot_serial and run['robotSerial'] != robot_serial:
                raise OrbitContractError('Orbit ignored the requested robot serial filter')
            seen.add(key)
            if run.get('runType') != 'mission':
                continue
            start, end = stamp(run.get('startTime')), stamp(run.get('endTime'))
            if end is not None and start is not None and end < start:
                raise OrbitContractError('Run end precedes its start')
            # Active/untimed runs remain bounded by the 100-row query. Completed
            # runs older than the configured lookback require explicit verification.
            if end is not None and end < floor:
                continue
            selected.append(run)
        return selected, dict(recent_run_limit=self.max_runs, recent_rows=len(rows),
                              total_runs=total, recent_list_truncated=total > len(rows),
                              lookback_seconds=self.lookback, robot_serial_filter=robot_serial)

    def _candidates(self, job, runs):
        meta = job.get('metadata', {})
        serial = receipts(self.store, job['id']).get('robot_serial')
        if not serial or not job['source_key'].startswith('spot:' + serial + ':'):
            return []
        when = stamp(meta.get('timestamp'))
        synchronized = meta.get('timestamp_clock') in ('local_utc', 'orbit_api_utc') and when is not None
        tolerance = self.tolerance * 10 ** 9
        found = []
        for run in runs:
            if run['robotSerial'] != serial:
                continue
            start, end = stamp(run.get('startTime')), stamp(run.get('endTime'))
            if synchronized and ((start is not None and when < start - tolerance) or
                                 (end is not None and when > end + tolerance)):
                continue
            found.append(run['uuid'])
        return found

    def once(self):
        jobs, cursor = self._jobs()
        serials = {receipts(self.store, job['id']).get('robot_serial') for job in jobs}
        serials.discard(None)
        # A normal deployment follows one robot. Scope its bounded discovery so
        # other robots' busy fleets cannot displace the relevant recent mission.
        # Mixed-robot recovery batches retain the explicit global recent bound.
        serial_filter = next(iter(serials)) if len(serials) == 1 else None
        runs, scope = self._runs(serial_filter)  # A real GET even with no jobs.
        reports, candidates, prepared = {}, {}, {}
        for job in jobs:
            row = dict(job_id=job['id'], attempt=job['attempts'],
                       source_image_sha256=job['image_sha256'], origin=self.client.url,
                       status='pending_sync', orbit_api_delivery_verified=False,
                       native_ui_rendering='unverified', checked_at=utcnow(),
                       orbit_writes=0, candidate_scope=scope, checks={})
            reports[job['id']] = row
            try:
                local_evidence(self.store, job)
            except (ValueError, OSError, KeyError):
                row.update(status='local_evidence_unavailable',
                           reason='Confirmed outgoing snapshot is missing, inconsistent or incomplete.')
                continue
            candidates[job['id']] = self._candidates(job, runs)
            row['candidate_run_uuids'] = candidates[job['id']]
            row['reason'] = ('Waiting for exact remote artifacts; no missing-delivery deadline is inferred.'
                             if candidates[job['id']] else
                             'No candidate in the bounded recent-run window. Waiting for sync; older captures need explicit --run-uuid verification.')
            prepared[job['id']] = job
        evidence = {key: [] for key in prepared}
        # A single run read/proof serves all matching jobs in this batch.
        for run in runs:
            job_ids = [key for key in prepared if run['uuid'] in candidates[key]]
            if not job_ids:
                continue
            result = verify_delivery(self.client, _BufferedStore(self.store), run['uuid'], job_ids)
            for row in result['jobs']:
                evidence[row['job_id']].append(row)
        verified = ambiguous = pending = 0
        for job in jobs:
            key = job['id']
            row = reports[key]
            results = evidence.get(key, [])
            matches = [x for x in results if x.get('orbit_api_delivery_verified') is True]
            conflicting = any('ambiguous' in x.get('reason', '').lower() for x in results)
            if len(matches) == 1 and not conflicting:
                row.update(matches[0])
                row['automatic_run_selection'] = 'unique_exact_artifacts_within_bounded_candidates'
                row.pop('reason', None)
                verified += 1
            elif len(matches) > 1 or conflicting:
                row.update(status='ambiguous', reason='Multiple matching events or runs; automatic delivery remains unverified.')
                ambiguous += 1
            else:
                pending += 1
            # Commit only after every candidate was examined successfully. Failed
            # network reads never install a partial candidate proof as success.
            self.store.set('orbit_delivery:' + key, row)
            self.store.set('orbit_verification:' + key, row)
            if row['orbit_api_delivery_verified']:
                self.store.set(self.verified_prefix + key + ':' + str(job['attempts']),
                               dict(run_uuid=row['run_uuid'], verified_at=row['verified_at']))
        self.store.set(self.cursor_key, cursor)
        return dict(jobs_checked=len(jobs), verified=verified, pending=pending,
                    ambiguous=ambiguous, candidate_runs=len(runs), orbit_writes=0,
                    native_ui_rendering='unverified', candidate_scope=scope)


def _failure(error):
    # Do not put raw remote bodies, URLs or credential-file content into logs.
    if isinstance(error, OrbitHTTPError):
        return 'Orbit GET returned HTTP ' + str(error.status)
    if isinstance(error, OrbitContractError):
        return 'Orbit read contract/proof mismatch: ' + str(error)
    if isinstance(error, ValueError):
        return str(error)
    return type(error).__name__ + ': Orbit connection or local evidence access failed'


def watch(store, args):
    """CLI dispatch target; --watch retries reads, one-shot returns a report."""
    sid = getattr(args, 'service_id', None)
    state = dict(service_id=sid, connected=False, failed=False, first_poll=None,
                 last_poll=None, phase='starting', orbit_writes=0,
                 native_ui_rendering='unverified')
    store.set(STATUS_KEY, state)
    try:
        config = configuration(args.orbit_config)
        fingerprint = configuration_fingerprint(config)
        requested = getattr(args, 'config_fingerprint', None)
        if requested is not None and requested != fingerprint:
            raise ValueError('Orbit configuration differs from the checked pilot configuration; restart with current settings')
        client = OrbitClient(config)
        if configuration_fingerprint(config) != fingerprint:
            raise ValueError('Orbit configuration files changed during initialization; retry startup')
        state.update(origin=client.url, config_fingerprint=fingerprint)
        interval = max(2, min(60, float(getattr(args, 'interval', 30))))
        backoff_limit = _integer(config.get('monitor', {}), 'max_backoff_seconds', 120, 30, 120)
        monitor = DeliveryMonitor(store, client)
    except Exception as error:
        state.update(failed=True, phase='configuration', error=_failure(error))
        store.set(STATUS_KEY, state)
        raise
    failures, prepared = 0, False

    def heartbeat():
        now = time.time()
        state.update(connected=True, failed=False, last_poll=now,
                     first_poll=state['first_poll'] if state['first_poll'] is not None else now)
        state.pop('error', None)
        state.pop('next_retry_at', None)
        store.set(STATUS_KEY, state)

    with lock(store.root / 'orbit-monitor.lock'):
        while True:
            try:
                if not prepared:
                    state['phase'] = 'authenticate'
                    body = client.get_bytes(API + 'api_token/authenticate')
                    if body.lstrip().startswith(b'<'):
                        raise OrbitContractError('Authentication endpoint returned markup')
                    state['phase'] = 'read_contract'
                    check_schema(client, state, config.get('spec_file'))
                    prepared = True
                state['phase'] = 'polling'
                monitor.client = _HeartbeatClient(client, heartbeat)
                summary = monitor.once()
                state.update(phase='watching', summary=summary)
                heartbeat()
                failures = 0
                if not getattr(args, 'watch', False):
                    return summary
                delay = interval
            except Exception as error:
                failures += 1
                # A partially synchronized event may temporarily have a missing
                # artifact URL or an incomplete relationship export. After the
                # initial contract check, keep retrying these read-only proofs.
                terminal = (isinstance(error, ValueError) or
                            isinstance(error, OrbitContractError) and not prepared or
                            isinstance(error, OrbitHTTPError) and error.status in (401, 403))
                delay = min(backoff_limit, interval * 2 ** min(failures - 1, 8))
                state.update(connected=False, failed=terminal, phase='blocked' if terminal else 'retrying',
                             error=_failure(error), failures=failures, next_retry_at=time.time() + delay)
                store.set(STATUS_KEY, state)
                print('ORBIT MONITOR:', state['error'], flush=True)
                if terminal or not getattr(args, 'watch', False):
                    raise
            time.sleep(delay)
