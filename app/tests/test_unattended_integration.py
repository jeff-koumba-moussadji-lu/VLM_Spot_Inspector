"""Fault integration using real protobufs, SQLite and artifact bytes, not a robot.

These tests establish transport/recovery behavior only. They do not measure AI
accuracy, native CUDA execution, live Orbit delivery or 24-hour reliability.
"""
import copy
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from mission_inspection.daq_publish import PublicationUncertain, publish_job, receipts
from mission_inspection.daq_readback import verify_publication
from mission_inspection.store import Store
from mission_inspection.unattended import Runner
from mission_inspection.util import atomic_json, read_json

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
except ImportError:
    pb = None


class StrictRobot:
    """Typed, paginated fake store that hides omitted record types like real DAQ."""
    def __init__(self, initial_id, timeout_after_accept=None):
        self.maximum = initial_id
        self.records = []
        self.writes = []
        self.queries = []
        self.timeout_after_accept = timeout_after_accept

    def query_max_capture_id(self, timeout=15):
        return self.maximum

    def _store(self, kind, payload, ident, extension=None):
        answer = pb.QueryStoredCapturesResponse()
        row = answer.results.add()
        row.data_id.CopyFrom(ident)
        self.maximum += 1
        row.data_id.id = self.maximum
        if kind == 'data':
            row.data.data = payload
            row.data.file_extension = extension
        else:
            getattr(row, kind).CopyFrom(payload)
        self.records.append(row)
        self.writes.append((kind, str(row.data_id.id), ident.channel, ident.data_name))
        if self.timeout_after_accept == kind:
            self.timeout_after_accept = None
            raise TimeoutError('Fixture response lost after durable robot acceptance')
        return SimpleNamespace(id=row.data_id.id)

    def store_image(self, payload, ident, timeout=30):
        return self._store('image', payload, ident)

    def store_metadata(self, payload, ident, timeout=30):
        return self._store('metadata', payload, ident)

    def store_data(self, payload, ident, file_extension=None, timeout=30):
        return self._store('data', payload, ident, file_extension)

    def query_stored_captures(self, query, timeout=30):
        copied = type(query)()
        copied.CopyFrom(query)
        self.queries.append(copied)
        answer = pb.QueryStoredCapturesResponse()
        type_flag = {'image': query.include_images, 'metadata': query.include_metadata,
                     'data': query.include_data, 'large_data': query.include_large}
        # Two results per page exercises inclusive pagination and exact filters.
        for row in sorted(self.records, key=lambda value: value.data_id.id):
            if (row.data_id.id < query.captures_from_id or
                    (query.channels and row.data_id.channel not in query.channels) or
                    (query.action_ids and not any(row.data_id.action_id == action for action in query.action_ids)) or
                    not type_flag[row.WhichOneof('result')]):
                continue
            out = answer.results.add()
            if query.only_include_identifiers:
                out.data_id.CopyFrom(row.data_id)
            else:
                out.CopyFrom(row)
            if len(answer.results) == 2:
                break
        answer.max_capture_id = self.maximum
        return answer


@unittest.skipUnless(pb, 'Requires actual SDK protobufs')
class UnattendedTransportIntegration(unittest.TestCase):
    def setUp(self):
        # The original three-record transport contract. The Orbit Key Results record added in 1.2.4 is
        # tested in test_v124.py and test_v140.py.
        _kr = patch('mission_inspection.daq_publish.orbit_key_results', return_value=[])
        _kr.start()
        self.addCleanup(_kr.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.capture_id = 1702406651650816351
        self.original_id = {'id': str(self.capture_id), 'channel': 'camera', 'data_name': 'original',
                            'action_id': {'action_name': 'Fixture inspection', 'group_name': 'fixture-run',
                                          'timestamp': '2026-11-04T23:26:17.279260424Z'}}
        buffer = io.BytesIO()
        Image.new('RGB', (40, 30), 'white').save(buffer, format='PNG')
        self.source_bytes = buffer.getvalue()
        ident, _ = self.store.enqueue('spot:SERIAL:epoch:' + str(self.capture_id), self.source_bytes,
            {'provenance': 'live_daq_store', 'data_id': copy.deepcopy(self.original_id), 'robot_serial': 'SERIAL'}, 'live')
        claimed = self.store.claim(['live'])
        self.assertEqual(claimed['id'], ident)
        marked = self.store.root / 'attempts' / ident / '1/output/marked.png'
        marked.parent.mkdir(parents=True)
        Image.new('RGB', (40, 30), 'yellow').save(marked)
        self.store.finish(ident, 'done', {'ok': True, 'worker_wall_seconds': 2.5,
            'result': {'status': 'needs_review', 'marked_image_path': str(marked.relative_to(self.store.root)),
                       'readings': [{'kind': 'digital', 'label': 'Frequency', 'candidate_value': 60.0,
                                     'unit': 'Hz', 'status': 'needs_review', 'confidence': None}]}})
        self.job = self.store.job(ident)

    def verify(self, robot):
        return verify_publication(self.store, robot, self.job, 'SERIAL',
                                  page=robot.query_stored_captures)

    def test_accepted_json_timeout_is_reconciled_after_restart_without_duplicate_write(self):
        robot = StrictRobot(self.capture_id, timeout_after_accept='data')
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, robot, self.job, 'SERIAL')
        self.assertEqual(len(robot.writes), 3)
        self.store = Store(self.store.root, disk_reserve=0)
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, robot, self.job, 'SERIAL')
        self.assertEqual(len(robot.writes), 3)
        verified = self.verify(robot)
        self.assertTrue(verified['requested_artifacts_complete'])
        self.assertTrue(verified['robot_content_verified'])
        self.assertFalse(verified['native_orbit_verified'])
        self.assertEqual(verified['robot_writes'], 0)
        publish_job(self.store, robot, self.job, 'SERIAL')
        self.assertEqual(len(robot.writes), 3)
        for query in robot.queries:
            self.assertTrue(all((query.include_images, query.include_metadata,
                                 query.include_data, query.include_large)))
        document = json.loads((self.store.root / 'publications' / self.job['id'] / 'a1/document.json').read_bytes())
        self.assertEqual(document['source_data_id']['id'], str(self.capture_id))
        self.assertEqual(document['readings'][0]['unit'], 'Hz')

    def test_partial_acceptance_repairs_only_that_artifact_then_finishes_never_attempted_ones(self):
        robot = StrictRobot(self.capture_id, timeout_after_accept='image')
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, robot, self.job, 'SERIAL')
        self.store.publication_disposition(self.job['id'], 'uncertain', 'lost response')
        report = self.verify(robot)
        self.assertEqual(report['reconciled_artifacts'], ['marked_image'])
        self.assertFalse(report['robot_content_verified'])
        self.assertEqual(len(robot.writes), 1)
        self.assertEqual(self.store.publication_summary()['states'], {'pending': 1})
        publish_job(self.store, robot, self.job, 'SERIAL')
        self.assertEqual([row[0] for row in robot.writes], ['image', 'metadata', 'data'])
        self.assertTrue(self.verify(robot)['requested_artifacts_complete'])
        self.assertEqual((self.store.root / self.job['image_path']).read_bytes(), self.source_bytes)

    def test_duplicate_same_name_capture_is_ambiguous_and_never_repeated(self):
        robot = StrictRobot(self.capture_id, timeout_after_accept='data')
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, robot, self.job, 'SERIAL')
        clone = type(robot.records[-1])()
        clone.CopyFrom(robot.records[-1])
        robot.maximum += 1
        clone.data_id.id = robot.maximum
        robot.records.append(clone)
        report = self.verify(robot)
        self.assertEqual(report['artifacts']['result_json']['state'], 'ambiguous')
        self.assertFalse(report['robot_content_verified'])
        self.assertEqual(receipts(self.store, self.job['id'])['artifacts']['result_json']['state'], 'uncertain')
        with self.assertRaises(PublicationUncertain):
            publish_job(self.store, robot, self.job, 'SERIAL')
        self.assertEqual(len(robot.writes), 3)

    def test_success_receipt_with_changed_robot_bytes_cannot_be_content_verified(self):
        robot = StrictRobot(self.capture_id)
        publish_job(self.store, robot, self.job, 'SERIAL')
        robot.records[-1].data.data += b'changed'
        report = self.verify(robot)
        self.assertEqual(report['artifacts']['result_json']['state'], 'mismatch')
        self.assertFalse(report['requested_artifacts_complete'])
        self.assertFalse(report['robot_content_verified'])
        self.assertEqual(len(robot.writes), 3)


class RunnerRecoveryIntegration(unittest.TestCase):
    """Exercise the real SQLite recovery policy across controller restarts."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.clock = 10000.0
        self.application = self.root / 'application.json'
        self.runtime = self.root / 'runtime.json'
        atomic_json(self.application, {'source': 'daq', 'robot': 'fixture-robot',
            'epoch': 'fixture-epoch', 'legacy_root': str(self.root / 'legacy')})
        atomic_json(self.runtime, {'schema': 'project-gauge-ai/model-runtime/1', 'image_id': 'fixture-image'})
        self.config = {'release': str(self.root / 'release'),
            'application_config': str(self.application), 'runtime_config': str(self.runtime),
            'model_state_root': str(self.root / 'model'), 'robot': 'fixture-robot',
            'robot_username': 'fixture-user', 'robot_serial': 'fixture-serial',
            'robot_credential_file': str(self.root / 'private/robot.json')}
        self.old = {'ready': True, 'run_id': 'a' * 32}
        self.new = {'ready': True, 'run_id': 'b' * 32}
        self.runner = self.make_runner()

    def make_runner(self, reader=None):
        return Runner(self.store, self.config, clock=lambda: self.clock,
                      model_reader=reader or (lambda config, require_idle=False: self.new))

    def record(self, name='worker', alive_generation=None):
        generation = alive_generation or self.old['run_id']
        command = list(self.runner.commands[name])
        if name == 'worker':
            command += ['--model-state-root', self.config['model_state_root'],
                        '--expected-model-run', generation]
        return {'name': name, 'service_id': 'fixture-service', 'command': command,
                'deployment_release': self.config['release'], 'model_run_id': generation,
                'started_at': self.clock - 1000}

    def interrupted(self):
        ident, _ = self.store.enqueue('original-capture', b'\xff\xd8\xfforiginal-fixture-image', {}, 'live')
        self.assertEqual(self.store.claim(['live'])['id'], ident)
        self.store.set('unattended_worker_model_run_id', self.old['run_id'])
        self.store.set('worker_halt', {'reason': 'Fixture response deadline expired', 'job': ident,
                                     'server_cancellation_confirmed': False})
        return ident

    def test_crash_recovery_requests_once_and_preserves_failed_image_without_retry(self):
        ident = self.interrupted()
        queued, _ = self.store.enqueue('next-original', b'\xff\xd8\xffnext-fixture-image', {}, 'live')
        request = self.root / 'requests/model-restart.json'
        with patch('mission_inspection.unattended.RESTART_REQUEST', request), \
             patch.object(self.runner, '_record', return_value=self.record()), \
             patch('mission_inspection.unattended.services.owned_running', return_value=False):
            self.assertFalse(self.runner._recover_halt(self.old))
            first = request.read_bytes()
            # A restarted controller reuses its durable recovery record; it
            # neither resubmits inference nor sends a second restart request.
            self.store = Store(self.store.root, disk_reserve=0)
            restarted = self.make_runner()
            with patch.object(restarted, '_record', return_value=self.record()):
                self.assertFalse(restarted._recover_halt(self.old))
                self.assertEqual(request.read_bytes(), first)
                self.assertTrue(restarted._recover_halt(self.new))
        failed = self.store.job(ident)
        self.assertEqual(failed['state'], 'blocked')
        self.assertEqual(failed['attempts'], 1)
        self.assertEqual((self.store.root / failed['image_path']).read_bytes(), b'\xff\xd8\xfforiginal-fixture-image')
        self.assertEqual(self.store.job(queued)['state'], 'queued')
        self.assertEqual(self.store.job(queued)['attempts'], 0)
        self.assertIsNone(self.store.get('worker_halt'))
        self.assertFalse(self.store.get('unattended_recovery')['failed_images_retried'])
        self.assertEqual(read_json(request)['model_run_id'], self.old['run_id'])

    def test_new_generation_must_also_be_fresh_and_idle_before_halt_reconciliation(self):
        ident = self.interrupted()
        runner = self.make_runner(reader=lambda config, require_idle=False: {'ready': False})
        with patch.object(runner, '_record', return_value=None):
            self.assertFalse(runner._recover_halt(self.new))
        self.assertIsNotNone(self.store.get('worker_halt'))
        self.assertEqual(self.store.job(ident)['attempts'], 1)
        self.assertEqual(self.store.job(ident)['state'], 'processing')

    def test_auth_failure_backoff_is_durable_and_does_not_reread_credentials_during_cooldown(self):
        last = None
        for index in range(5):
            last = {'service_id': 'failure-' + str(index)}
            retry = self.runner._failure('collector', last, 'Authentication failed')
            self.clock += 10
        self.assertTrue(retry['circuit_open'])
        self.assertEqual(len(retry['failure_times']), 5)
        self.assertGreater(retry['next_start_at'], self.clock + 3000)
        self.store = Store(self.store.root, disk_reserve=0)
        restarted = self.make_runner()
        with patch.object(restarted, '_record', return_value=last), \
             patch('mission_inspection.unattended.services.owned_running', return_value=False), \
             patch('mission_inspection.unattended.robot_credentials') as credentials, \
             patch('mission_inspection.unattended.services.launch') as launch:
            self.assertIsNone(restarted._ensure('collector'))
        credentials.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(self.store.get('unattended_retries')['collector'], retry)

    def test_stale_owned_worker_is_stopped_and_quarantined_without_replacement_submission(self):
        ident = self.interrupted()
        self.store.set('worker_halt', None)
        self.store.set('worker_status', {'at': self.clock - 301, 'state': 'processing', 'job': ident})
        with patch.object(self.runner, '_record', return_value=self.record()), \
             patch('mission_inspection.unattended.services.owned_running', return_value=True), \
             patch('mission_inspection.unattended.services.stop') as stop, \
             patch('mission_inspection.unattended.services.launch') as launch:
            self.assertIsNone(self.runner._ensure('worker', model=self.old))
        stop.assert_called_once_with(self.store, 'worker')
        launch.assert_not_called()
        self.assertFalse(self.store.get('worker_halt')['server_cancellation_confirmed'])
        self.assertEqual(self.store.job(ident)['attempts'], 1)

    def test_unknown_deployment_is_never_signalled_by_watchdog(self):
        record = self.record()
        record['deployment_release'] = str(self.root / 'different-release')
        with patch.object(self.runner, '_record', return_value=record), \
             patch('mission_inspection.unattended.services.owned_running', return_value=True), \
             patch('mission_inspection.unattended.services.stop') as stop:
            with self.assertRaisesRegex(RuntimeError, 'different managed worker'):
                self.runner._ensure('worker', model=self.old)
        stop.assert_not_called()

    def test_disk_pressure_and_model_failure_do_not_gate_publication(self):
        runner = self.make_runner(reader=lambda config, require_idle=False: {'ready': False})
        with patch('mission_inspection.unattended.maintenance_tick', return_value={'pause_new_work': True}), \
             patch.object(runner, '_ensure') as ensure, \
             patch.object(runner, '_record', return_value=None), \
             patch('mission_inspection.unattended.service_check', return_value={'ready': False}):
            result = runner.tick()
        self.assertEqual(ensure.call_args_list[0].args, ('collector',))
        self.assertFalse(ensure.call_args_list[0].kwargs['allow_start'])
        self.assertEqual(ensure.call_args_list[1].args, ('publisher',))
        self.assertNotIn('allow_start', ensure.call_args_list[1].kwargs)
        self.assertEqual(ensure.call_args_list[2].args, ('worker',))
        self.assertFalse(ensure.call_args_list[2].kwargs['allow_start'])
        self.assertFalse(result['armed'])


if __name__ == '__main__':
    unittest.main()
