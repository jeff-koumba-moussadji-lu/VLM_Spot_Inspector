"""Offline preparation ordering and halt recovery; no hardware readiness claims."""
import importlib.util
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mission_inspection import pilot_reconcile
from mission_inspection.store import Store
from mission_inspection.util import atomic_json, lock, read_json


ROOT = Path(__file__).resolve().parents[1]


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verifier = load_script('pilot_test_verifier', 'VERIFY_PACKAGE.py')
with patch.dict(sys.modules, {'VERIFY_PACKAGE': verifier}):
    preparation = load_script('pilot_test_preparation', 'prepare_pilot.py')


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / 'existing'
        self.source = self.root / 'engine'
        self.spool = self.root / 'spool'
        self.config = self.target / 'config/local.json'
        atomic_json(self.config, {'source': 'daq', 'robot': '192.168.50.3', 'epoch': 'existing-epoch',
            'legacy_root': str(self.source), 'operator_custom': {'keep': True}})
        self.original_config = self.config.read_bytes()
        self.args = SimpleNamespace(target=str(self.target), data=str(self.spool), fresh=False, resume_work=None)
        self.patches = [patch.object(preparation.platform, 'system', return_value='Linux'),
            patch.object(preparation.platform, 'machine', return_value='aarch64'),
            patch.object(preparation.os, 'geteuid', return_value=1000),
            patch.object(preparation, 'verify'), patch.object(preparation, 'invoke'),
            patch.object(preparation.subprocess, 'run', return_value=SimpleNamespace(returncode=3))]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.invoke, self.check = self.mocks[-2:]

    def stages(self):
        return [Path(call.args[0][1]).name for call in self.invoke.call_args_list]

    def test_first_prepare_orders_checks_build_selection_and_arming_without_config_rewrite(self):
        preparation.prepare(self.args)
        self.assertEqual(self.stages(), ['STOP.sh', 'STOP_MODEL.sh', 'INSTALL_ON_COREIO.py', 'CHECK_SDK.sh',
            'BUILD_RUNTIME.sh', 'SELECT_RUNTIME.py', 'INSTALL_UNATTENDED.sh'])
        for call in self.invoke.call_args_list:
            self.assertEqual(call.kwargs['env']['MISSION_SPOOL'], str(self.spool))
        self.assertIn('--check-installed', self.check.call_args.args[0])
        self.assertEqual(self.config.read_bytes(), self.original_config)

    def test_prepared_installation_reuses_runtime_without_rebuilding(self):
        self.check.return_value.returncode = 0
        atomic_json(self.target / 'config/model_runtime.json', {'image_id': 'selected'})
        preparation.prepare(self.args)
        self.assertNotIn('BUILD_RUNTIME.sh', self.stages())
        self.assertNotIn('SELECT_RUNTIME.py', self.stages())
        self.assertEqual(self.stages()[-1:], ['INSTALL_UNATTENDED.sh'])
        self.assertEqual(self.config.read_bytes(), self.original_config)

    def test_explicit_fresh_or_resume_is_not_ignored_for_prepared_installation(self):
        self.check.return_value.returncode = 0
        atomic_json(self.target / 'config/model_runtime.json', {'image_id': 'selected'})
        for flag in ('fresh', 'resume_work'):
            with self.subTest(flag=flag):
                self.invoke.reset_mock()
                self.args.fresh = flag == 'fresh'
                self.args.resume_work = str(self.root / 'build-work') if flag == 'resume_work' else None
                preparation.prepare(self.args)
                command = next(call.args[0] for call in self.invoke.call_args_list
                               if Path(call.args[0][1]).name == 'BUILD_RUNTIME.sh')
                self.assertIn('--fresh' if flag == 'fresh' else '--resume-work', command)
        self.assertEqual(self.config.read_bytes(), self.original_config)

    def test_build_failure_never_selects_or_starts_services_and_preserves_config(self):
        def invoke(command, **kwargs):
            if Path(command[1]).name == 'BUILD_RUNTIME.sh':
                raise subprocess.CalledProcessError(1, command)
        self.invoke.side_effect = invoke
        with self.assertRaises(subprocess.CalledProcessError):
            preparation.prepare(self.args)
        self.assertEqual(self.stages(), ['STOP.sh', 'STOP_MODEL.sh', 'INSTALL_ON_COREIO.py', 'CHECK_SDK.sh', 'BUILD_RUNTIME.sh'])
        self.assertEqual(self.config.read_bytes(), self.original_config)

    def test_installation_conflict_stops_before_expensive_build(self):
        def invoke(command, **kwargs):
            if Path(command[1]).name == 'INSTALL_ON_COREIO.py':
                raise subprocess.CalledProcessError(1, command)
        self.invoke.side_effect = invoke
        with self.assertRaises(subprocess.CalledProcessError):
            preparation.prepare(self.args)
        self.assertEqual(self.stages(), ['STOP.sh', 'STOP_MODEL.sh', 'INSTALL_ON_COREIO.py'])
        self.assertEqual(self.config.read_bytes(), self.original_config)

    def test_unrecognized_installation_and_nuc_stop_before_build(self):
        self.check.return_value.returncode = 2
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            preparation.prepare(self.args)
        self.assertNotIn('BUILD_RUNTIME.sh', self.stages())
        self.invoke.reset_mock()
        self.mocks[1].return_value = 'x86_64'
        with self.assertRaisesRegex(RuntimeError, 'not on the NUC'):
            preparation.prepare(self.args)
        self.invoke.assert_not_called()


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.source = self.root / 'engine'
        atomic_json(self.source / 'config/runtime.json', {'existing_vlm': {'url': 'http://127.0.0.1:8080/v1'}})
        self.config = self.root / 'local.json'
        atomic_json(self.config, {'source': 'daq', 'robot': '192.168.50.3', 'epoch': 'retained',
            'legacy_root': str(self.source), 'reader': 'legacy', 'publish_daq': False,
            'operator_custom': 'keep'})
        self.original = self.config.read_bytes()
        self.halt = {'reason': 'Uncertain old request', 'server_cancellation_confirmed': False}
        self.store.set('worker_halt', self.halt)

    def image(self, key, state='queued'):
        ident, _ = self.store.enqueue(key, b'\xff\xd8\xff\xd9', {'action_name': 'Original inspection'}, 'replay')
        if state != 'queued':
            with self.store.connection() as db:
                db.execute('UPDATE jobs SET state=? WHERE id=?', (state, ident))
        return ident

    def test_no_saved_halt_never_requests_inference(self):
        self.store.set('worker_halt', None)
        with patch.object(pilot_reconcile, 'run_trial') as trial, patch.object(pilot_reconcile, 'require_ready') as ready:
            pilot_reconcile.reconcile(self.store, self.config)
        trial.assert_not_called()
        ready.assert_not_called()
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_queued_image_uses_guarded_trial_with_normalized_temporary_config(self):
        queued, failed = self.image('queued'), self.image('failed', 'blocked')
        seen = []
        def trial(store, path):
            seen.append(path)
            cfg = read_json(path)
            self.assertEqual(cfg['reader'], 'auto')
            self.assertTrue(cfg['publish_daq'])
            self.assertEqual(cfg['operator_custom'], 'keep')
            self.assertEqual(store.get('worker_halt'), self.halt)
        with patch.object(pilot_reconcile, 'run_trial', side_effect=trial), \
                patch.object(pilot_reconcile, 'require_ready') as ready:
            pilot_reconcile.reconcile(self.store, self.config)
        ready.assert_not_called()  # run_trial owns all actual readiness/reset checks.
        self.assertEqual(self.store.job(queued)['state'], 'queued')
        self.assertEqual(self.store.job(failed)['state'], 'blocked')
        self.assertFalse(seen[0].exists())
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_empty_queue_requires_current_model_proof_before_clearing_halt(self):
        failed = self.image('failed', 'error')
        with patch.object(pilot_reconcile, 'require_ready', side_effect=RuntimeError('not owned or idle')), \
                patch.object(pilot_reconcile, 'run_trial') as trial:
            with self.assertRaisesRegex(RuntimeError, 'not owned'):
                pilot_reconcile.reconcile(self.store, self.config)
        self.assertEqual(self.store.get('worker_halt'), self.halt)
        self.assertEqual(self.store.job(failed)['state'], 'error')
        trial.assert_not_called()

    def test_empty_queue_reconciliation_preserves_errors_and_records_no_image_qualification(self):
        failed = self.image('failed', 'error')
        interrupted = self.image('interrupted', 'processing')
        with patch.object(pilot_reconcile, 'require_ready', return_value='current-model-run') as ready, \
                patch.object(pilot_reconcile, 'run_trial') as trial:
            pilot_reconcile.reconcile(self.store, self.config)
        ready.assert_called_once_with(self.store, 'http://127.0.0.1:8080/v1')
        trial.assert_not_called()
        self.assertIsNone(self.store.get('worker_halt'))
        self.assertEqual(self.store.job(failed)['state'], 'error')
        self.assertEqual(self.store.job(interrupted)['state'], 'blocked')
        self.assertEqual(self.store.job(failed)['attempts'], 0)
        with self.store.connection() as db:
            event = db.execute("SELECT detail FROM events WHERE kind='pilot_empty_queue_reconciled'").fetchone()
        detail = json.loads(event['detail'])
        self.assertEqual(detail['previous_halt'], self.halt)
        self.assertEqual(detail['model_run_id'], 'current-model-run')
        self.assertFalse(detail['image_inference_qualified'])
        self.assertFalse(detail['failed_images_retried'])
        self.assertEqual(detail['interrupted_jobs_preserved_as_blocked'], 1)
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_active_worker_lock_preserves_halt_before_readiness_or_reset(self):
        with lock(self.store.root / 'worker.lock'), patch.object(pilot_reconcile, 'require_ready') as ready:
            with self.assertRaisesRegex(RuntimeError, 'holds this lock'):
                pilot_reconcile.reconcile(self.store, self.config)
        ready.assert_not_called()
        self.assertEqual(self.store.get('worker_halt'), self.halt)


class PackageGateTests(unittest.TestCase):
    def test_selection_checks_fresh_pilot_manifest_not_old_runtime_patch_hash(self):
        selector = load_script('pilot_test_runtime_selector', 'runtime/SELECT_RUNTIME.py')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kit, target = root / 'kit', root / 'installed'
            runtime = kit / 'runtime'
            runtime.mkdir(parents=True)
            relative = 'mission_inspection/model_service.py'
            source = target / relative
            source.parent.mkdir(parents=True)
            source.write_text('CURRENT_PILOT = True\n')
            expected = hashlib.sha256(source.read_bytes()).hexdigest()
            atomic_json(kit / 'PILOT_MANIFEST.json', {'files': {relative: {'after': expected}}})
            atomic_json(runtime / 'manifest.json', {'files': {relative: {'after': 'old-runtime-only-hash'}}})
            module = SimpleNamespace(__file__=str(source))
            with patch.object(selector, 'ROOT', runtime), patch.object(sys, 'path', list(sys.path)), \
                    patch.object(selector.importlib, 'import_module', return_value=module) as importer:
                self.assertIs(selector.load_model(target), module)
                importer.assert_called_once_with('mission_inspection.model_service')
                source.write_text('UNRECOGNIZED_CHANGE = True\n')
                with self.assertRaisesRegex(ValueError, 'Install this package'):
                    selector.load_model(target)
                self.assertEqual(importer.call_count, 1)

    def test_package_hash_and_path_checks_reject_tampering_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / 'prepare.py'
            payload.write_text('print("fixture")\n')
            atomic_json(root / 'PACKAGE_FILES.json', {'schema': 'project-gauge-ai/package/1',
                'files': {'prepare.py': hashlib.sha256(payload.read_bytes()).hexdigest()}})
            verifier.verify(root)
            payload.write_text('print("modified")\n')
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                verifier.verify(root)
            atomic_json(root / 'PACKAGE_FILES.json', {'schema': 'project-gauge-ai/package/1',
                'files': {'../outside.py': '0' * 64}})
            with self.assertRaisesRegex(ValueError, 'Invalid package file'):
                verifier.verify(root)


if __name__ == '__main__':
    unittest.main()
