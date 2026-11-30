"""Synthetic GET-only delivery tests; no hardware/accuracy claim."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection.daq_publish import CHANNEL_PREFIX
from mission_inspection.orbit import API, OrbitContractError, OrbitHTTPError
from mission_inspection.orbit_monitor import (DeliveryMonitor, STATUS_KEY, configuration,
                                              configuration_fingerprint, watch)
from mission_inspection.store import Store
from mission_inspection.util import encode, sha

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()
NOW = 1793880900  # 2026-11-05 12:15 UTC


def published(store, key='photo', clock='local_utc'):
    source = dict(action_id=dict(group_name='real-capture-group', action_name='Gauge 1',
                  timestamp='2026-11-05T12:01:00.123456789Z'), channel='ptz', data_name='color', id='42')
    jid, _ = store.enqueue('spot:robot-1:epoch:' + key, PNG,
        dict(provenance='live_daq_store', data_id=source,
             timestamp='2026-11-05T12:01:00Z', timestamp_clock=clock), 'live')
    store.claim(['live'])
    store.finish(jid, 'done', {'result': {'status': 'needs_review'}})
    doc = dict(job_id=jid, source_image_sha256=sha(PNG), source_data_id=source,
               derived_image_sha256=sha(b'marked'), reading={'value': 12.5, 'unit': 'bar'})
    folder = store.root / 'publications' / jid / 'a1'
    folder.mkdir(parents=True)
    raw = encode(doc).encode()
    (folder / 'document.json').write_bytes(raw)
    (folder / 'marked.jpg').write_bytes(b'marked')
    receipt = dict(state='stored_on_robot', robot_serial='robot-1', artifacts={
        'metadata': dict(state='confirmed', channel=CHANNEL_PREFIX + 'reading',
                         payload_sha256=sha(raw), data_name=jid + '-a1'),
        'marked_image': dict(state='confirmed', channel=CHANNEL_PREFIX + 'marked-image',
                             payload_sha256=sha(b'marked'))})
    store.set('daq_publish:' + jid, receipt)
    return store.job(jid), doc


class Orbit:
    url = 'https://orbit.example'
    config = {}

    def __init__(self, job=None, document=None):
        self.job, self.document = job, document
        self.runs = [dict(uuid='run-1', robotSerial='robot-1', runType='mission',
                         startTime='2026-11-05T12:00:00Z', endTime='2026-11-05T12:10:00Z')]
        self.visible, self.calls, self.broken_marked = True, [], False
        self.total = None

    def get_json(self, path, params=None):
        self.calls.append(('GET', path, params))
        if path == API + 'runs/':
            rows = [r for r in self.runs if not params.get('robotSerial') or r['robotSerial'] == params['robotSerial']]
            return dict(resources=rows, total=self.total if self.total is not None else len(rows))
        if path.startswith(API + 'runs/'):
            return next(x for x in self.runs if path.endswith(x['uuid']))
        if path == API + 'run_events/':
            run_id = params['runUuid']
            events = [dict(uuid=run_id + '-event', runUuid=run_id, actionName='Gauge 1',
                           metadataFileUrl='/metadata')] if self.visible and self.job else []
            return dict(resources=events, total=len(events))
        if path == API + 'run_captures/':
            event = params['runEventUuid']
            caps = [dict(uuid=event + '-source', runEventUuid=event, channelName='ptz', dataUrl='/source'),
                    dict(uuid=event + '-marked', runEventUuid=event,
                         channelName=CHANNEL_PREFIX + 'marked-image', dataUrl='/marked')]
            return dict(resources=caps, total=len(caps))
        raise AssertionError(path)

    def get_bytes(self, path, params=None, limit=None):
        self.calls.append(('GET', path, params))
        if path == API + 'api_token/authenticate':
            return b'{}'
        if path == '/source':
            return PNG
        if path == '/marked':
            return b'wrong marked' if self.broken_marked else b'marked'
        if path == '/metadata':
            source = self.job['metadata']['data_id']
            meta_id = dict(action_id=source['action_id'], channel=CHANNEL_PREFIX + 'reading',
                           data_name=self.job['id'] + '-a1')
            return json.dumps({'actions': [{'data': {'ptz': [{'data_id': source,
                'metadata': {CHANNEL_PREFIX + 'reading': [dict(data_id=meta_id,
                    data={'project_gauge_ai': self.document})]}}]}}]}).encode()
        raise AssertionError(path)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def setup_capture(self, clock='local_utc', config=None):
        self.job, doc = published(self.store, clock=clock)
        self.orbit = Orbit(self.job, doc)
        self.monitor = DeliveryMonitor(self.store, self.orbit, config, now=lambda: NOW)

    def test_exact_bytes_and_metadata_proof_is_saved_and_not_repeated(self):
        self.setup_capture()
        report = self.monitor.once()
        self.assertEqual(report['verified'], 1)
        saved = self.store.get('orbit_delivery:' + self.job['id'])
        self.assertTrue(saved['orbit_api_delivery_verified'])
        self.assertEqual(saved, self.store.get('orbit_verification:' + self.job['id']))
        self.assertEqual(saved['native_ui_rendering'], 'unverified')
        self.assertEqual(saved['run_uuid'], 'run-1')
        self.assertEqual(self.orbit.calls[0][2]['robotSerial'], 'robot-1')
        self.orbit.calls.clear()
        self.assertEqual(self.monitor.once()['jobs_checked'], 0)
        self.assertEqual(self.orbit.calls, [('GET', API + 'runs/', {'types': 0, 'orderBy': 'newest', 'limit': 100})])

    def test_late_sync_keeps_pending_then_becomes_verified(self):
        self.setup_capture()
        self.orbit.visible = False
        self.assertEqual(self.monitor.once()['pending'], 1)
        self.assertEqual(self.store.get('orbit_delivery:' + self.job['id'])['status'], 'pending_sync')
        self.orbit.visible = True
        self.assertEqual(self.monitor.once()['verified'], 1)

    def test_wrong_marked_bytes_do_not_pass(self):
        self.setup_capture()
        self.orbit.broken_marked = True
        self.assertEqual(self.monitor.once()['verified'], 0)
        self.assertFalse(self.store.get('orbit_delivery:' + self.job['id'])['orbit_api_delivery_verified'])

    def test_matching_image_bytes_with_wrong_reading_metadata_do_not_pass(self):
        self.setup_capture()
        self.orbit.document['reading']['value'] = 99
        self.assertEqual(self.monitor.once()['verified'], 0)

    def test_forged_origin_serial_never_becomes_a_candidate(self):
        self.setup_capture()
        receipt = self.store.get('daq_publish:' + self.job['id'])
        receipt['robot_serial'] = 'different-robot'
        self.store.set('daq_publish:' + self.job['id'], receipt)
        self.assertEqual(self.monitor.once()['verified'], 0)
        self.assertEqual(len(self.orbit.calls), 1)

    def test_identical_proofs_in_two_runs_are_ambiguous_without_intermediate_success(self):
        self.setup_capture()
        self.orbit.runs.append(dict(self.orbit.runs[0], uuid='run-2'))
        with patch.object(self.store, 'set', wraps=self.store.set) as write:
            self.assertEqual(self.monitor.once()['ambiguous'], 1)
        delivery_writes = [c.args[1] for c in write.call_args_list if c.args[0].startswith('orbit_delivery:')]
        self.assertEqual(len(delivery_writes), 1)
        self.assertFalse(delivery_writes[0]['orbit_api_delivery_verified'])
        self.assertEqual(delivery_writes[0]['status'], 'ambiguous')

    def test_candidate_time_and_robot_filters_never_use_mission_names(self):
        self.setup_capture()
        run = self.orbit.runs[0]
        self.orbit.runs = [dict(run, robotSerial='robot-2'),
                           dict(run, uuid='too-late', startTime='2026-11-05T15:00:00Z', endTime=None)]
        self.assertEqual(self.monitor.once()['pending'], 1)
        saved = self.store.get('orbit_delivery:' + self.job['id'])
        self.assertEqual(saved['candidate_run_uuids'], [])
        self.assertFalse(any(c[1] == API + 'run_events/' for c in self.orbit.calls))

    def test_unknown_clock_uses_recent_candidates_but_exact_source_proof(self):
        self.setup_capture(clock='robot_unsynchronized')
        self.orbit.runs[0]['startTime'] = '2026-11-05T13:00:00Z'
        self.orbit.runs[0]['endTime'] = None
        self.assertEqual(self.monitor.once()['verified'], 1)

    def test_bounded_run_list_and_lookback_are_visible_not_full_history_scan(self):
        self.setup_capture()
        self.orbit.total = 100000
        self.orbit.runs[0].update(startTime='2026-11-01T12:00:00Z', endTime='2026-11-01T12:10:00Z')
        report = self.monitor.once()
        self.assertTrue(report['candidate_scope']['recent_list_truncated'])
        self.assertEqual(report['candidate_runs'], 0)
        self.assertEqual(len(self.orbit.calls), 1)

    def test_nonconfirmed_and_nonlive_publications_never_verified(self):
        self.setup_capture()
        self.store.set('daq_publish:' + self.job['id'], {'state': 'uncertain'})
        self.assertEqual(self.monitor.once()['jobs_checked'], 0)

    def test_partial_candidate_network_failure_does_not_install_success(self):
        self.setup_capture()
        self.orbit.runs.append(dict(self.orbit.runs[0], uuid='run-2'))
        real_get = self.orbit.get_json
        def get(path, params=None):
            if path == API + 'runs/run-2':
                raise OrbitHTTPError(503)
            return real_get(path, params)
        self.orbit.get_json = get
        with self.assertRaises(OrbitHTTPError):
            self.monitor.once()
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))
        self.assertIsNone(self.store.get(self.monitor.cursor_key))

    def test_keyset_scan_is_fair_to_multiple_pending_jobs(self):
        a, _ = published(self.store, 'a')
        b, _ = published(self.store, 'b')
        orbit = Orbit()
        monitor = DeliveryMonitor(self.store, orbit, {'max_jobs': 1}, now=lambda: NOW)
        monitor.once()
        monitor.once()
        self.assertIsNotNone(self.store.get('orbit_delivery:' + a['id']))
        self.assertIsNotNone(self.store.get('orbit_delivery:' + b['id']))

    def test_connection_status_requires_authenticated_successful_poll(self):
        orbit = Orbit()
        args = SimpleNamespace(orbit_config='unused', service_id='service-123', interval=30, watch=False)
        with patch('mission_inspection.orbit_monitor.read_json', return_value={}), \
             patch('mission_inspection.orbit_monitor.OrbitClient', return_value=orbit), \
             patch('mission_inspection.orbit_monitor.check_schema'):
            watch(self.store, args)
        status = self.store.get(STATUS_KEY)
        self.assertTrue(status['connected'])
        self.assertFalse(status['failed'])
        self.assertEqual(status['service_id'], 'service-123')
        self.assertIsNotNone(status['first_poll'])
        self.assertIsNotNone(status['last_poll'])
        self.assertEqual(status['summary']['jobs_checked'], 0)
        self.assertEqual(orbit.calls[0][1], API + 'api_token/authenticate')

    def test_config_paths_resolve_beside_config_and_fingerprint_detects_token_rotation(self):
        folder = self.store.root / 'config'
        folder.mkdir()
        (folder / 'token').write_text('token-one')
        path = folder / 'orbit.json'
        path.write_text(json.dumps({'url': Orbit.url + '/', 'token_file': 'token'}))
        cfg = configuration(path)
        self.assertEqual(cfg['token_file'], str(folder / 'token'))
        self.assertEqual(cfg['url'], Orbit.url)
        first = configuration_fingerprint(cfg)
        (folder / 'token').write_text('token-two')
        self.assertNotEqual(first, configuration_fingerprint(cfg))
        self.assertNotIn('token-one', first)

    def test_supplied_configuration_fingerprint_blocks_changed_file_before_connection(self):
        args = SimpleNamespace(orbit_config='unused', service_id='sid', watch=True,
                               config_fingerprint='different')
        with patch('mission_inspection.orbit_monitor.read_json', return_value={}), \
             patch('mission_inspection.orbit_monitor.OrbitClient') as constructor, \
             self.assertRaisesRegex(ValueError, 'differs'):
            watch(self.store, args)
        constructor.assert_not_called()
        self.assertTrue(self.store.get(STATUS_KEY)['failed'])
        self.assertFalse(self.store.get(STATUS_KEY)['connected'])

    def test_failed_auth_is_never_ready(self):
        orbit = Orbit()
        orbit.get_bytes = lambda *a, **kw: (_ for _ in ()).throw(OrbitHTTPError(401))
        args = SimpleNamespace(orbit_config='unused', service_id='sid', interval=30, watch=True)
        with patch('mission_inspection.orbit_monitor.read_json', return_value={}), \
             patch('mission_inspection.orbit_monitor.OrbitClient', return_value=orbit), \
             self.assertRaises(OrbitHTTPError):
            watch(self.store, args)
        status = self.store.get(STATUS_KEY)
        self.assertFalse(status['connected'])
        self.assertTrue(status['failed'])
        self.assertIsNone(status['first_poll'])

    def test_transient_backoff_is_bounded_and_status_not_ready(self):
        orbit = Orbit()
        orbit.get_bytes = lambda *a, **kw: (_ for _ in ()).throw(OrbitHTTPError(503))
        args = SimpleNamespace(orbit_config='unused', service_id='sid', interval=30, watch=True)
        sleeps = []
        def sleep(delay):
            sleeps.append(delay)
            self.assertFalse(self.store.get(STATUS_KEY)['connected'])
            if len(sleeps) == 5:
                raise KeyboardInterrupt()
        with patch('mission_inspection.orbit_monitor.read_json', return_value={}), \
             patch('mission_inspection.orbit_monitor.OrbitClient', return_value=orbit), \
             patch('mission_inspection.orbit_monitor.time.sleep', side_effect=sleep), \
             self.assertRaises(KeyboardInterrupt):
            watch(self.store, args)
        self.assertEqual(sleeps, [30, 60, 120, 120, 120])
        self.assertFalse(self.store.get(STATUS_KEY)['failed'])

    def test_missing_late_artifact_get_retries_instead_of_permanent_failure(self):
        orbit = Orbit()
        args = SimpleNamespace(orbit_config='unused', service_id='sid', interval=30, watch=True)
        with patch('mission_inspection.orbit_monitor.read_json', return_value={}), \
             patch('mission_inspection.orbit_monitor.OrbitClient', return_value=orbit), \
             patch('mission_inspection.orbit_monitor.check_schema'), \
             patch('mission_inspection.orbit_monitor.DeliveryMonitor.once', side_effect=OrbitHTTPError(404)), \
             patch('mission_inspection.orbit_monitor.time.sleep', side_effect=KeyboardInterrupt), \
             self.assertRaises(KeyboardInterrupt):
            watch(self.store, args)
        state = self.store.get(STATUS_KEY)
        self.assertFalse(state['connected'])
        self.assertFalse(state['failed'])
        self.assertEqual(state['phase'], 'retrying')


if __name__ == '__main__':
    unittest.main()
