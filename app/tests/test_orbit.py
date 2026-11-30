import io
import os
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request
from mission_inspection.orbit import (OrbitClient, OrbitContractError, OrbitPoller, SameOriginRedirect,
                                     _iso, _safe_url, _token_file, check_contract)
from mission_inspection.store import Store

PNG = b'\x89PNG\r\n\x1a\n' + b'fixture-transport-not-an-accuracy-test'


def spec(offset=False):
    names = ['startCreatedAt', 'endCreatedAt', 'limit', 'orderBy', 'robotSerial']
    if offset: names.append('offset')
    return {'openapi': '3.0.0', 'paths': {
        '/run_captures/': {'get': {'parameters': [{'in': 'query', 'name': n} for n in names],
                                 'responses': {'200': {'content': {'application/json': {'schema': {
                                     'type': 'object', 'properties': {'resources': {}, 'total': {}}}}}}}}},
        '/run_events/{runEventUuid}': {'get': {}}}}


def capture(i, created=1200, event='event-a'):
    return {'uuid': 'capture-' + str(i), 'runEventUuid': event, 'createdAt': _iso(created),
            'channelName': 'gauge', 'dataUrl': '/data/' + str(i) + '.png', 'time': _iso(900)}


class MemoryClient(OrbitClient):
    def __init__(self, rows, offset=False, page_size=2):
        self.url = 'https://orbit.example.org'
        self.config = {}
        self.contract = check_contract(spec(offset))
        self.page_size = page_size
        self.max_pages = 1000
        self.rows = rows
        self.clock = 3000
        self.calls = []
        self.images = []
        self.event = {'uuid': 'event-a', 'actionName': 'Gauge 1', 'runUuid': 'run-1',
                      'actionUuid': 'action-1', 'missionName': 'normal mission'}
        self.fail = None

    def system_ms(self): return self.clock

    def get_json(self, path, params=None):
        self.calls.append((path, params))
        if path.startswith('/api/v0/run_events/'): return dict(self.event)
        if path == '/api/v0/run_captures/':
            from mission_inspection.orbit import _millis
            low, high = _millis(params['startCreatedAt']), _millis(params['endCreatedAt'])
            selected = sorted([r for r in self.rows if low <= _millis(r['createdAt']) < high], key=lambda r: r['createdAt'])
            offset = params.get('offset', 0)
            return {'resources': selected[offset:offset + params['limit']], 'total': len(selected), 'offset': offset}
        raise AssertionError(path)

    def get_bytes(self, path, params=None, limit=None):
        self.images.append(path)
        if path == self.fail: raise RuntimeError('simulated connection loss')
        return PNG


class ContractTests(unittest.TestCase):
    def test_historical_time_partition_contract(self):
        self.assertEqual(check_contract(spec())['pagination'], 'time_partition')
    def test_offset_requires_actual_spec_parameter(self):
        self.assertEqual(check_contract(spec(True))['pagination'], 'offset')
    def test_unknown_envelope_is_blocked(self):
        s = spec()
        s['paths']['/run_captures/']['get']['responses']['200']['content']['application/json']['schema']['properties'].pop('total')
        with self.assertRaises(OrbitContractError): check_contract(s)
    def test_local_parameter_reference(self):
        s = spec(); p = s['paths']['/run_captures/']['get']['parameters'][0]
        s['components'] = {'parameters': {'start': p}}
        s['paths']['/run_captures/']['get']['parameters'][0] = {'$ref': '#/components/parameters/start'}
        self.assertTrue(check_contract(s)['read_supported'])
    def test_external_spec_reference_is_rejected(self):
        s = spec(); s['paths']['/run_captures/']['get']['parameters'][0] = {'$ref': 'https://other/parameter'}
        with self.assertRaises(OrbitContractError): check_contract(s)


class TransportTests(unittest.TestCase):
    def test_cross_origin_image_never_gets_token(self):
        for url in ['https://evil.example/x', '//evil.example/x', 'http://orbit.example.org/x', 'https://user:pass@orbit.example.org/x']:
            with self.assertRaises(OrbitContractError): _safe_url('https://orbit.example.org', url)
    def test_cross_origin_redirect_rejected(self):
        handler = SameOriginRedirect('https://orbit.example.org')
        req = Request('https://orbit.example.org/x', headers={'Authorization': 'Bearer secret'})
        with self.assertRaises(OrbitContractError): handler.redirect_request(req, None, 302, '', {}, 'https://evil.example/x')
    def test_same_origin_signed_url_is_accepted(self):
        self.assertEqual(_safe_url('https://orbit.example.org', '/data/a?key=abc'), 'https://orbit.example.org/data/a?key=abc')
    def test_token_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / 'token'; p.write_text('secret\n'); p.chmod(0o600)
            self.assertEqual(_token_file(p), 'secret'); p.chmod(0o644)
            if os.name == 'posix':
                with self.assertRaises(ValueError): _token_file(p)
    def test_request_bounded_and_tls_url_required(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / 'token'; p.write_text('secret'); p.chmod(0o600)
            with self.assertRaises(ValueError): OrbitClient({'url': 'http://orbit.example.org', 'token_file': str(p)})
            class Opener:
                def open(self, req, timeout): return io.BytesIO(b'123456')
            c = OrbitClient({'url': 'https://orbit.example.org', 'token_file': str(p)}, opener=Opener())
            with self.assertRaises(OrbitContractError): c.get_bytes('/data', limit=4)


class PaginationTests(unittest.TestCase):
    def test_time_partition_returns_every_record(self):
        rows = [capture(i, 1000 + i * 10) for i in range(13)]
        client = MemoryClient(rows); actual = list(client.captures(1000, 2000))
        self.assertEqual({r['uuid'] for r in actual}, {r['uuid'] for r in rows}); self.assertEqual(len(actual), len(rows))
    def test_offset_handles_timestamp_ties(self):
        client = MemoryClient([capture(i, 1000) for i in range(5)], offset=True)
        self.assertEqual(len(list(client.captures(1000, 2000))), 5)
        self.assertEqual([params['offset'] for path, params in client.calls], [0, 2, 4])
    def test_time_partition_refuses_unsplittable_bucket(self):
        client = MemoryClient([capture(i, 1000) for i in range(5)])
        with self.assertRaisesRegex(OrbitContractError, 'Timestamp bucket'): list(client.captures(1000, 2000))
    def test_page_bound_does_not_silently_finish(self):
        client = MemoryClient([capture(i, 1000 + i * 10) for i in range(15)]); client.max_pages = 1
        with self.assertRaisesRegex(OrbitContractError, 'page limit'): list(client.captures(1000, 2000))
    def test_offset_ignored_by_server_rejected(self):
        client = MemoryClient([capture(i) for i in range(5)], offset=True); old = client.get_json
        def ignored(path, params=None): return old(path, dict(params, offset=0) if params else params)
        client.get_json = ignored
        with self.assertRaisesRegex(OrbitContractError, 'offset'): list(client.captures(1000, 2000))
    def test_server_time_filter_must_be_respected(self):
        client = MemoryClient([]); client.get_json = lambda *a, **k: {'resources': [capture(1, 900)], 'total': 1}
        with self.assertRaisesRegex(OrbitContractError, 'time-window'): list(client.captures(1000, 2000))


class PollerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.store = Store(self.tmp.name, disk_reserve=0)
        self.client = MemoryClient([capture(1, 1200), capture(2, 1210)], page_size=100)
        self.poller = OrbitPoller(self.store, self.client); self.poller.initialise(since=_iso(1000))
    def tearDown(self): self.tmp.cleanup()
    def test_idempotent_restart_and_start_now_cannot_reset_lower_bound(self):
        self.assertEqual(self.poller.once(), 2); again = OrbitPoller(self.store, self.client)
        self.assertEqual(again.initialise(start_now=True), 1000); self.assertEqual(again.once(), 0)
        self.assertEqual(len(self.client.images), 2)
    def test_partial_download_failure_keeps_done_images_and_retries_remaining(self):
        self.client.fail = '/data/2.png'
        with self.assertRaises(RuntimeError): self.poller.once()
        self.assertEqual(len(self.store.jobs()), 1); self.assertIsNone(self.store.get('orbit_last_complete_scan'))
        self.client.fail = None; self.assertEqual(self.poller.once(), 1); self.assertEqual(len(self.store.jobs()), 2)
    def test_late_visible_capture_before_last_scan_is_found(self):
        self.poller.once(); self.client.rows.append(capture(3, 1100)); self.assertEqual(self.poller.once(), 1)
    def test_origin_and_run_identity_preserved_without_false_site_element(self):
        self.poller.once(); m = self.store.jobs()[0]['metadata']
        self.assertEqual(m['orbit_run_uuid'], 'run-1'); self.assertEqual(m['orbit_action_uuid'], 'action-1')
        self.assertIsNone(m['orbit_site_element_uuid']); self.assertEqual(m['action_name'], 'Gauge 1')
        self.assertEqual(m['provenance'], 'live_orbit')
    def test_wrong_event_identity_blocks_association(self):
        self.client.event['uuid'] = 'wrong-event'
        with self.assertRaisesRegex(OrbitContractError, 'identity'): self.poller.once()
        self.assertEqual(len(self.store.jobs()), 0)
    def test_distinct_servers_do_not_deduplicate_equal_uuids(self):
        self.poller.once(); self.client.url = 'https://other-orbit.example.org'
        other = OrbitPoller(self.store, self.client); other.initialise(since=_iso(1000))
        self.assertEqual(other.once(), 2); self.assertEqual(len(self.store.jobs()), 4)
    def test_binary_nonimage_is_not_submitted_to_reader(self):
        self.client.get_bytes = lambda *a, **k: b'{"temperature": 8}'
        self.assertEqual(self.poller.once(), 0); self.assertEqual(len(self.store.jobs()), 0)
        self.assertEqual(self.store.summary()['metadata_records'], 2)
    def test_filters_change_namespace(self):
        old = self.poller.namespace; self.client.config['filters'] = {'robotSerial': 'robot-b'}
        self.assertNotEqual(OrbitPoller(self.store, self.client).namespace, old)


if __name__ == '__main__': unittest.main()

class PreflightTests(unittest.TestCase):
    def test_preflight_saves_contract_and_version_without_token(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root, disk_reserve=0)
            client = MemoryClient([])
            client.get_bytes = lambda *a, **k: b''
            client.get_json = lambda path: {'version': '5.1.1'} if path.endswith('version') else spec()
            report = client.preflight(store)
            self.assertTrue(report['read_supported'])
            self.assertTrue((Path(root) / 'orbit_preflight' / 'version.json').is_file())
            self.assertTrue((Path(root) / 'orbit_preflight' / 'openapi.json').is_file())
            self.assertFalse(report['native_orbit_write_supported'])

    def test_schema_fetch_failure_retains_version_and_blocker(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root, disk_reserve=0); client = MemoryClient([])
            client.get_bytes = lambda *a, **k: b''
            def get(path):
                if path.endswith('version'): return {'version': '5.1.1'}
                raise RuntimeError('no raw spec; export local canonical spec')
            client.get_json = get
            with self.assertRaises(RuntimeError): client.preflight(store)
            self.assertFalse(store.get('orbit_preflight')['read_supported'])
            self.assertTrue((Path(root) / 'orbit_preflight' / 'version.json').is_file())
            self.assertIsNone(client.contract)

    def test_version_pin_is_exact_not_substring(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root, disk_reserve=0); client = MemoryClient([])
            client.config['expected_version'] = '5.1.1'
            client.get_bytes = lambda *a, **k: b''
            client.get_json = lambda path: {'version': '5.1.10'} if path.endswith('version') else spec()
            with self.assertRaisesRegex(OrbitContractError, 'version'): client.preflight(store)

    def test_missing_data_url_is_revisited(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root, disk_reserve=0); row = capture(1)
            row['dataUrl'] = None; client = MemoryClient([row])
            poller = OrbitPoller(store, client); poller.initialise(since=_iso(1000))
            self.assertEqual(poller.once(), 0)
            row['dataUrl'] = '/data/1.png'
            self.assertEqual(poller.once(), 1)

    def test_allof_response_properties(self):
        value = spec()
        response_schema = value['paths']['/run_captures/']['get']['responses']['200']['content']['application/json']['schema']
        response_schema['allOf'] = [{'properties': response_schema.pop('properties')}]
        self.assertTrue(check_contract(value)['read_supported'])
