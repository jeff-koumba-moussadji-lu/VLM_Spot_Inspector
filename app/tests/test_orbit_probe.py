import contextlib
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from mission_inspection.orbit import API, OrbitContractError, OrbitHTTPError
from mission_inspection.orbit_probe import (DERIVED_CHANNELS, arguments, check_schema, image_kind, isolated_store,
                                            linked_rows, main, make_client, probe)
from mission_inspection.store import Store
from mission_inspection.util import sha

PNG = (Path(__file__).resolve().parents[1] / 'examples/transport_fixture.png').read_bytes()
START = '2026-11-04T21:20:00Z'
END = '2026-11-04T21:30:00Z'


class MemoryOrbit:
    url = 'https://orbit.example'
    config = {}

    def __init__(self):
        self.run = dict(uuid='my-run', runType='mission', startTime=START, endTime=END,
                        missionName='Pump route', robotSerial='chosen', missionStatus='completed')
        self.event = dict(uuid='event', runUuid='my-run', actionUuid='dial-a', actionName='Meter',
                          eventType='daq', dataCaptures=[{'uuid': 'photo'}])
        self.captures = [dict(uuid='photo', runEventUuid='event', time=START, channelName='PTZ color',
                              dataUrl='/vault/photo?signature=never-emit-this'),
                         dict(uuid='derived-img', runEventUuid='event', channelName=DERIVED_CHANNELS[1],
                              dataUrl='/vault/marked'),
                         dict(uuid='derived-data', runEventUuid='event', channelName=DERIVED_CHANNELS[0]),
                         dict(uuid='plain-data', runEventUuid='event', channelName='temperature',
                              dataUrl='/vault/numerical')]
        self.calls = []
        self.spec_error = OrbitHTTPError(404)

    def get_json(self, path, params=None):
        self.calls.append((path, params))
        path = path.rstrip('/')
        if path == API + 'docs/spec':
            raise self.spec_error
        if path == API + 'runs':
            return {'resources': [self.run, dict(self.run, uuid='unfinished', endTime=None),
                                  dict(self.run, uuid='other-robot', robotSerial='other')], 'total': 3}
        if path == API + 'runs/my-run':
            return self.run
        if path == API + 'run_events':
            assert params['runUuid'] == 'my-run'
            return {'resources': [self.event], 'total': 1}
        if path == API + 'run_captures':
            assert params['runEventUuid'] == 'event'
            return {'resources': self.captures, 'total': len(self.captures)}
        raise AssertionError(path)

    def get_bytes(self, path, params=None, limit=None):
        self.calls.append((path, params))
        if path == API + 'api_token/authenticate':
            return b''
        if path == '/vault/numerical':
            return b'{"number":1}'
        assert path.startswith('/vault/')
        return PNG


class RunProbeTests(unittest.TestCase):
    def test_never_auto_select_across_fleet(self):
        c = MemoryOrbit()
        r = {}
        probe(c, r, arguments([]))
        self.assertEqual([x['uuid'] for x in r['recent_completed_missions']], ['my-run', 'other-robot'])
        self.assertFalse(any('/vault/' in key for key, _ in c.calls))
        self.assertEqual(r['contract']['spec_http'], 404)

    def test_selected_relationship_and_hash_not_url(self):
        c, r = MemoryOrbit(), {}
        probe(c, r, arguments(['--run-uuid', 'my-run', '--robot-serial', 'chosen']))
        self.assertTrue(r['image_read_verified'])
        self.assertEqual(r['coverage']['captures'], 4)
        self.assertEqual(r['coverage']['payloads_downloaded'], 3)
        self.assertEqual(r['coverage']['images'], 2)
        self.assertEqual(r['coverage']['inspection_image_candidates'], 1)
        self.assertEqual(r['captures'][0]['sha256'], sha(PNG))
        self.assertNotIn('never-emit', json.dumps(r))
        native = r['derived_channel_evidence']
        self.assertEqual(native['by_run_event_uuid']['event'][DERIVED_CHANNELS[0]], ['derived-data'])
        self.assertEqual(native['native_ui_rendering'], 'unverified')
        c.captures = c.captures[:1]
        r = {}
        probe(c, r, arguments(['--run-uuid', 'my-run']))
        self.assertEqual(r['derived_channel_evidence']['status'], 'not_observed')

    def test_no_false_success_on_wrong_robot_event_capture_or_truncation(self):
        for code, mutate in [('wrong robot', lambda c: c.run.update(robotSerial='other')),
                             ('wrong event parent', lambda c: c.event.update(runUuid='another')),
                             ('wrong capture parent', lambda c: c.captures[0].update(runEventUuid='another')),
                             ('unfinished', lambda c: c.run.update(endTime=None)),
                             ('wrong selected uuid', lambda c: c.run.update(uuid='another')),
                             ('embedded not present', lambda c: c.event.update(dataCaptures=[{'uuid': 'another'}])),
                             ('duplicate record', lambda c: c.captures.append(c.captures[0]))]:
            with self.subTest(code=code):
                c = MemoryOrbit()
                mutate(c)
                with self.assertRaises(OrbitContractError):
                    probe(c, {}, arguments(['--run-uuid', 'my-run', '--robot-serial', 'chosen']))
        with self.assertRaisesRegex(OrbitContractError, 'truncated'):
            c = MemoryOrbit()
            c.get_json = lambda *args: {'resources': [], 'total': 5}
            linked_rows(c, 'run_events', 'runUuid', 'my-run')

    def test_no_image_no_pass_even_if_metadata_and_derived_photos_exist(self):
        c, r = MemoryOrbit(), {}
        c.captures[0].pop('dataUrl')
        with self.assertRaisesRegex(OrbitContractError, 'no eligible'):
            probe(c, r, arguments(['--run-uuid', 'my-run']))
        self.assertEqual(r['coverage']['inspection_image_candidates'], 0)
        self.assertTrue(r['token_authenticated'])

    def test_refuses_broken_images_and_unknown_contract(self):
        with self.assertRaises(OrbitContractError):
            image_kind(PNG[:-5])
        with self.assertRaises(OrbitContractError):
            image_kind(b'\xff\xd8\xff' + b'x'*20)
        c = MemoryOrbit()
        c.get_json = lambda *args: {'paths': {'/different': {'get': {'summary': 'something'}}}}
        with self.assertRaisesRegex(OrbitContractError, 'lacks the documented GET'):
            check_schema(c, {}, None)

    def test_machine_never_passes_token_via_cli_or_leaves_named_tempfile(self):
        with patch('sys.stdin.isatty', return_value=True), patch('getpass.getpass', return_value='probe-secret'):
            client = make_client({'url': 'https://example.test'})
            self.assertEqual(client.token, 'probe-secret')
            self.assertFalse(Path(client.config['token_file']).exists())

    def test_replay_only_approved_jobs_and_independent_of_live_database(self):
        c, r = MemoryOrbit(), {}
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ, {'MISSION_SPOOL': t+'/live'}):
            opts = ['--run-uuid', 'my-run', '--import-spool', t+'/imports']
            with self.assertRaisesRegex(ValueError, 'outside the live'):
                isolated_store(t+'/live', c.url, 'my-run')
            probe(c, r, arguments(opts))
            store = Store(r['replay_spool'])
            self.assertEqual(store.jobs(), [])
            self.assertEqual(len(list((store.root/'unbound').glob('*'))), 1)
            self.assertFalse((Path(t)/'live').exists())
            mapping = Path(t)/'bindings.json'
            mapping.write_text(json.dumps({'bindings': [
                {'approved': True, 'approved_by': 'operator', 'orbit_action_uuid': 'dial-a',
                 'channel': 'PTZ color', 'element_id': 'commissioned-dial'}]}))
            for _ in range(2):
                r = {}
                probe(c, r, arguments(opts + ['--bindings', str(mapping)]))
                self.assertEqual(r['coverage']['replay_jobs'], 1)
            job = store.jobs()[0]
            self.assertEqual(len(store.jobs()), 1)
            self.assertEqual(job['mode'], 'replay')
            self.assertEqual(job['metadata']['orbit_run_event_uuid'], 'event')
            self.assertEqual(job['metadata']['orbit_action_uuid'], 'dial-a')
            self.assertEqual(job['metadata']['orbit_capture_uuid'], 'photo')
            self.assertEqual(job['metadata']['provenance'], 'orbit_history_replay')
            self.assertEqual(job['metadata']['element_id'], 'commissioned-dial')
            self.assertFalse(any('dataUrl' in m for m in job['metadata']))

    def test_legacy_spec_runtime_fallback_does_not_hide_authorization_failure(self):
        c = MemoryOrbit()
        c.spec_error = OrbitHTTPError(401)
        with self.assertRaises(OrbitHTTPError):
            probe(c, {}, arguments([]))


@unittest.skipUnless(shutil.which('openssl'), 'local TLS test needs openssl')
class TlsProbeTests(unittest.TestCase):
    def test_real_tls_auth_list_image_permission_and_separate_certificate_failure(self):
        memory = MemoryOrbit()

        class Handler(BaseHTTPRequestHandler):
            def handle(self):
                # The certificate-only handshake intentionally closes without an HTTP request.
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    pass

            def log_message(self, *args):
                pass

            def do_GET(self):
                path, query = urlsplit(self.path).path, parse_qs(urlsplit(self.path).query)
                auth = self.headers.get('Authorization')
                if auth not in ('Bearer correct', 'Bearer limited'):
                    self.send_error(401)
                    return
                if auth == 'Bearer limited' and path == '/vault/photo':
                    self.send_error(403)
                    return
                try:
                    if path.startswith('/vault/'):
                        content = memory.get_bytes(self.path)
                    elif path == API + 'api_token/authenticate':
                        content = b''
                    else:
                        content = json.dumps(memory.get_json(path, {k:v[0] for k,v in query.items()})).encode()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                except OrbitHTTPError as e:
                    self.send_error(e.status)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cert, key, token = (p/'cert.pem', p/'key.pem', p/'token')
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                            '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
                            '-keyout', str(key), '-out', str(cert)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with HTTPServer(('127.0.0.1', 0), Handler) as server:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(cert, key)
                server.socket = context.wrap_socket(server.socket, server_side=True)
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    args = ['--url', 'https://localhost:%d' % server.server_port,
                            '--ca-file', str(cert), '--token-file', str(token)]
                    for case, expected in [('wrong', (401, 'authenticate')), ('limited', (403, 'image_download')),
                                           ('correct', (None, 'selected_run_image_access_verified'))]:
                        token.write_text(case)
                        token.chmod(0o600)
                        out = io.StringIO()
                        with contextlib.redirect_stdout(out):
                            code = main(args + ['--run-uuid', 'my-run'])
                        r = json.loads(out.getvalue())
                        self.assertEqual((r.get('http_status'), r['stage']), expected)
                        self.assertTrue(r['verified_tls'])
                        self.assertEqual(code == 0, case == 'correct')
                        self.assertNotIn('Bearer', out.getvalue())
                        self.assertNotIn('never-emit-this', out.getvalue())
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertNotEqual(main(args[:2] + ['--tls-only']), 0)
                    r = json.loads(out.getvalue())
                    self.assertTrue(r['tcp_connected'])
                    self.assertFalse(r['verified_tls'])
                    self.assertFalse(r['token_authenticated'])
                    self.assertEqual(r['stage'], 'tls_verify')
                finally:
                    server.shutdown()
                    thread.join(3)


if __name__ == '__main__':
    unittest.main()
