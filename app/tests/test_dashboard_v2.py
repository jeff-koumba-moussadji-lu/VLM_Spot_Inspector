import base64
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from mission_inspection.dashboard import JS, make_server, marked_path, public_job
from mission_inspection.store import Store

ROOT = Path(__file__).parents[1]
PNG = (ROOT / 'examples/transport_fixture.png').read_bytes()


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'data', disk_reserve=0)
        self.ident, _ = self.store.enqueue('capture', PNG, {
            'action_name': '<script>alert(1)</script>', 'api_token': 'do-not-publish',
            'orbit_capture_uuid': 'capture-uuid', 'orbit_run_event_uuid': 'event-uuid',
            'orbit_run_uuid': 'run-uuid', 'timestamp': '2026-11-04T12:00:00Z'}, mode='live')
        self.job = self.store.claim(['live'])
        self.output = self.store.root / 'attempts' / self.ident / '1' / 'workspace' / 'output'
        self.output.mkdir(parents=True)
        self.marked = self.output / (self.ident + '.png')
        self.marked.write_bytes(PNG)
        self.row = {'value': None, 'candidate_value': 12.5, 'unit': 'psi',
                    'status': 'needs_review', 'marks_status': 'available',
                    'marked_image_path': str(self.marked.relative_to(self.store.root)),
                    'raw_response': {'secret': 'do-not-publish'},
                    'timings': {'total_seconds': 41.2, 'vlm_seconds': 37.4}}
        self.store.finish(self.ident, 'done', {'result': self.row, 'worker_wall_seconds': 42,
            'capture_to_result_seconds': 50, 'queue_wait_seconds': 8})
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
        self.tmp.cleanup()

    def start(self, **kwargs):
        self.server = make_server(self.store, 0, **kwargs)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = ('https' if kwargs.get('tls_cert') else 'http') + '://127.0.0.1:%s' % self.server.server_port
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))

    @unittest.skipUnless(shutil.which('node'), 'Node needed for JavaScript syntax verification')
    def test_viewer_javascript_parses(self):
        result = subprocess.run(['node', '--check'], input=JS, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_state_has_exact_identities_and_no_raw_model_or_private_metadata(self):
        self.start()
        with self.http.open(self.base + '/api/state') as response:
            data = response.read()
            state = json.loads(data)
        job = state['jobs'][0]
        self.assertNotIn(b'do-not-publish', data)
        self.assertNotIn(b'marked_image_path', data)
        self.assertEqual(job['metadata']['orbit_capture_uuid'], 'capture-uuid')
        self.assertEqual(job['metadata']['action_name'], '<script>alert(1)</script>')
        self.assertEqual(job['result']['capture_to_result_seconds'], 50)
        self.assertEqual(job['result']['result']['candidate_value'], 12.5)
        self.assertTrue(job['marks_available'])
        with self.http.open(self.base + '/app.js') as response:
            script = response.read()
        self.assertNotIn(b'innerHTML', script)
        self.assertIn(b'textContent', script)

    def test_original_and_marks_routes_are_separate(self):
        self.start()
        for prefix in ('image', 'marked'):
            with self.http.open(self.base + '/' + prefix + '/' + self.ident) as response:
                self.assertEqual(response.read(), PNG)
        self.assertEqual((self.store.root / self.store.job(self.ident)['image_path']).read_bytes(), PNG)

    def test_unavailable_or_conflicting_marks_never_serve_old_annotation(self):
        job = self.store.job(self.ident)
        for status in ('unavailable', 'suppressed_conflict', None):
            job['result']['result']['marks_status'] = status
            self.assertIsNone(marked_path(self.store, job))
            self.assertFalse(public_job(self.store, job)['marks_available'])

    def test_marks_cannot_read_other_attempt_or_secret_file(self):
        job = self.store.job(self.ident)
        row = job['result']['result']
        row['marked_image_path'] = job['image_path']
        self.assertIsNone(marked_path(self.store, job))
        row['marked_image_path'] = str(self.marked.relative_to(self.store.root))
        job['attempts'] = 2
        self.assertIsNone(marked_path(self.store, job))
        job['attempts'] = 1
        self.marked.unlink()
        self.marked.symlink_to(self.store.root / job['image_path'])
        self.assertIsNone(marked_path(self.store, job))

    def test_unknown_host_and_write_routes_rejected(self):
        self.start()
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.http.open(urllib.request.Request(self.base + '/api/state', headers={'Host': 'evil.example'}))
        self.assertEqual(e.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError):
            self.http.open(urllib.request.Request(self.base + '/api/state', data=b'{}'))

    def test_remote_http_and_frame_injection_rejected(self):
        with self.assertRaises(ValueError):
            make_server(self.store, 0, bind='0.0.0.0')
        with self.assertRaises(ValueError):
            make_server(self.store, 0, orbit_origin='https://orbit.example')
        with self.assertRaises(ValueError):
            make_server(self.store, 0, tls_cert='unused', tls_key='unused',
                        orbit_origin="https://orbit.example; script-src *")

    def test_auth_file_permissions_checked(self):
        auth = self.root / 'auth.json'
        auth.write_text(json.dumps({'username': 'viewer', 'password': 'a-long-test-password'}))
        auth.chmod(0o644)
        with self.assertRaises(ValueError):
            make_server(self.store, 0, tls_cert='unused', tls_key='unused', auth_file=auth)

    @unittest.skipUnless(shutil.which('openssl'), 'openssl needed for temporary HTTPS test certificate')
    def test_https_requires_auth_and_allows_only_requested_orbit_frame(self):
        cert, key, auth = [self.root / x for x in ('cert.pem', 'key.pem', 'auth.json')]
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-keyout', str(key), '-out', str(cert), '-days', '1',
                        '-subj', '/CN=127.0.0.1'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        auth.write_text(json.dumps({'username': 'viewer', 'password': 'a-long-test-password'}))
        auth.chmod(0o600)
        self.start(tls_cert=str(cert), tls_key=str(key), auth_file=str(auth),
                   public_hostname='127.0.0.1', orbit_origin='https://orbit.example')
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.http.open(self.base + '/api/state')
        self.assertEqual(error.exception.code, 401)
        credentials = base64.b64encode(b'viewer:a-long-test-password').decode()
        request = urllib.request.Request(self.base + '/api/state', headers={'Authorization': 'Basic ' + credentials})
        with self.http.open(request) as response:
            self.assertIn('frame-ancestors https://orbit.example;', response.headers['Content-Security-Policy'])
            self.assertEqual(len(json.load(response)['jobs']), 1)
        request = urllib.request.Request(self.base + '/api/state', headers={'Authorization': 'Basic wrong'})
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.http.open(request)
        self.assertEqual(error.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
