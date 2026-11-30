import io
import datetime
import os
import ssl
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mission_inspection import pilot
from mission_inspection.store import Store
from mission_inspection.util import atomic_json


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.config_path = self.root / 'config/local.json'
        self.cfg = {'source': 'daq', 'robot': '192.168.50.3', 'epoch': 'preserved',
                    'legacy_root': str(self.root / 'reader'), 'timeout': 240, 'interval': 5,
                    'publish_daq': False, 'reader': 'legacy', 'orbit_observer': True}
        atomic_json(self.config_path, self.cfg)
        atomic_json(self.root / 'reader/config/runtime.json', {})
        self.orbit_path = self.root / 'config/orbit.json'
        self.token_path = self.root / 'config/orbit-token'
        self.token_path.write_text('fixture-private-token')
        self.token_path.chmod(0o600)
        atomic_json(self.orbit_path, {'url': 'https://orbit', 'token_file': str(self.token_path)})

    def configure(self, **updates):
        value = dict(self.cfg, **updates)
        atomic_json(self.config_path, value)
        return pilot.configuration(self.config_path)

    def model_records(self, **updates):
        atomic_json(self.store.root / 'model/background.json', {'background_id': 'a' * 32})
        model = {'state': 'ready', 'run_id': 'model-run', 'runtime_profile_verified': True,
                 'gpu_layer_offload_verified': True, 'actual_slot_count': 1,
                 'attention_evidence': {'verified': True, 'requested_mode': 'auto'},
                 'image_id': 'sha256:' + 'a' * 64}
        model.update(updates)
        atomic_json(self.store.root / 'model/state.json', model)
        return model

    def services(self, now, observer=True):
        # A path stub keeps this module test independent from service registry additions.
        for name in (pilot.ALL_SERVICE_NAMES if observer else pilot.SERVICE_NAMES):
            atomic_json(self.store.root / ('service-' + name + '.json'), {'service_id': name, 'pid': 123, 'start_ticks': 1})
            state = {'service_id': name, 'last_poll': now, 'first_poll': now,
                     'connected': True, 'state': 'idle'}
            if name == 'orbit-monitor':
                cfg = pilot.orbit_configuration(self.orbit_path)
                state.update(origin=cfg['url'], config_fingerprint=pilot.orbit_fingerprint(cfg))
            self.store.set(name + '_status', state)

    def record_path(self, store, name):
        return store.root / ('service-' + name + '.json')

    def test_existing_config_not_rewritten_and_live_publish_enabled(self):
        before = self.config_path.read_bytes()
        cfg = pilot.configuration(self.config_path)
        self.assertTrue(cfg['publish_daq'])
        self.assertTrue(cfg['discover_daq_files'])
        self.assertEqual(cfg['reader'], 'auto')
        self.assertEqual(cfg['epoch'], 'preserved')
        self.assertEqual(before, self.config_path.read_bytes())
        self.assertEqual(cfg['orbit_config'], str(self.root / 'config/orbit.json'))

    def test_orbit_history_route_and_unbounded_deadlines_rejected(self):
        with self.assertRaisesRegex(ValueError, 'source=daq'):
            self.configure(source='orbit')
        for value in (0, 241, float('inf'), True):
            if value == float('inf'):
                continue  # atomic_json intentionally rejects nonfinite config first.
            with self.assertRaisesRegex(ValueError, 'timeout'):
                self.configure(timeout=value)

    def test_remote_or_wrong_port_model_rejected(self):
        for url in ('https://127.0.0.1:8080/v1', 'http://remote:8080/v1', 'http://127.0.0.1:8081/v1',
                    'http://user:password@127.0.0.1:8080/v1', 'http://127.0.0.1:8080/v1?token=secret'):
            with self.assertRaises(ValueError):
                pilot.model_url(url)

    def test_halt_prevents_any_model_or_service_launch_and_is_preserved(self):
        halt = {'reason': 'timeout', 'server_cancellation_confirmed': False}
        self.store.set('worker_halt', halt)
        with patch.object(pilot, 'sdk_check') as sdk, patch.object(pilot.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Persistent worker halt'):
                pilot.start(self.store, self.config_path)
        sdk.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.store.get('worker_halt'), halt)

    def test_stale_model_keeper_cannot_pass_stored_ready_state(self):
        self.model_records()
        with patch.object(pilot.model_background, 'readiness', return_value=False), patch.object(pilot, '_model_http') as http:
            with self.assertRaisesRegex(RuntimeError, 'stale'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1')
        http.assert_not_called()

    def test_gpu_profile_without_observed_vision_attention_rejected(self):
        self.model_records(attention_evidence={'verified': False, 'requested_mode': 'auto'})
        with patch.object(pilot.model_background, 'readiness', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'CUDA vision-attention'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1')

    def test_model_requires_matching_selected_immutable_image(self):
        self.model_records()
        selection = self.root / 'selected.json'
        atomic_json(selection, {'schema': 'project-gauge-ai/model-runtime/1', 'image_id': 'sha256:' + 'b' * 64})
        with patch.object(pilot.model_background, 'readiness', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'differs'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', selection_path=selection)

    def test_busy_slot_is_healthy_for_running_worker_but_not_new_arm(self):
        self.model_records()
        reply = ({'status': 'ok'}, [{'n_ctx': 2048, 'is_processing': True}])
        with patch.object(pilot.model_background, 'readiness', return_value=True), patch.object(pilot, '_model_http', return_value=reply):
            check = pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', selection_path=self.root / 'none')
            self.assertTrue(check['slot_processing'])
            with self.assertRaisesRegex(RuntimeError, 'processing'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', require_idle=True, selection_path=self.root / 'none')

    def test_changed_model_ownership_during_http_fails(self):
        self.model_records()
        reply = ({'status': 'ok'}, [{'n_ctx': 2048, 'is_processing': False}])
        with patch.object(pilot.model_background, 'readiness', side_effect=[True, False]), patch.object(pilot, '_model_http', return_value=reply):
            with self.assertRaisesRegex(RuntimeError, 'ownership changed'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', selection_path=self.root / 'none')

    def test_foreground_model_uses_trusted_state_root_and_fresh_owner(self):
        from mission_inspection import model_service
        trusted_root = self.root / 'trusted-model'
        state = self.model_records(controller_kind='unattended_foreground')
        atomic_json(trusted_root / 'model/state.json', state)
        reply = ({'status': 'ok'}, [{'n_ctx': 2048, 'is_processing': False}])
        with patch.object(model_service, 'foreground_readiness', return_value=True) as ready, \
                patch.object(pilot.model_background, 'readiness') as legacy, \
                patch.object(pilot, '_model_http', return_value=reply):
            result = pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', require_idle=True,
                                        selection_path=self.root / 'none', model_data=trusted_root)
        self.assertTrue(result['ready'])
        self.assertEqual(ready.call_count, 2)
        ready.assert_called_with(trusted_root, require_idle=True)
        legacy.assert_not_called()

    def test_stale_foreground_model_does_not_fall_back_to_old_keeper(self):
        from mission_inspection import model_service
        self.model_records(controller_kind='unattended_foreground')
        with patch.object(model_service, 'foreground_readiness', return_value=False), \
                patch.object(pilot.model_background, 'readiness', return_value=True) as legacy, \
                patch.object(pilot, '_model_http') as http:
            with self.assertRaisesRegex(RuntimeError, 'stale'):
                pilot.model_status(self.store, 'http://127.0.0.1:8080/v1', selection_path=self.root / 'none')
        legacy.assert_not_called()
        http.assert_not_called()

    def test_orbit_insecure_url_public_token_and_invalid_ca_rejected(self):
        path = self.root / 'config/orbit.json'
        token = self.root / 'config/token'
        token.write_text('private-token')
        os.chmod(token, 0o600)
        atomic_json(path, {'url': 'http://orbit', 'token_file': 'token'})
        with self.assertRaises(ValueError):
            pilot.orbit_configuration(path)
        atomic_json(path, {'url': 'https://orbit', 'token_file': 'token'})
        os.chmod(token, 0o644)
        with self.assertRaisesRegex(ValueError, '600'):
            pilot.orbit_configuration(path)
        os.chmod(token, 0o600)
        bad_ca = self.root / 'config/bad.pem'
        bad_ca.write_text('not a certificate')
        atomic_json(path, {'url': 'https://orbit', 'token_file': 'token', 'ca_file': 'bad.pem'})
        with self.assertRaises(ssl.SSLError):
            pilot.orbit_configuration(path)

    def test_new_orbit_token_never_saved_after_failed_authenticated_read(self):
        destination = self.root / 'new/orbit.json'
        with patch.object(pilot.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', side_effect=['https://orbit', '']), \
                patch.object(pilot.getpass, 'getpass', return_value='secret-token'), \
                patch.object(pilot, 'transport'), patch.object(pilot, 'check_orbit', side_effect=RuntimeError('auth denied')):
            with self.assertRaisesRegex(RuntimeError, 'auth denied'):
                pilot.configure_orbit(destination)
        self.assertFalse(destination.parent.exists())

    def test_new_orbit_token_mode600_only_after_successful_read(self):
        destination = self.root / 'new/orbit.json'
        with patch.object(pilot.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', side_effect=['https://orbit', '']), \
                patch.object(pilot.getpass, 'getpass', return_value='secret-token'), \
                patch.object(pilot, 'transport'), patch.object(pilot, 'check_orbit', return_value={'stage': 'run_list_read'}), redirect_stdout(io.StringIO()):
            pilot.configure_orbit(destination)
        cfg = pilot.orbit_configuration(destination)
        self.assertEqual(Path(cfg['token_file']).stat().st_mode & 0o777, 0o600)
        self.assertNotIn('secret-token', destination.read_text())

    def test_mismatched_service_and_stale_heartbeat_never_armed(self):
        now = time.time()
        self.services(now)
        self.store.set('pilot_session', {'session_id': 'session', 'armed_at': now, 'started_at': now})
        self.store.set('collector_status', {'service_id': 'previous-run', 'connected': True, 'last_poll': now, 'first_poll': now})
        self.store.set('publisher_status', {'service_id': 'publisher', 'connected': True, 'last_poll': now - 90, 'first_poll': now - 90})
        with patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot, 'model_status', return_value={'ready': True}):
            report = pilot.status(self.store, pilot.configuration(self.config_path), now=now)
        self.assertFalse(report['armed_for_capture'])
        self.assertFalse(report['acquisition_alive'])
        self.assertFalse(report['services']['publisher']['ready'])
        self.assertIsNone(report['qualification']['accuracy'])

    def test_processing_worker_heartbeat_bounded_by_request_timeout(self):
        now = time.time()
        self.services(now)
        self.store.set('worker_status', {'service_id': 'worker', 'state': 'processing', 'last_poll': now - 200})
        with patch.object(pilot.services, 'service_record', side_effect=self.record_path), patch.object(pilot.services, 'owned_running', return_value=True):
            self.assertTrue(pilot._service_status(self.store, 'worker', now, 240)['ready'])
            self.assertFalse(pilot._service_status(self.store, 'worker', now + 60, 240)['ready'])
        self.store.set('worker_status', {'service_id': 'worker', 'state': 'paused', 'last_poll': now})
        with patch.object(pilot.services, 'service_record', side_effect=self.record_path), patch.object(pilot.services, 'owned_running', return_value=True):
            self.assertFalse(pilot._service_status(self.store, 'worker', now, 240)['ready'])

    def test_robot_storage_is_not_orbit_proof_or_accuracy(self):
        job, _ = self.store.enqueue('capture', b'\x89PNG\r\n\x1a\n' + b'x', {}, mode='live')
        self.store.set('daq_publish:' + job, {'state': 'stored_on_robot', 'artifacts': {}})
        counts = pilot.delivery_counts(self.store)
        self.assertEqual(counts['stored_on_robot'], 1)
        self.assertEqual(counts['orbit_api_verified'], 0)
        self.assertEqual(counts['orbit_ui_verified'], 0)
        self.store.set('orbit_delivery:' + job, {'orbit_api_delivery_verified': True, 'native_ui_rendering': 'unverified',
            'job_id': job, 'attempt': 0, 'source_image_sha256': self.store.job(job)['image_sha256']})
        counts = pilot.delivery_counts(self.store)
        self.assertEqual(counts['orbit_api_verified'], 1)
        self.assertEqual(counts['orbit_ui_verified'], 0)

    def test_stop_processing_preserves_uncertain_inference_halt(self):
        self.store.set('worker_status', {'state': 'processing', 'job': 'image'})
        with patch.object(pilot.services, 'stop') as stop:
            pilot.stop(self.store)
        self.assertEqual(stop.call_count, 4)
        self.assertFalse(self.store.get('worker_halt')['server_cancellation_confirmed'])
        self.assertTrue(self.store.get('pilot_session')['stopped_at'])

    def test_capture_latency_uses_verified_capture_clock_not_queue_creation(self):
        now = time.time()
        timestamp = datetime.datetime.fromtimestamp(now - 400, datetime.timezone.utc).isoformat()
        self.store.enqueue('old-capture-new-queue', b'\x89PNG\r\n\x1a\n' + b'x',
                           {'timestamp': timestamp, 'timestamp_clock': 'local_utc'}, mode='live')
        self.store.enqueue('unknown-clock', b'\x89PNG\r\n\x1a\n' + b'x',
                           {'timestamp': timestamp, 'timestamp_clock': 'robot_unsynchronized'}, mode='live')
        result = pilot.pending_capture_age(self.store, now)
        self.assertTrue(result['pending_capture_to_result_budget_exceeded'])
        self.assertEqual(result['pending_capture_age_measured'], 1)
        self.assertEqual(result['pending_capture_age_unknown'], 1)
        self.assertAlmostEqual(result['oldest_pending_capture_age_seconds'], 400, places=0)
        self.assertLess(self.store.summary()['oldest_queued_age_seconds'], 5)

    def test_start_arms_only_after_current_service_checks_and_preserves_config(self):
        before = self.config_path.read_bytes()
        launched = []
        orbit_cfg = pilot.orbit_configuration(self.orbit_path)

        def launch(store, name, command, credentials=None):
            launched.append((name, command))
            record = {'service_id': name, 'pid': 123, 'start_ticks': 1}
            atomic_json(self.record_path(store, name), record)
            now = time.time()
            state = {'service_id': name, 'last_poll': now, 'first_poll': now,
                     'connected': True, 'state': 'idle'}
            if name == 'orbit-monitor':
                state.update(origin=orbit_cfg['url'], config_fingerprint=pilot.orbit_fingerprint(orbit_cfg))
            store.set(name + '_status', state)
            return record

        def existing_start(store, cfg):
            self.assertTrue(cfg['publish_daq'])
            self.assertTrue(cfg['discover_daq_files'])
            self.assertEqual(cfg['reader'], 'auto')
            self.assertFalse((store.get('pilot_session') or {}).get('armed_at'))
            for name in ('collector', 'publisher', 'worker'):
                launch(store, name, [])

        with patch.object(pilot, 'sdk_check'), \
                patch.object(pilot, 'check_orbit', return_value={'stage': 'run_list_read'}), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run'}), \
                patch.object(pilot.operations, 'start', side_effect=existing_start), \
                patch.object(pilot.services, 'launch_or_reuse', side_effect=launch), \
                patch.object(pilot.services, 'await_readiness'), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path), redirect_stdout(io.StringIO()):
            session = pilot.start(self.store, self.config_path, launch_model=False)
            report = pilot.status(self.store, pilot.configuration(self.config_path))
        self.assertTrue(session['armed_at'])
        self.assertTrue(report['armed_for_capture'])
        self.assertIsNone(report['qualification']['accuracy'])
        self.assertEqual(report['session_delivery']['orbit_api_verified'], 0)
        self.assertEqual(launched[-1][0], 'orbit-monitor')
        self.assertIn('--watch', launched[-1][1])
        self.assertEqual(before, self.config_path.read_bytes())
        self.assertTrue((self.store.root / 'pilot/session.json').is_file())

    def arm_existing(self):
        now = time.time()
        self.services(now)
        cfg = pilot.configuration(self.config_path)
        fingerprint = pilot.orbit_fingerprint(pilot.orbit_configuration(self.orbit_path))
        self.store.set('pilot_session', {'session_id': 'session', 'started_at': now, 'armed_at': now,
                                        'model_run_id': 'model-run',
                                        'config_fingerprint': pilot.configuration_fingerprint(cfg, fingerprint),
                                        'services': {name: name for name in pilot.SERVICE_NAMES}})
        self.store.set('worker_status', {'service_id': 'worker', 'state': 'processing', 'last_poll': now})
        return cfg

    def test_repeated_start_during_owned_inference_reuses_after_fresh_checks(self):
        self.arm_existing()
        with patch.object(pilot, 'sdk_check'), patch.object(pilot, 'check_orbit', return_value={}), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run', 'slot_processing': True}), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot.operations, 'start') as existing_start, \
                patch.object(pilot.services, 'launch_or_reuse') as launch, redirect_stdout(io.StringIO()):
            result = pilot.start(self.store, self.config_path, launch_model=False)
        self.assertEqual(result['session_id'], 'session')
        existing_start.assert_not_called()
        launch.assert_not_called()

    def test_same_path_orbit_token_rotation_invalidates_only_observer(self):
        cfg = self.arm_existing()
        self.token_path.write_text('rotated-private-token')
        with patch.object(pilot, 'sdk_check'), patch.object(pilot, 'check_orbit', return_value={}), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run', 'slot_processing': True}), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot.operations, 'start') as existing_start:
            report = pilot.status(self.store, cfg)
            self.assertTrue(report['armed_for_capture'])
            self.assertFalse(report['orbit_observer']['configuration_matches'])
            pilot.start(self.store, self.config_path, launch_model=False)
        existing_start.assert_not_called()
        self.assertEqual(self.store.get('pilot_session')['session_id'], 'session')

    def test_monitor_cannot_claim_ready_for_different_origin(self):
        cfg = self.arm_existing()
        state = self.store.get('orbit-monitor_status')
        state['origin'] = 'https://different-orbit'
        self.store.set('orbit-monitor_status', state)
        with patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run'}), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path):
            report = pilot.status(self.store, cfg)
        self.assertTrue(report['armed_for_capture'])
        self.assertFalse(report['automatic_orbit_readback_active'])

    def test_reader_config_edit_prevents_active_worker_reuse(self):
        self.arm_existing()
        atomic_json(self.root / 'reader/config/runtime.json', {'existing_vlm': {'url': 'http://127.0.0.1:8080/v1'}, 'changed': True})
        with patch.object(pilot, 'sdk_check'), patch.object(pilot, 'check_orbit', return_value={}), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run'}), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot.operations, 'start') as existing_start:
            with self.assertRaisesRegex(RuntimeError, 'different or unpinned'):
                pilot.start(self.store, self.config_path, launch_model=False)
        existing_start.assert_not_called()

    def test_changed_monitor_configuration_does_not_restart_active_worker(self):
        self.arm_existing()
        self.token_path.write_text('another-private-token')
        with patch.object(pilot, 'sdk_check'), patch.object(pilot, 'check_orbit') as orbit_check, \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run'}), \
                patch.object(pilot.operations, 'start') as launch_worker:
            pilot.start(self.store, self.config_path, launch_model=False)
        orbit_check.assert_not_called()
        launch_worker.assert_not_called()

    def _arm_without_observer(self, enabled=False, fail=False):
        self.configure(orbit_observer=enabled)
        def launch_core(store, cfg):
            self.services(time.time(), observer=False)
        with patch.object(pilot, 'sdk_check'), \
                patch.object(pilot, 'check_orbit', side_effect=OSError('DNS unavailable')) as orbit_check, \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'model-run'}), \
                patch.object(pilot.operations, 'start', side_effect=launch_core), \
                patch.object(pilot.services, 'launch_or_reuse') as launch_observer, \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot.services, 'service_record', side_effect=self.record_path):
            session = pilot.start(self.store, self.config_path, launch_model=False)
            report = pilot.status(self.store, pilot.configuration(self.config_path))
        self.assertTrue(session['armed_at'])
        self.assertTrue(report['armed_for_capture'])
        self.assertEqual(report['session_delivery']['orbit_api_verified'], 0)
        launch_observer.assert_not_called()
        return orbit_check, report

    def test_default_disabled_observer_never_requires_dns_token_or_ca(self):
        self.orbit_path.unlink()
        self.token_path.unlink()
        check, report = self._arm_without_observer()
        check.assert_not_called()
        self.assertFalse(report['orbit_observer']['configured'])
        self.assertFalse(report['automatic_orbit_readback_active'])

    def test_unavailable_explicit_observer_does_not_block_local_arming(self):
        # A stale observer cannot establish delivery, but it cannot stop capture.
        check, report = self._arm_without_observer(enabled=True, fail=True)
        check.assert_called_once()
        self.assertTrue(report['orbit_observer']['configured'])
        self.assertFalse(report['automatic_orbit_readback_active'])

    def test_spot_exact_content_stays_separate_from_orbit_proof(self):
        job, _ = self.store.enqueue('live-image', b'\x89PNG\r\n\x1a\n' + b'x', {}, mode='live')
        self.store.set('daq_publish:' + job, {'state': 'stored_on_robot', 'artifacts': {}})
        self.store.set('daq_readback:' + job, {'robot_content_verified': True, 'requested_artifacts_complete': True,
            'job_id': job, 'attempt': 0, 'source_image_sha256': self.store.job(job)['image_sha256']})
        counts = pilot.delivery_counts(self.store)
        self.assertEqual(counts['robot_content_verified'], 1)
        self.assertEqual(counts['orbit_api_verified'], 0)
        self.assertEqual(counts['orbit_visual_presence'], 0)
        self.store.set('daq_readback:' + job, {'robot_content_verified': True, 'requested_artifacts_complete': False})
        self.assertEqual(pilot.delivery_counts(self.store)['robot_content_verified'], 0)

    def test_stale_attempt_readback_does_not_count_current_delivery(self):
        job, _ = self.store.enqueue('latest-source', b'\x89PNG\r\n\x1a\n' + b'x', {}, mode='live')
        evidence = {'job_id': job, 'attempt': 9, 'source_image_sha256': self.store.job(job)['image_sha256'],
                    'robot_content_verified': True, 'requested_artifacts_complete': True,
                    'orbit_api_delivery_verified': True, 'native_ui_rendering': 'verified'}
        self.store.set('daq_readback:' + job, evidence)
        self.store.set('orbit_delivery:' + job, evidence)
        counts = pilot.delivery_counts(self.store)
        self.assertEqual(counts['robot_content_verified'], 0)
        self.assertEqual(counts['orbit_api_verified'], 0)
        self.assertEqual(counts['orbit_ui_verified'], 0)

    def test_running_services_from_replaced_model_do_not_reuse_armed_badge(self):
        now = time.time()
        self.services(now)
        self.store.set('pilot_session', {'session_id': 'session', 'armed_at': now, 'started_at': now,
                                         'model_run_id': 'previous-model',
                                         'services': {name: name for name in pilot.SERVICE_NAMES}})
        with patch.object(pilot.services, 'service_record', side_effect=self.record_path), \
                patch.object(pilot.services, 'owned_running', return_value=True), \
                patch.object(pilot, 'model_status', return_value={'ready': True, 'run_id': 'new-model'}):
            report = pilot.status(self.store, pilot.configuration(self.config_path), now=now)
        self.assertFalse(report['armed_for_capture'])
        self.assertTrue(any('identity differs' in item for item in report['attention']))


if __name__ == '__main__':
    unittest.main()
