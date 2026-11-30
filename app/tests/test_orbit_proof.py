"""Portable evidence verification tests; no live Orbit or model is used."""
import copy
import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile

from mission_inspection.orbit_proof import SCHEMA, export_bundle, main, open_bundle, selected_snapshot
from mission_inspection.orbit_verify import verify_delivery
from mission_inspection.util import encode, sha
import test_orbit_verify as fixture


@unittest.skipUnless(fixture.HAS_SDK, 'Real publisher protobufs required')
class PortableProofTests(unittest.TestCase):
    setUp = fixture.OrbitDeliveryTests.setUp
    tearDown = fixture.OrbitDeliveryTests.tearDown

    def bundle(self):
        path = self.store.root / 'proof.zip'
        export_bundle(self.store.root, path, [self.job['id']])
        return path

    def rewrite(self, path, change):
        with zipfile.ZipFile(path) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        change(files)
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(name, data)

    def test_export_excludes_secrets_and_queue_and_preserves_live_state(self):
        self.store.set('robot_password', 'DO-NOT-EXPORT-THIS-SECRET')
        (self.store.root / 'config').mkdir()
        (self.store.root / 'config/token').write_text('DO-NOT-EXPORT-THIS-SECRET')
        before = self.store.job(self.job['id'])
        path = self.bundle()
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            self.assertFalse(any('queue.sqlite3' in name or 'config' in name for name in names))
            self.assertFalse(any(b'DO-NOT-EXPORT-THIS-SECRET' in archive.read(name) for name in names))
        self.assertEqual(before, self.store.job(self.job['id']))
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_bundle_verifies_exact_artifacts_without_mutating_live_queue(self):
        path = self.bundle()
        with open_bundle(path) as (store, digest):
            report = verify_delivery(self.orbit, store, 'run-1', [self.job['id']])
            self.assertTrue(report['orbit_api_delivery_verified'])
            self.assertEqual(digest, sha(path.read_bytes()))
            self.assertTrue(store.verifications)
            self.assertEqual(report['native_ui_rendering'], 'unverified')
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))

    def test_missing_or_unconfirmed_publication_cannot_be_exported(self):
        self.receipt['artifacts']['metadata']['state'] = 'uncertain'
        self.store.set('daq_publish:' + self.job['id'], self.receipt)
        with self.assertRaises(ValueError):
            self.bundle()
        self.assertFalse((self.store.root / 'proof.zip').exists())

    def test_selection_requires_exact_group_and_robot(self):
        self.assertEqual(len(selected_snapshot(self.store.root, group='run_20261105', robot_serial='serial-1').jobs()), 1)
        with self.assertRaises(ValueError):
            selected_snapshot(self.store.root, group='run_20261105')
        with self.assertRaises(ValueError):
            selected_snapshot(self.store.root, group='run_20261105', robot_serial='different')

    def test_changed_bundle_bytes_are_rejected(self):
        path = self.bundle()
        self.rewrite(path, lambda files: files.update({'images/' + self.job['id'] + '.image': b'changed'}))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            with open_bundle(path):
                pass

    def test_path_traversal_is_rejected_before_extraction(self):
        path = self.bundle()
        self.rewrite(path, lambda files: files.update({'../outside': b'no'}))
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            with open_bundle(path):
                pass
        self.assertFalse((self.store.root.parent / 'outside').exists())

    def test_unrelated_file_is_rejected_even_if_manifest_hash_is_correct(self):
        path = self.bundle()
        def edit(files):
            files['credentials.json'] = b'{}'
            manifest = json.loads(files['manifest.json'])
            manifest['files']['credentials.json'] = {'bytes': 2, 'sha256': sha(b'{}')}
            files['manifest.json'] = encode(manifest).encode()
        self.rewrite(path, edit)
        with self.assertRaisesRegex(ValueError, 'unrelated'):
            with open_bundle(path):
                pass

    def test_changed_attempt_cannot_reuse_an_older_snapshot(self):
        path = self.bundle()
        def edit(files):
            ledger = json.loads(files['ledger.json'])
            ledger['jobs'][0]['attempts'] = 2
            files['ledger.json'] = encode(ledger).encode()
            manifest = json.loads(files['manifest.json'])
            manifest['files']['ledger.json'] = {'bytes': len(files['ledger.json']), 'sha256': sha(files['ledger.json'])}
            files['manifest.json'] = encode(manifest).encode()
        self.rewrite(path, edit)
        with self.assertRaises((ValueError, OSError)):
            with open_bundle(path):
                pass

    def test_existing_bundle_and_report_are_preserved(self):
        path = self.bundle()
        original = path.read_bytes()
        with self.assertRaises(ValueError):
            export_bundle(self.store.root, path, [self.job['id']])
        self.assertEqual(original, path.read_bytes())
        report = self.store.root / 'existing.json'
        report.write_bytes(b'old report')
        self.assertEqual(main(['verify', '--bundle', str(path), '--run-uuid', 'run-1',
                               '--url', 'https://orbit.example', '--report', str(report)]), 2)
        self.assertEqual(report.read_bytes(), b'old report')

    def test_workstation_cli_writes_separate_get_only_report(self):
        path = self.bundle()
        report = self.store.root / 'workstation-report.json'
        self.orbit.bodies['/api/v0/api_token/authenticate'] = b'{}'
        with patch('mission_inspection.orbit_proof.transport'), \
                patch('mission_inspection.orbit_proof.make_client', return_value=self.orbit), \
                patch('mission_inspection.orbit_proof.check_schema'), contextlib.redirect_stdout(io.StringIO()):
            result = main(['verify', '--bundle', str(path), '--url', 'https://orbit.example',
                           '--run-uuid', 'run-1', '--report', str(report)])
        self.assertEqual(result, 0)
        proof = json.loads(report.read_text())
        self.assertTrue(proof['orbit_api_delivery_verified'])
        self.assertEqual(proof['live_queue_mutations'], 0)
        self.assertEqual(proof['orbit_writes'], 0)
        self.assertEqual(proof['native_ui_rendering'], 'unverified')
        self.assertIsNone(self.store.get('orbit_delivery:' + self.job['id']))
        self.assertEqual({row[0] for row in self.orbit.calls}, {'GET'})


if __name__ == '__main__':
    unittest.main()
