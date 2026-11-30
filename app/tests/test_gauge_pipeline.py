"""Capture -> CPU gauge reader (real child process) -> three robot artifacts.

The gauge is a rendered drawing and the robot store is an in-memory fixture:
these tests establish data flow and failure behaviour without any language
model, never reading accuracy on real gauges, Spot or Orbit delivery.
"""
import functools
import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mission_inspection import gauge_registry
from mission_inspection.store import Store
from mission_inspection.util import atomic_json, read_json
from mission_inspection.worker import ConfigurationError, gauge_entry, select_reader, work

try:
    import cv2  # noqa: F401
    from gauge_reader import calibration, ocr
    import gauge_fixture
    VISION = True
except ImportError:
    VISION = False
try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
    from mission_inspection.collector import Poller, decode_record
    from mission_inspection.daq_publish import publish_job, receipts
    from test_pipeline_end_to_end import FixtureRobotStore
except ImportError:
    pb = None

ACTION = 'Pump 3 discharge pressure'


def card(lo=0, hi=10, unit='bar', by='Test Operator'):
    document = {'schema': 'project-gauge-ai/gauge-calibration/1', 'unit': unit,
                'arc': {'table': [{'f': 0.0, 'value': lo}, {'f': 1.0, 'value': hi}], 'gap_deg': None, 'start_deg': None},
                'reference': {}, 'source': 'typed_scale', 'approved': bool(by), 'approved_by': by, 'approved_at': 't'}
    return document


class RegistryRules(unittest.TestCase):
    def job(self, **metadata):
        return {'mode': 'live', 'metadata': dict({'action_name': ACTION, 'channel': 'spot-cam-ptz',
                                                  'group_name': 'plant-walk 2026-11-16'}, **metadata)}

    def test_only_one_approved_entry_may_identify_a_capture(self):
        entry = {'action_name': ACTION, 'channel': None, 'group_prefix': None, 'calibration': card()}
        self.assertIs(gauge_entry(self.job(), {'gauges': [entry]}), entry)
        self.assertIsNone(gauge_entry(self.job(action_name='Other'), {'gauges': [entry]}))
        self.assertIsNone(gauge_entry(self.job(), {'gauges': [dict(entry, calibration=card(by=''))]}))
        self.assertIsNone(gauge_entry(self.job(), {'gauges': [dict(entry, channel='other-camera')]}))
        self.assertIsNone(gauge_entry(self.job(), {'gauges': [dict(entry, group_prefix='night-walk')]}))
        self.assertIsNotNone(gauge_entry(self.job(), {'gauges': [dict(entry, group_prefix='plant-walk')]}))
        with self.assertRaises(ConfigurationError):
            gauge_entry(self.job(), {'gauges': [entry, dict(entry, channel='spot-cam-ptz')]})
        self.assertEqual(select_reader(self.job(), {'bindings': []}, 'gauge'), 'gauge')

    def test_instrument_type_and_display_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = str(Path(tmp) / 'gauges.json')
            base = ['--registry', registry]
            self.assertEqual(gauge_registry.main(base + ['type', '--action', 'Spot Cam - PTZ - 1', '--instrument', 'display',
                                                         '--mission', 'MissionOc19labTest', '--by', 'Jeff']), 0)
            entry = gauge_registry.load(registry)['gauges'][0]
            self.assertTrue(gauge_registry.approved(entry))
            self.assertEqual((entry['instrument'], entry['mission']), ('display', 'MissionOc19labTest'))
            capture = {'action_name': 'Spot Cam - PTZ - 1', 'channel': 'spot-cam-ptz',
                       'group_name': '2026-11-16T182827Z_MissionOc19labTest'}
            self.assertEqual(len(gauge_registry.matching(capture, gauge_registry.load(registry))), 1)
            self.assertEqual(gauge_registry.matching(dict(capture, group_name='2026-11-17T010203Z_OtherMission'),
                                                     gauge_registry.load(registry)), [])
            with self.assertRaises(SystemExit):
                gauge_registry.main(base + ['type', '--action', 'X', '--instrument', 'thermometer', '--by', 'Jeff'])
            with self.assertRaises(gauge_registry.RegistryError):
                gauge_registry.main(base + ['type', '--action', 'X', '--instrument', 'dial', '--by', '  '])
            for broken in ({'action_name': 'A'},
                           {'action_name': 'A', 'instrument': 'display', 'calibration': card()},
                           {'action_name': 'A', 'display': {'fields': []}},
                           {'action_name': 'A', 'display': {'fields': [{'label': None, 'unit': None}]}}):
                atomic_json(registry, {'schema': gauge_registry.SCHEMA, 'gauges': [broken]})
                with self.assertRaises(gauge_registry.RegistryError):
                    gauge_registry.load(registry)
            unapproved = {'action_name': 'A', 'instrument': 'display', 'display': {'fields': [{'label': 'Flow', 'unit': 'L/min'}]}}
            self.assertFalse(gauge_registry.approved(unapproved))

    @unittest.skipUnless(VISION, 'OpenCV is not installed; run INSTALL_VISION.sh')
    def test_display_proposal_needs_units_and_a_named_approval(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / 'reference.png'
            reference.write_bytes(gauge_fixture.png_bytes(gauge_fixture.render_display()))
            registry = str(Path(tmp) / 'gauges.json')
            path, entry = gauge_registry.propose(str(reference), 'Spot Cam - PTZ - 1', out_dir=Path(tmp) / 'proposal')
            self.assertEqual(entry['instrument'], 'display')
            self.assertEqual([f['unit'] for f in entry['display']['fields']], ['rpm', 'Hz', 'A'])
            self.assertFalse(gauge_registry.approved(entry))
            self.assertTrue((Path(tmp) / 'proposal/proposal.jpg').is_file())
            gauge_registry.main(['--registry', registry, 'approve', '--proposal', str(path), '--by', 'Jeff'])
            stored = gauge_registry.load(registry)['gauges'][0]
            self.assertTrue(gauge_registry.approved(stored))
            self.assertNotIn('proposal', stored)
            self.assertEqual(stored['display']['fields'][0]['unit'], 'rpm')
            self.assertEqual(stored['display']['fields'][0]['label'].replace(' ', '').lower(), 'motorspeedused')
            entry['display']['fields'][2]['unit'] = None
            atomic_json(path, entry)
            with self.assertRaises(gauge_registry.RegistryError):
                gauge_registry.main(['--registry', registry, 'approve', '--proposal', str(path), '--by', 'Jeff'])

    @unittest.skipUnless(VISION, 'OpenCV is not installed; run INSTALL_VISION.sh')
    def test_command_line_commissioning(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = str(Path(tmp) / 'gauges.json')
            base = ['--registry', registry]
            self.assertEqual(gauge_registry.main(base + ['scale', '--action', ACTION, '--min', '0', '--max', '16',
                                                         '--unit', 'bar', '--by', 'Jeff']), 0)
            document = gauge_registry.load(registry)
            self.assertEqual(len(document['gauges']), 1)
            self.assertTrue(gauge_registry.approved(document['gauges'][0]))
            self.assertEqual(Path(registry).stat().st_mode & 0o777, 0o600)
            # the same selector replaces, it never duplicates
            gauge_registry.main(base + ['scale', '--action', ACTION, '--min', '0', '--max', '10', '--unit', 'bar', '--by', 'Jeff'])
            self.assertEqual(len(gauge_registry.load(registry)['gauges']), 1)
            self.assertTrue(Path(registry + '.previous').is_file())
            self.assertEqual(gauge_registry.main(base + ['remove', '--action', ACTION]), 0)
            self.assertEqual(gauge_registry.load(registry)['gauges'], [])
            atomic_json(registry, {'schema': 'wrong'})
            with self.assertRaises(gauge_registry.RegistryError):
                gauge_registry.load(registry)

    @unittest.skipUnless(VISION, 'OpenCV is not installed; run INSTALL_VISION.sh')
    def test_proposal_needs_a_named_approval_before_use(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / 'reference.png'
            reference.write_bytes(gauge_fixture.png_bytes(gauge_fixture.render(4.0)[0]))
            registry = str(Path(tmp) / 'gauges.json')
            path, entry = gauge_registry.propose(str(reference), ACTION, out_dir=Path(tmp) / 'proposal')
            self.assertFalse(gauge_registry.approved(entry))
            self.assertTrue((Path(tmp) / 'proposal/proposal.jpg').is_file())
            self.assertEqual(gauge_registry.load(registry)['gauges'], [])
            gauge_registry.main(['--registry', registry, 'approve', '--proposal', str(path), '--by', 'Jeff'])
            stored = gauge_registry.load(registry)['gauges'][0]
            self.assertTrue(gauge_registry.approved(stored))
            self.assertEqual(stored['calibration']['unit'], 'bar')
            self.assertNotIn('proposal', stored)


@unittest.skipUnless(VISION and pb is not None, 'needs the bundled vision libraries and Spot SDK')
class GaugePipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        self.registry = self.root / 'gauges.json'
        self.robot = None
        self.next_id = 77

    def capture(self, value, action=ACTION, image=None, **options):
        """A rendered gauge (or a supplied drawing) enters through the real collector path."""
        data = gauge_fixture.png_bytes(image if image is not None else gauge_fixture.render(value, **options)[0])
        response = pb.QueryStoredCapturesResponse()
        record = response.results.add()
        record.data_id.id = self.next_id
        self.next_id += 1
        record.data_id.channel = 'spot-cam-ptz'
        record.data_id.data_name = 'fixture-original-%d' % record.data_id.id
        record.data_id.action_id.action_name = action
        record.data_id.action_id.group_name = 'fixture-autowalk-group'
        record.data_id.action_id.timestamp.FromSeconds(int(time.time()))
        record.image.image.data = data
        if self.robot is None:
            self.robot = FixtureRobotStore(record)
            converter = N(local_seconds_from_robot_timestamp=lambda stamp: stamp.ToSeconds())
            self.poller = Poller(self.store, self.robot, pb.QueryParameters, 'spot:FIXTURE-ROBOT:epoch',
                                 decoder=functools.partial(decode_record, time_converter=converter))
            self.poller.initialise(after_id=record.data_id.id - 1)
        else:
            self.robot.records.append(record)
        self.assertEqual(self.poller.once(), 1)
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET created=created-10')
        return record, data

    def work(self, limit=1, **extra):
        # legacy_root does not exist: the gauge reader needs neither the old reader nor a model
        args = N(enable_inference=True, strategy='fast', reader='gauge', legacy_root=str(self.root / 'absent'),
                 bindings=None, gauges=str(self.registry), allow_live=True, limit=limit, watch=False,
                 timeout=120, service_id='test-worker', **extra)
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}), \
                patch('mission_inspection.worker.model_idle', side_effect=AssertionError('model must not be contacted')):
            work(self.store, args)

    def test_capture_is_read_marked_and_published_without_any_model(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        record, original = self.capture(6.3)
        self.work()
        job = self.store.jobs()[0]
        self.assertEqual(job['state'], 'done', job['error'])
        answer = job['result']
        row = answer['result']
        self.assertEqual(row['reader'], 'gauge_geometry')
        self.assertEqual(row['reader_mode'], 'gauge')
        self.assertEqual(row['status'], 'ok', row['reasons'])
        self.assertAlmostEqual(row['value'], 6.3, delta=0.2)
        self.assertEqual(row['unit'], 'bar')
        self.assertFalse(row['vlm_called'])
        self.assertFalse(row['calibrated'])
        self.assertEqual(row['source_sha256'], hashlib.sha256(original).hexdigest())
        self.assertIsNone(answer['model_request_wall_seconds'])
        self.assertTrue(answer['inference_below_300_seconds'])
        marked = self.store.root / row['marked_image_path']
        self.assertTrue(marked.is_file())
        provenance = read_json(self.store.root / 'attempts' / job['id'] / '1' / 'provenance.json')
        self.assertEqual(provenance['reader'], 'gauge')
        self.assertFalse(provenance['labels_used'])
        self.assertFalse(provenance['language_model_assistant_permitted'])
        self.assertIn('gauge_reader/reader.py', provenance['reader_code_sha256'])
        report = publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(report['state'], 'stored_on_robot')
        # marked image, reading record, result JSON + (1.2.4) the Orbit Key Results record for the READ value
        self.assertEqual(len(self.robot.calls), 4)
        self.assertEqual(self.robot.calls[3][2].channel, 'project-gauge-ai/key-results')
        for _, _, ident in self.robot.calls:
            self.assertEqual(ident.action_id, record.data_id.action_id)
            self.assertTrue(ident.channel.startswith('project-gauge-ai/'))
        document = self.robot.calls[1][1].metadata.data['project_gauge_ai']
        self.assertAlmostEqual(document['reader_output']['result']['value'], row['value'])
        self.assertEqual(document['readings'][0]['unit'], 'bar')
        self.assertEqual(document['source_image_sha256'], job['image_sha256'])
        self.assertGreater(len(self.robot.calls[0][1].image.data), 0)
        publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(len(self.robot.calls), 4, 'Confirmed artifacts must not be resent')
        self.assertEqual(self.poller.once(), 0, 'Published marked images must not re-enter the queue')
        self.assertEqual((self.store.root / job['image_path']).read_bytes(), original)
        self.assertEqual(receipts(self.store, job['id'])['state'], 'stored_on_robot')

    def test_display_capture_is_routed_read_and_published_field_by_field(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        record, original = self.capture(None, action='Spot Cam - PTZ - 1', image=gauge_fixture.render_display())
        self.work()
        job = self.store.jobs()[0]
        self.assertEqual(job['state'], 'done', job['error'])
        row = job['result']['result']
        self.assertEqual((row['reader'], row['instrument'], row['status']), ('display_text', 'display', 'ok'))
        self.assertEqual(row['routing']['decision'], 'display_confirmed')
        self.assertEqual([(r['label'].replace(' ', '').lower(), r['value'], r['unit']) for r in row['readings']],
                         [('motorspeedused', 893.45, 'rpm'), ('outputfrequency', 45.0, 'Hz'), ('motorcurrent', 45.29, 'A')])
        self.assertEqual(row['marks_evidence'], 'recognised_text')
        self.assertFalse(any(mark['type'] in ('pointer', 'dial_rim') for mark in row['reading_marks']))
        self.assertTrue((self.store.root / row['marked_image_path']).is_file())
        report = publish_job(self.store, self.robot, job, robot_serial='FIXTURE-ROBOT')
        self.assertEqual(report['state'], 'stored_on_robot')
        document = self.robot.calls[1][1].metadata.data['project_gauge_ai']
        self.assertEqual([(r['value'], r['unit']) for r in document['readings']], [(893.45, 'rpm'), (45.0, 'Hz'), (45.29, 'A')])
        self.assertEqual((self.store.root / job['image_path']).read_bytes(), original)
        # what RESULTS.sh prints for this capture: one line per field, with its unit
        from mission_inspection.result_status import lines
        listing = '\n'.join(lines(self.store, self.store.jobs()[0]))
        for expected in ('Spot Cam - PTZ - 1', '893.45', 'rpm', '45.29', ' A', 'ok'):
            self.assertIn(expected, listing)

    def test_commissioned_display_needs_every_approved_field(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        fields = [{'label': 'Motor speed used', 'unit': 'rpm'}, {'label': 'Output frequency', 'unit': 'Hz'},
                  {'label': 'Motor current', 'unit': 'A'}, {'label': 'DC bus voltage', 'unit': 'V'}]
        atomic_json(self.registry, {'schema': gauge_registry.SCHEMA, 'gauges': [
            {'action_name': ACTION, 'instrument': 'display', 'display': {'fields': fields},
             'approved': True, 'approved_by': 'Test Operator', 'approved_at': 't'}]})
        self.capture(None, image=gauge_fixture.render_display())
        self.work()
        row = self.store.jobs()[0]['result']['result']
        self.assertEqual((row['status'], row['value'], row['readings_complete']), ('needs_review', None, False))
        self.assertEqual(len(row['readings']), 3)
        self.assertTrue(any('DC bus voltage' in reason for reason in row['reasons']))
        self.assertEqual(row['identity_scope'], 'commissioned_action')

    def test_a_photo_with_no_instrument_carries_no_candidate_and_no_drawn_geometry(self):
        import numpy
        noise = numpy.random.RandomState(4).randint(60, 120, (600, 1066, 3)).astype(numpy.uint8)
        self.capture(None, image=noise)
        self.work()
        row = self.store.jobs()[0]['result']['result']
        self.assertEqual((row['status'], row['value'], row['candidate_value'], row['readings']), ('unreadable', None, None, []))
        self.assertEqual(row['reading_marks'], [])
        self.assertIsNone(row['instrument'])

    def test_commissioned_action_uses_the_approved_scale_and_unit(self):
        atomic_json(self.registry, {'schema': gauge_registry.SCHEMA, 'gauges': [
            {'action_name': ACTION, 'channel': None, 'group_prefix': None, 'calibration': card(0, 10, 'kgf/cm²')}]})
        self.capture(2.5)
        self.work()
        row = self.store.jobs()[0]['result']['result']
        self.assertTrue(row['calibrated'])
        self.assertEqual(row['identity_scope'], 'commissioned_action')
        self.assertEqual(row['unit'], 'kgf/cm²')
        measured = row['value'] if row['value'] is not None else row['candidate_value']
        self.assertAlmostEqual(measured, 2.5, delta=0.2)
        self.assertEqual(row['gauge_selector']['action_name'], ACTION)

    def test_ambiguous_commissioning_blocks_the_image_without_reading_it(self):
        entry = {'action_name': ACTION, 'channel': None, 'group_prefix': None, 'calibration': card()}
        atomic_json(self.registry, {'schema': gauge_registry.SCHEMA,
                                    'gauges': [entry, dict(entry, channel='spot-cam-ptz')]})
        self.capture(5.0)
        self.work()
        job = self.store.jobs()[0]
        self.assertEqual(job['state'], 'blocked')
        self.assertIn('Multiple approved gauge calibrations', job['error'])
        self.assertIsNone(self.store.get('worker_halt'))
        self.assertFalse(self.store.get('configuration_blocked:' + job['id'])['inference_submitted'])

    def test_a_photo_without_a_dial_is_published_as_unreadable_not_as_an_error(self):
        record, _ = self.capture(5.0)
        import numpy
        blank = gauge_fixture.png_bytes(numpy.full((300, 500, 3), 90, dtype=numpy.uint8))
        with self.store.connection() as db:
            job_id = self.store.jobs()[0]['id']
            path = self.store.root / self.store.jobs()[0]['image_path']
            path.write_bytes(blank)
            db.execute('UPDATE jobs SET image_sha256=? WHERE id=?', (hashlib.sha256(blank).hexdigest(), job_id))
        self.work()
        job = self.store.jobs()[0]
        self.assertEqual(job['state'], 'done', job['error'])
        row = job['result']['result']
        self.assertEqual((row['status'], row['value'], row['candidate_value']), ('unreadable', None, None))
        self.assertIsNone(self.store.get('worker_halt'))

    def test_one_failed_image_does_not_stop_the_mission_but_repeated_failures_do(self):
        for value in (1.0, 2.0, 3.0, 4.0):
            self.capture(value, action='Gauge %s' % value)
        failure = {'ok': False, 'error': 'fixture reader failure'}
        failing = lambda *a, **k: dict(failure)
        with patch('mission_inspection.worker.run_child', side_effect=failing):
            self.work(limit=2)
        states = sorted(j['state'] for j in self.store.jobs())
        self.assertEqual(states.count('error'), 2)
        self.assertIsNone(self.store.get('worker_halt'), 'two failures must not open the circuit')
        for value in (5.0, 6.0):
            self.capture(value, action='Gauge %s' % value)
        with patch('mission_inspection.worker.run_child', side_effect=failing):
            self.work(limit=4)          # one session: the third consecutive failure opens the circuit
        self.assertIsNotNone(self.store.get('worker_halt'), 'three consecutive failures open the circuit')
        states = [j['state'] for j in self.store.jobs()]
        self.assertEqual((states.count('error'), states.count('queued')), (5, 1))
        with self.assertRaises(RuntimeError):
            self.work()


if __name__ == '__main__':
    unittest.main()
