"""Version 1.0.0: mission metadata, guided dials, result card, on-demand model, fusion, unattended service."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

try:
    import cv2
    import numpy as np
    VISION = True
except ImportError:      # the reader libraries are installed on the Core I/O by INSTALL_VISION.py
    VISION = False

from gauge_reader import hints                       # noqa: E402
from mission_inspection import service, vlm          # noqa: E402
from mission_inspection.store import Store           # noqa: E402

GIB = 1024 ** 3


class Hints(unittest.TestCase):
    def test_orbit_asset_ids_of_the_pilot_mission(self):
        two = hints.parse('ASHCROFT2_200PSI', 'Inspection1')
        self.assertEqual((two['family'], two['count'], two['hi'], two['unit']), ('dial', 2, 200.0, 'psi'))
        thermo = hints.parse('ASHCROFT_550F', 'Inspection4')
        self.assertEqual((thermo['family'], thermo['count'], thermo['hi'], thermo['unit'], thermo['lo']), ('dial', 1, 550.0, '°F', None))
        for text in ('HYGROPRO_DIGITALREADER_TEMPERATURE_PRESSURE', 'HUGPRO_Digital_Display_Temperature_Pressure'):
            h = hints.parse(text, 'Inspection 6')
            self.assertEqual(h['family'], 'display')
            self.assertEqual(sorted(h['quantities']), ['pressure', 'temperature'])

    def test_fleet_instrument_codes(self):
        h = hints.parse('GRE_ASH_0-160')
        self.assertEqual((h['family'], h['lo'], h['hi'], h['unit'], h['count']), ('dial', 0.0, 160.0, 'psi', 1))
        self.assertEqual(hints.typed_scale(h), (0.0, 160.0, 'psi'))
        self.assertEqual(hints.parse('2GRE_ASH_0-200')['count'], 2)
        self.assertEqual(hints.parse('GRE_ASH_-20-120')['lo'], -20.0)
        self.assertEqual(hints.parse('GRE_DWY_0-1')['family'], 'photohelic')
        self.assertEqual(hints.parse('OCR_VFD_ABB550')['family'], 'display')
        self.assertEqual(hints.parse('TLR_FLT_PSSSB')['family'], 'rotameter')
        self.assertEqual(hints.parse('CD_CHEM_TOTE')['family'], 'tote')
        self.assertEqual(hints.parse('CV_PSP_LGHT')['family'], 'lamp')

    def test_action_names_fill_in_when_there_is_no_asset_id(self):
        self.assertEqual(hints.parse(None, 'F28-PIVFN158-RC2RA.PHOTOHELIC')['family'], 'photohelic')
        self.assertEqual(hints.parse(None, 'F28-OCRVFN154-RC2RA.AIRFLOW')['family'], 'display')
        self.assertEqual(hints.parse('', 'orbitoca|PG-GRE_ASH_0-160 pump 3')['hi'], 160.0)
        self.assertIsNone(hints.parse(None, 'Inspection5')['family'])
        self.assertIsNone(hints.parse(None, None)['family'])

    def test_hints_never_contain_a_reading(self):
        self.assertEqual(set(hints.parse('GRE_ASH_0-160')) - {'quantities'},
                         {'family', 'count', 'lo', 'hi', 'unit', 'code', 'make', 'model', 'source', 'text'})

    def test_mission_snapshots_are_not_inspections(self):
        self.assertFalse(hints.is_inspection('Interrupt Mission 3', 'spot-cam-ptz'))
        self.assertFalse(hints.is_inspection('Resume Mission 1', 'frontleft_fisheye_image'))
        self.assertFalse(hints.is_inspection('waiting-for-entities-17', 'back_fisheye_image'))
        self.assertFalse(hints.is_inspection('Pump room', 'frontright_fisheye_image'))
        self.assertTrue(hints.is_inspection('Inspection1', 'spot-cam-ptz'))
        self.assertTrue(hints.is_inspection('F28-OCRVFN154-RC2RA.AIRFLOW', 'spot-cam-ptz'))


@unittest.skipUnless(VISION, 'vision libraries not installed')
class GuidedDials(unittest.TestCase):
    def _result(self, value, unit, lo, hi, status='ok'):
        return {'status': status, 'value': value, 'unit': unit, 'confidence': 0.9, 'reasons': [],
                'readings': [{'value': value, 'unit': unit, 'scale': {'min_number': lo, 'max_number': hi}}]}

    def test_the_field_crash_is_gone(self):
        from gauge_reader import scale
        # 2026-11-19, robot: psi printed beside a non-pressure unit raised KeyError('°F')
        self.assertIsNone(scale.resolve_unit_from_leftovers({'unit_candidates': ['psi', '°F'], 'anchors': []}, []))

    def test_asset_record_supplies_the_unit_when_the_scale_matches(self):
        from gauge_reader import guided
        r = guided._apply_hint(self._result(109.7, None, 20.0, 200.0, 'needs_review'), {'hi': 200.0, 'unit': 'psi'})
        self.assertEqual((r['unit'], r['status'], r['hint_agrees']), ('psi', 'ok', True))

    def test_reading_on_the_second_scale_is_converted(self):
        from gauge_reader import guided
        r = guided._apply_hint(self._result(4.0, 'bar', 0.0, 11.0), {'lo': 0.0, 'hi': 160.0, 'unit': 'psi'})
        self.assertEqual(r['unit'], 'psi')
        self.assertAlmostEqual(r['value'], 4.0 * 14.5038, places=3)
        self.assertEqual(r['readings'][1]['unit'], 'bar')
        self.assertEqual(r['status'], 'ok')

    def test_a_scale_the_record_does_not_describe_goes_to_review(self):
        from gauge_reader import guided
        r = guided._apply_hint(self._result(700.0, None, 0.0, 1100.0), {'lo': 0.0, 'hi': 160.0, 'unit': 'psi'})
        self.assertEqual((r['status'], r['hint_agrees'], r['unit']), ('needs_review', False, None))

    def test_photohelic_is_never_promoted_by_a_hint(self):
        from gauge_reader import guided
        r = guided._apply_hint(self._result(0.3, None, 0.0, 1.0, 'needs_review'), {'lo': 0.0, 'hi': 1.0, 'unit': 'inH2O', 'family': 'photohelic'})
        self.assertEqual(r['status'], 'needs_review')

    def test_nameplate_text_is_tidied_without_losing_digits(self):
        from gauge_reader import guided
        self.assertEqual(guided.tidy_label('COUTLET PRESSURE'), 'OUTLET PRESSURE')
        self.assertEqual(guided.tidy_label('INLETPRESSURE'), 'INLET PRESSURE')
        self.assertEqual(guided.tidy_label('Pump 3 Discharge'), 'PUMP 3 DISCHARGE')
        self.assertEqual(guided.tidy_label('TK-204 LEVEL'), 'TK-204 LEVEL')

    def test_two_gauges_in_one_photo_are_read_separately(self):
        from gauge_reader import guided
        import gauge_fixture
        left, _, _ = gauge_fixture.render(3.0, size=(960, 1080))
        right, _, _ = gauge_fixture.render(7.5, size=(960, 1080))
        image = np.hstack([left, right])
        result = guided.read(image, {'family': 'dial', 'count': 2, 'lo': 0.0, 'hi': 10.0, 'unit': 'bar'}, ocr_fn=lambda view: [])
        self.assertEqual(len(result['dials']), 2)
        self.assertLess(result['dials'][0]['geometry']['dial']['cx'], result['dials'][1]['geometry']['dial']['cx'])
        self.assertEqual([d['label'] for d in result['dials']], ['Left gauge', 'Right gauge'])
        for dial in result['dials']:        # no OCR here: values are estimates from the stated scale, never accepted
            self.assertNotEqual(dial['status'], 'ok')


@unittest.skipUnless(VISION, 'vision libraries not installed')
class Card(unittest.TestCase):
    def test_values_are_shown_with_digits_the_scale_supports(self):
        from gauge_reader import card
        self.assertEqual(card.format_value(109.75233505593289, 200), '110')
        self.assertEqual(card.format_value(64.44149986093083, 500), '64')
        self.assertEqual(card.format_value(0.2234, 1.0), '0.22')
        self.assertEqual(card.format_value(6.31, 10), '6.3')
        self.assertEqual(card.format_value('-143.1'), '-143.1')
        self.assertEqual(card.round_value(109.75233505593289, 200), 109.8)

    def test_card_is_the_photo_plus_a_panel(self):
        from gauge_reader import card
        photo = np.full((540, 960, 3), 90, np.uint8)
        view = {'title': 'Inspection1', 'status': 'ok',
                'fields': [{'label': 'INLET PRESSURE', 'text': '110', 'unit': 'psi', 'status': 'ok'},
                           {'label': 'OUTLET PRESSURE', 'text': '116', 'unit': 'psi', 'status': 'needs_review'}],
                'details': [('Asset', 'ASHCROFT2_200PSI'), ('Inference', '41.2 s'), ('Mission', None)],
                'notes': ['Printed scale matches the Orbit asset record'], 'footer': 'VLM_Spot_Inspector',
                'marks': {'dials': [{'geometry': {'pivot': [300, 300], 'tip': [350, 200], 'anchors': [{'xy': [250, 250]}]},
                                     'status': 'ok', 'index': 1}],
                          'boxes': [{'quad': [[10, 10], [80, 10], [80, 40], [10, 40]], 'status': 'needs_review', 'index': 2}],
                          'region': [5, 5, 500, 300]}}
        image = card.render(photo, view)
        self.assertEqual(image.shape[1], card.WIDTH)
        self.assertGreater(image.shape[0], 1080 + 250)
        self.assertEqual(tuple(int(v) for v in image[-10, 5]), (255, 255, 255))     # panel
        self.assertTrue(card.encode(image).startswith(b'\xff\xd8'))
        empty = card.render(photo, {'title': 'Inspection3', 'status': 'unreadable', 'fields': [], 'details': [], 'notes': []})
        self.assertEqual(empty.shape[1], card.WIDTH)


class FakeDocker(object):
    def __init__(self, fail_run=False):
        self.calls, self.fail_run = [], fail_run

    def __call__(self, *args, timeout=60):
        self.calls.append(list(args))
        return (1, 'no such image') if (args[0] == 'run' and self.fail_run) else (0, '')


class ModelBroker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / 'vlm'
        self.dir.mkdir()
        self.models = Path(self.tmp.name) / 'models'
        for key in ('2b', '4b'):
            folder, weights, projector, _ = vlm.MODELS[key]
            (self.models / folder).mkdir(parents=True)
            (self.models / folder / weights).write_bytes(b'x')
            (self.models / folder / projector).write_bytes(b'x')
        self.now, self.free, self.up = [1000.0], [6.0 * GIB], [False]
        self.docker = FakeDocker()
        self.broker = vlm.Broker(self.dir, model_root=str(self.models), docker=self.docker, uid=1000, gid=1000,
                                 memory=lambda: self.free[0], health=lambda: self.up[0], clock=lambda: self.now[0],
                                 groups=[1000, 44])

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, model):
        (self.dir / 'request.json').write_text(json.dumps({'model': model, 'heartbeat': self.now[0]}))

    def state(self):
        return json.loads((self.dir / 'state.json').read_text())

    def runs(self):
        return [c for c in self.docker.calls if c[0] == 'run']

    def test_model_choice_keeps_two_gib_free(self):
        both = ['4b', '2b']
        # 1.0.1: 4B only with 2 GiB more headroom (Spot's own feature service grows during missions)
        self.assertEqual(vlm.choose(int(7.4 * GIB), both), '4b')
        self.assertEqual(vlm.choose(int(5.4 * GIB), both), '2b')
        self.assertEqual(vlm.choose(int(4.6 * GIB), both), '2b')
        self.assertIsNone(vlm.choose(int(4.0 * GIB), both))
        self.assertEqual(vlm.choose(int(9.0 * GIB), ['2b']), '2b')
        self.assertEqual(vlm.installed(str(self.models)), both)

    def test_nothing_starts_without_a_request(self):
        self.broker.tick()
        self.assertEqual(self.state()['state'], 'stopped')
        self.assertEqual(self.runs(), [])

    def test_request_starts_the_proven_container_then_reports_ready(self):
        self.request('2b')
        self.broker.tick()
        run = self.runs()[0]
        self.assertEqual(self.state()['state'], 'starting')
        for expected in ('--pull', 'never', '--runtime', 'nvidia', '--user', '1000:1000', vlm.IMAGE, '--ctx-size', '2048',
                         '--image-max-tokens', '1024', '--name', vlm.NAME):
            self.assertIn(expected, run)
        self.assertIn('/models/' + vlm.MODELS['2b'][1], run)
        self.assertEqual([run[i + 1] for i, a in enumerate(run) if a == '--group-add'], ['1000', '44'])   # GPU device group
        self.assertTrue(any(str(self.models / '2b') in a and 'readonly' in a for a in run))
        self.up[0] = True
        self.now[0] += 30
        self.request('2b')
        self.broker.tick()
        self.assertEqual((self.state()['state'], self.state()['model']), ('ready', '2b'))
        self.assertEqual(len(self.runs()), 1)

    def test_only_installed_known_models_are_ever_started(self):
        for bad in ('8b', '../../etc', '2b; rm -rf /', None, 7):
            (self.dir / 'request.json').write_text(json.dumps({'model': bad, 'heartbeat': self.now[0]}))
            self.broker.tick()
        (self.dir / 'request.json').write_text('not json')
        self.broker.tick()
        self.assertEqual(self.runs(), [])

    def test_low_memory_blocks_the_start_and_stops_a_running_model(self):
        self.free[0] = 3.5 * GIB
        self.request('2b')
        self.broker.tick()
        self.assertEqual(self.state()['state'], 'blocked_memory')
        self.assertEqual(self.runs(), [])
        self.free[0] = 6.0 * GIB
        self.broker.tick()
        self.assertEqual(len(self.runs()), 1)
        self.free[0] = 1.6 * GIB            # above the pipeline's 1.5 GiB guard: the model goes first
        self.now[0] += 5
        self.request('2b')
        self.broker.tick()
        self.assertEqual(self.state()['state'], 'blocked_memory')
        self.assertIn(['stop', '--time', '5', vlm.NAME], self.docker.calls)
        self.free[0] = 6.0 * GIB
        self.now[0] += 10
        self.request('2b')
        self.broker.tick()                   # no immediate restart after a memory stop
        self.assertEqual(len(self.runs()), 1)

    def test_idle_model_is_unloaded(self):
        self.request('4b')
        self.broker.tick()
        self.up[0] = True
        self.now[0] += vlm.IDLE_STOP + vlm.HEARTBEAT + 5      # the request went stale and nobody renewed it
        self.broker.tick()
        self.assertEqual(self.state()['state'], 'stopped')
        self.assertIsNone(self.state()['model'])

    def test_failed_start_is_reported_not_retried_in_a_loop(self):
        self.docker.fail_run = True
        self.request('2b')
        self.broker.tick()
        self.assertEqual(self.state()['state'], 'failed')
        self.now[0] += 10
        self.request('2b')
        self.broker.tick()
        self.assertEqual(len(self.runs()), 1)

    def test_client_reports_an_absent_broker_and_parses_answers(self):
        client = vlm.Client(self.dir, model_root=str(self.models), clock=lambda: self.now[0], sleep=lambda s: None,
                            memory=lambda: self.free[0])
        with self.assertRaises(vlm.Unavailable):
            client.acquire(self.now[0] + 5)
        self.broker.tick()                                  # broker alive, model stopped
        self.up[0] = True

        def sleep(seconds):                                # each wait lets the broker act, as on the robot
            self.now[0] += seconds
            self.broker.tick()
        client.sleep = sleep
        self.assertEqual(client.acquire(self.now[0] + 60), '2b')     # 1.0.1: 6 GiB free is a 2B, not a 4B
        answer = {'choices': [{'message': {'content': '```json\n{"readings": [{"value": "45.00"}]}\n```'}, 'finish_reason': 'stop'}]}
        with patch.object(vlm, 'http_json', return_value=(200, answer)):
            parsed, info = client.ask(b'jpeg', 'prompt', timeout=30)
        self.assertEqual(parsed, {'readings': [{'value': '45.00'}]})
        self.assertEqual(info['model'], 'Qwen3-VL 2B')
        with patch.object(vlm, 'http_json', return_value=(200, {'choices': [{'message': {'content': 'sorry'}, 'finish_reason': 'length'}]})):
            with self.assertRaisesRegex(vlm.Unavailable, 'token limit'):
                client.ask(b'jpeg', 'prompt', timeout=30)
        client.release()
        self.assertIsNone(json.loads((self.dir / 'request.json').read_text())['model'])

    def test_on_a_busy_core_io_later_photos_do_not_wait_for_a_model_that_cannot_fit(self):
        self.free[0] = 3.3 * GIB                               # Core I/O shared with other extensions
        self.broker.tick()
        waited = []

        def sleep(seconds):
            waited.append(seconds)
            self.now[0] += seconds
            self.broker.tick()
        client = vlm.Client(self.dir, model_root=str(self.models), clock=lambda: self.now[0], sleep=sleep, memory=lambda: self.free[0])
        for _ in range(2):                                     # two photos in a row wait and find no room
            with self.assertRaises(vlm.Unavailable):
                client.acquire(self.now[0] + 200)
        first = sum(waited)
        self.assertGreaterEqual(first, 2 * vlm.MEMORY_WAIT)
        with self.assertRaisesRegex(vlm.Unavailable, 'checked again'):
            client.acquire(self.now[0] + 200)                  # the next one does not wait at all
        self.assertEqual(sum(waited), first)
        self.now[0] += vlm.NO_ROOM_RECHECK + 1                 # after 30 min it checks again (waits once more)
        self.broker.tick()
        with self.assertRaises(vlm.Unavailable):
            client.acquire(self.now[0] + 200)
        self.assertGreater(sum(waited), first)
        self.free[0] = 8.0 * GIB                               # memory is free: no skip, the model is requested
        self.broker.tick()
        self.assertNotIn('checked again', str(self._acquire_message(client)))

    def _acquire_message(self, client):
        try:
            client.acquire(self.now[0] + 5)
        except vlm.Unavailable as error:
            return error
        return None

    def test_a_photo_waits_briefly_for_memory_then_goes_on_without_the_model(self):
        self.free[0] = 3.0 * GIB                               # as during a mission: not enough for any model
        self.broker.tick()
        waited = []

        def sleep(seconds):
            waited.append(seconds)
            self.now[0] += seconds
            self.broker.tick()
        client = vlm.Client(self.dir, model_root=str(self.models), clock=lambda: self.now[0], sleep=sleep, memory=lambda: self.free[0])
        with self.assertRaisesRegex(vlm.Unavailable, 'GiB free'):
            client.acquire(self.now[0] + 200)
        self.assertGreaterEqual(sum(waited), vlm.MEMORY_WAIT)
        self.assertLess(sum(waited), vlm.MEMORY_WAIT + 10)
        self.assertEqual(self.runs(), [])
        # memory comes back while the photo waits: the small model is started and used
        waited.clear()

        def sleep_then_free(seconds):
            if sum(waited) >= 10:
                self.free[0] = 4.8 * GIB
                self.up[0] = True
            sleep(seconds)
        client.sleep = sleep_then_free
        self.now[0] += 100
        self.broker.blocked_until = 0
        self.broker.tick()                                      # the broker keeps running between photos
        self.assertEqual(client.acquire(self.now[0] + 200), '2b')

    def test_request_is_kept_alive_while_a_long_answer_is_awaited(self):
        client = vlm.Client(self.dir, model_root=str(self.models), memory=lambda: self.free[0])
        client.model, client.beat_seconds = '2b', 0.05
        beats = []
        original = client._beat
        client._beat = lambda: (beats.append(1), original())[1]

        def slow(path, payload=None, timeout=5):
            time.sleep(0.4)                       # stands for a two-minute answer
            return 200, {'choices': [{'message': {'content': '{"readings": []}'}, 'finish_reason': 'stop'}]}
        with patch.object(vlm, 'http_json', side_effect=slow):
            client.ask(b'jpeg', 'prompt', timeout=30)
        self.assertGreaterEqual(len(beats), 5)


class FakeModel(object):
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.prompts, self.released = answer, error, [], False
        self.model = '4b'

    def acquire(self, deadline, prefer=None):
        if self.error:
            raise vlm.Unavailable(self.error)
        return '4b'

    def ask(self, jpeg, prompt, timeout, max_tokens=512):
        self.prompts.append(prompt)
        assert jpeg.startswith(b'\xff\xd8')
        return self.answer, {'seconds': 100.0, 'model': 'Qwen3-VL 4B', 'finish_reason': 'stop'}

    def release(self):
        self.released = True


@unittest.skipUnless(VISION, 'vision libraries not installed')
class HybridReading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'incoming').mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, image, asset=None, name='Inspection1'):
        ok, data = cv2.imencode('.png', image)
        (self.root / 'incoming/photo.png').write_bytes(data.tobytes())
        return {'capture_id': 'job-1', 'image': 'incoming/photo.png', 'action_name': name,
                'timestamp': '2026-11-19T19:04:38.838275+00:00',
                'context': {'asset_id': asset, 'group_name': '2026-11-19T185619Z_OC19FinalPilotTest', 'channel': 'spot-cam-ptz',
                            'custom_metadata': []}}

    def hybrid(self, model=None):
        from mission_inspection.hybrid import Hybrid
        return Hybrid(self.root, settings={}, vlm_client=model)

    def test_display_values_confirmed_by_ocr_and_model_are_accepted(self):
        import gauge_fixture
        image = gauge_fixture.render_display()
        model = FakeModel({'readings': [{'label': 'Motor speed', 'value': '893.45', 'unit': 'rpm'},
                                        {'label': 'Output frequency', 'value': '45.00', 'unit': 'Hz'},
                                        {'label': 'Motor current', 'value': '45.29', 'unit': 'A'}]})
        row = self.hybrid(model).inspect(self.capture(image, 'OCR_VFD_ABB550'), self.root / 'output', deadline_seconds=400)
        self.assertEqual(row['status'], 'ok', row['reasons'])
        self.assertEqual([f['value'] for f in row['readings']], [893.45, 45.0, 45.29])
        self.assertEqual({f['method'] for f in row['readings']}, {'ocr_and_model'})
        self.assertTrue(row['vlm_called'])
        self.assertEqual(row['model']['decision'], 'fused')
        self.assertIn('screen', model.prompts[0])
        self.assertTrue((self.root / row['marked_image']).is_file())
        self.assertEqual(row['card']['status'], 'ok')
        self.assertEqual(len(row['card']['fields']), 3)

    def test_a_digit_the_two_readers_disagree_on_is_not_accepted(self):
        import gauge_fixture
        image = gauge_fixture.render_display()
        model = FakeModel({'readings': [{'label': 'Motor speed', 'value': '898.45', 'unit': 'rpm'},
                                        {'label': 'Output frequency', 'value': '45.00', 'unit': 'Hz'},
                                        {'label': 'Motor current', 'value': '45.29', 'unit': 'A'}]})
        row = self.hybrid(model).inspect(self.capture(image, 'OCR_VFD_ABB550'), self.root / 'output', deadline_seconds=400)
        self.assertEqual(row['status'], 'needs_review')
        self.assertIsNone(row['value'])
        methods = sorted(f['method'] for f in row['readings'])
        self.assertIn('model_only', methods)
        self.assertIn('ocr_only', methods)
        self.assertTrue(all(f['value'] is None for f in row['readings']))

    def test_without_the_model_the_classical_result_is_published_unchanged(self):
        import gauge_fixture
        image = gauge_fixture.render_display()
        row = self.hybrid(FakeModel(error='Not enough free memory for a model (3.10 GiB free)')).inspect(
            self.capture(image, 'OCR_VFD_ABB550'), self.root / 'output', deadline_seconds=400)
        self.assertFalse(row['vlm_called'])
        self.assertIn('free memory', row['model']['skipped'])
        self.assertEqual(row['reader'], 'display_text')
        self.assertTrue((self.root / row['marked_image']).is_file())

    def test_dial_with_a_typed_scale_in_the_asset_record(self):
        import gauge_fixture
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        model = FakeModel({'min': 0, 'max': 10, 'unit': 'bar', 'value': 6.3})
        row = self.hybrid(model).inspect(self.capture(image, 'GRE_TEST_0-10'), self.root / 'output', deadline_seconds=400)
        value = row['value'] if row['value'] is not None else row['candidate_value']
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value, 6.3, delta=0.2)
        self.assertEqual(row['instrument'], 'dial')
        self.assertEqual(row['asset']['hint']['hi'], 10.0)
        self.assertLessEqual(len(str(value)), 6)                 # no fourteen-decimal values
        shown = [f for f in row['readings'] if f.get('display', True)]
        self.assertEqual(len(shown), 1)

    def test_a_reader_fault_still_produces_a_card_and_a_reason(self):
        import gauge_fixture
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        h = self.hybrid()
        with patch.object(h, '_classical', side_effect=KeyError('°F')):
            row = h.inspect(self.capture(image, 'ASHCROFT_550F'), self.root / 'output', deadline_seconds=400)
        self.assertEqual(row['status'], 'unreadable')
        self.assertIn('KeyError', row['reasons'][0])
        self.assertIn('KeyError', row['reader_fault']['trace'])
        self.assertTrue((self.root / row['marked_image']).is_file())

    def test_model_only_instruments_are_always_for_review(self):
        image = np.full((1080, 1920, 3), 120, np.uint8)
        row = self.hybrid(FakeModel({'present': True, 'count': 1, 'note': 'blue tote'})).inspect(
            self.capture(image, 'CD_CHEM_TOTE'), self.root / 'output', deadline_seconds=400)
        self.assertEqual((row['status'], row['readings'][0]['text'], row['readings'][0]['value']), ('needs_review', 'Present', None))
        row = self.hybrid(FakeModel({'visible': True, 'level_percent': 62})).inspect(
            self.capture(image, 'TLR_TNK_DDS'), self.root / 'output2', deadline_seconds=400)
        self.assertEqual((row['status'], row['readings'][0]['candidate_value'], row['readings'][0]['unit']), ('needs_review', 62.0, '%'))

    def test_a_value_the_first_ocr_pass_missed_needs_a_second_ocr_confirmation(self):
        h = self.hybrid()
        box = [[10, 10], [90, 10], [90, 40], [10, 40]]
        result = {'fields': [{'label': 'Dew', 'value': -165.8, 'text': '-165.8', 'unit': '°F', 'box': box},
                             {'label': None, 'value': 65.4, 'text': '65.4', 'unit': '°F', 'box': [[10, 60], [90, 60], [90, 90], [10, 90]]}]}
        answer = {'readings': [{'label': 'Dew Point', 'value': '-165.8', 'unit': '°F'}, {'label': 'Temperature', 'value': '65.4', 'unit': '°F'},
                               {'label': 'Pressure', 'value': '104.3', 'unit': 'PSIg'}]}
        base = {'status': 'needs_review', 'reasons': [], 'readings': []}
        row, _ = h.fuse_display(dict(base), result, answer, confirm=lambda: {})
        self.assertEqual((row['status'], [f['method'] for f in row['readings']].count('model_only')), ('needs_review', 1))
        third = [[10, 110], [90, 110], [90, 140], [10, 140]]
        row, _ = h.fuse_display(dict(base), result, answer, confirm=lambda: {'104.3': third})
        self.assertEqual(row['status'], 'ok')
        self.assertEqual([(f['label'], f['value'], f['unit']) for f in row['readings']],
                         [('Dew Point', -165.8, '°F'), ('Temperature', 65.4, '°F'), ('Pressure', 104.3, 'PSIg')])
        row, _ = h.fuse_display(dict(base), result, answer, confirm=lambda: {'104.8': third})      # another digit: not confirmed
        self.assertEqual(row['status'], 'needs_review')

    def test_fuse_dial_confirms_only_within_three_percent_of_span(self):
        h = self.hybrid()
        base = {'status': 'needs_review', 'value': None, 'candidate_value': 109.8, 'unit': None, 'scale_span': 200.0, 'reasons': [],
                'readings': [{'role': 'primary', 'value': None, 'candidate_value': 109.8, 'unit': None, 'status': 'needs_review'}]}
        row, decision = h.fuse_dial(json.loads(json.dumps(base)), {'min': 0, 'max': 200, 'unit': 'psi', 'value': 110})
        self.assertEqual((decision, row['status'], row['value'], row['unit']), ('confirmed', 'ok', 109.8, 'psi'))
        row, decision = h.fuse_dial(json.loads(json.dumps(base)), {'min': 0, 'max': 200, 'unit': 'psi', 'value': 130})
        self.assertEqual((decision, row['status'], row['value'], row['unit']), ('not_confirmed', 'needs_review', None, 'psi'))


class UnattendedService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def enqueue(self, key='robot:1', payload=b'\xff\xd8\xffphoto-one\xff\xd9'):
        ident, _ = self.store.enqueue(key, payload, {'action_name': 'Inspection1', 'group_name': 'g', 'channel': 'spot-cam-ptz'}, mode='live')
        return ident

    def test_power_cut_during_a_read_is_retried_once_and_the_latch_is_cleared(self):
        ident = self.enqueue()
        self.assertEqual(self.store.claim(['live'])['id'], ident)            # reading; then the robot is switched off
        self.store.set('worker_halt', {'reason': 'Interrupted work recovered as blocked; explicit review needed'})
        summary = service.auto_recover(self.store)
        self.assertEqual((summary['interrupted'], summary['requeued']), (1, [ident]))
        self.assertIsNone(self.store.get('worker_halt'))
        self.assertEqual(self.store.job(ident)['state'], 'queued')
        self.assertEqual(self.store.claim(['live'])['id'], ident)            # second attempt; power is cut again
        summary = service.auto_recover(self.store)
        self.assertEqual((summary['requeued'], summary['left_blocked']), ([], [ident]))
        self.assertEqual(self.store.job(ident)['state'], 'blocked')           # never a third attempt

    def test_a_photo_stopped_by_the_deadline_gets_one_more_attempt_during_the_session(self):
        ident = self.enqueue()
        self.store.claim(['live'])
        self.store.finish(ident, 'blocked', None, 'Whole-attempt deadline exceeded; returned diagnostics preserved')
        self.assertEqual(service.requeue_soft(self.store), [ident])
        self.store.claim(['live'])
        self.store.finish(ident, 'blocked', None, 'Whole-attempt deadline exceeded; returned diagnostics preserved')
        self.assertEqual(service.requeue_soft(self.store), [])

    def block(self, ident, error='Host RAM guard crossed; client stopped; server cancellation UNCONFIRMED'):
        self.store.claim(['live'])
        self.store.finish(ident, 'blocked', None, error)

    def test_a_photo_stopped_by_a_busy_core_io_is_read_again_later_when_memory_is_free(self):
        # 1.6.5: a memory-guard stop is retried whenever the Core I/O has room, with no attempt limit
        ident = self.enqueue()
        self.block(ident)
        busy, quiet = (lambda: 1.0), (lambda: 3.5)
        self.assertEqual(service.requeue_soft(self.store, available=busy), [])          # robot walking
        self.assertEqual(service.requeue_soft(self.store, available=quiet), [ident])    # at rest
        for _ in range(service.LATE_RETRY_LIMIT + 2):
            self.block(ident)
            self.assertEqual(service.requeue_soft(self.store, available=quiet), [ident])
        self.assertEqual(self.store.job(ident)['state'], 'queued')

    def test_late_attempts_stop_at_the_limit(self):
        ident = self.enqueue()
        for _ in range(service.LATE_RETRY_LIMIT):
            self.block(ident, 'Whole-attempt deadline exceeded; returned diagnostics preserved')
            later = self.store.job(ident)['updated'] + 700
            service.requeue_soft(self.store, clock=lambda: later, available=lambda: 8.0)
        self.assertEqual(self.store.job(ident)['state'], 'blocked')
        self.assertEqual(self.store.job(ident)['attempts'], service.LATE_RETRY_LIMIT)

    def test_other_errors_and_power_cuts_are_not_retried_late(self):
        ident = self.enqueue()
        self.block(ident, 'Reader error: something else')
        self.assertEqual(service.requeue_soft(self.store, clock=lambda: 1e12, available=lambda: 8.0), [])

    def test_memory_log_lines(self):
        service.log_memory(self.root, clock=lambda: 0, available=lambda: 3.31)
        service.log_memory(self.root, clock=lambda: 60, available=lambda: 1.2)
        lines = (self.root / 'memory.csv').read_text().splitlines()
        self.assertEqual([l.split(',')[:2] for l in lines], [['1970-01-01T00:00:00Z', '3.31'], ['1970-01-01T00:01:00Z', '1.20']])

    def test_a_clean_queue_is_left_alone(self):
        ident = self.enqueue()
        summary = service.auto_recover(self.store)
        self.assertEqual((summary['interrupted'], summary['requeued'], summary['halt_cleared']), (0, [], None))
        self.assertEqual(self.store.job(ident)['state'], 'queued')

    def test_payload_credential_file(self):
        path = self.root / 'payload_guid_and_secret'
        path.write_text('a0fb4885-fcc8-40a9-926c-4f21929ad32d\nSECRET-VALUE\n')
        self.assertEqual(service.payload_credential(path), {'payload_guid': 'a0fb4885-fcc8-40a9-926c-4f21929ad32d',
                                                            'payload_secret': 'SECRET-VALUE'})
        self.assertIsNone(service.payload_credential(self.root / 'missing'))
        path.write_text('only-one-line\n')
        self.assertIsNone(service.payload_credential(path))

    def test_saved_account_must_be_private(self):
        path = self.root / 'robot_account.json'
        path.write_text(json.dumps({'robot': '192.168.50.3', 'username': 'reader', 'password': 'pw'}))
        os.chmod(str(path), 0o644)
        self.assertIsNone(service.saved_account(path))
        os.chmod(str(path), 0o600)
        self.assertEqual(service.saved_account(path, '192.168.50.3'), {'username': 'reader', 'password': 'pw'})
        self.assertIsNone(service.saved_account(path, '10.0.0.9'))

    def test_boot_waits_for_a_robot_that_is_off_and_restarts_ended_sessions(self):
        config = self.root / 'config/local.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'robot': '192.168.50.3'}))
        clock = [0.0]
        boot = service.Boot(self.root, self.store.root, config, user=__import__('pwd').getpwuid(os.getuid()).pw_name,
                            model=False, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        online, sessions, states = [False, False, True, True, True], [], []
        original = boot.status

        def status(state, **detail):
            states.append(state)
            original(state, **detail)
            if len(sessions) >= 2:
                boot.stopping = True

        def run_session(name, credential):
            sessions.append((name, sorted(credential)))
            clock[0] += 5                        # the session ended at once (robot rejected us, or went away)
            return 3
        with patch.object(service, 'reachable', side_effect=lambda host: online.pop(0) if online else True), \
                patch.object(service, 'credential_sources', return_value=[('payload', {'payload_guid': 'g', 'payload_secret': 's'})]), \
                patch.object(boot, 'run_session', side_effect=run_session), patch.object(boot, 'status', side_effect=status), \
                patch('signal.signal'):
            boot.loop()
        self.assertEqual(states[:2], ['waiting_for_robot', 'waiting_for_robot'])
        self.assertEqual(sessions, [('payload', ['payload_guid', 'payload_secret'])] * 2)
        self.assertIn('restarting', states)
        self.assertEqual(boot.failures, 2)
        self.assertEqual(states[-1], 'stopped')

    def test_boot_reports_a_missing_login_instead_of_looping_on_the_robot(self):
        config = self.root / 'config/local.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'robot': '192.168.50.3'}))
        clock = [0.0]
        boot = service.Boot(self.root, self.store.root, config, user=__import__('pwd').getpwuid(os.getuid()).pw_name,
                            model=False, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        seen = []

        def status(state, **detail):
            seen.append(state)
            boot.stopping = True
        with patch.object(service, 'credential_sources', return_value=[]), patch.object(boot, 'status', side_effect=status), \
                patch.object(service, 'reachable', side_effect=AssertionError('robot must not be contacted')), patch('signal.signal'):
            boot.loop()
        self.assertEqual(seen[0], 'no_credential')

    def test_status_report_reads_like_a_sentence(self):
        from mission_inspection import service_report
        config = self.root / 'local.json'
        config.write_text(json.dumps({'robot': '192.168.50.3'}))
        text = service_report.status(self.store.root, config)
        self.assertIn('NOT INSTALLED', text)
        service.write_status(self.store.root, 'boot', 'waiting_for_robot', robot='192.168.50.3')
        self.enqueue()
        text = service_report.status(self.store.root, config)
        self.assertIn('WAITING FOR THE ROBOT at 192.168.50.3', text)
        self.assertIn('1 received | 0 read | 1 waiting', text)


class WorkerContext(unittest.TestCase):
    def test_asset_id_comes_from_the_missions_own_metadata_record(self):
        from mission_inspection import worker
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'spool', disk_reserve=0)
            base = {'action_name': 'Inspection5', 'group_name': '2026-11-19T185619Z_OC19FinalPilotTest', 'channel': 'metadata'}
            store.record('robot:10', 'metadata', dict(base, channel='robot-state', associated_metadata={'metadata': {'data': {'battery': 94}}}))
            store.record('robot:11', 'metadata', dict(base, associated_metadata={'metadata': {'data': {
                'custom_metadata': [], 'element_id': '96c0717e', 'mission_id': 'c3d9327e', 'asset_id': 'ASHCROFT_550F'}}}))
            store.record('robot:12', 'metadata', dict(base, action_name='Inspection4', associated_metadata={'metadata': {'data': {'asset_id': 'OTHER'}}}))
            job = {'metadata': {'action_name': 'Inspection5', 'group_name': base['group_name'], 'channel': 'spot-cam-ptz'}}
            context = worker.asset_context(store, job, wait=0)
            self.assertEqual((context['asset_id'], context['element_id'], context['channel']), ('ASHCROFT_550F', '96c0717e', 'spot-cam-ptz'))
            job['metadata']['action_name'] = 'Inspection9'
            waits = []
            context = worker.asset_context(store, job, wait=3, sleep=lambda s: waits.append(s) or time.sleep(1.01))
            self.assertIsNone(context['asset_id'])
            self.assertTrue(waits)

    def test_collector_does_not_queue_mission_snapshots(self):
        from mission_inspection import collector
        from types import SimpleNamespace as N
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'spool', disk_reserve=0)
            items = [(1, 'image', b'\xff\xd8\xffone\xff\xd9', {'action_name': 'Interrupt Mission 1', 'channel': 'frontleft_fisheye_image'}),
                     (2, 'image', b'\xff\xd8\xfftwo\xff\xd9', {'action_name': 'Inspection1', 'channel': 'spot-cam-ptz'}),
                     (3, 'metadata', None, {'action_name': 'Inspection1', 'channel': 'metadata'})]
            client = N(query_max_capture_id=lambda timeout=None: 3,
                       query_stored_captures=lambda q, timeout=None: N(results=[N(data_id=N(id=i[0]), item=i) for i in items]))
            c = collector.Poller(store, client, lambda **kw: N(action_ids=[]), 'robot', decoder=lambda record: record.item)
            store.set(c.key, 0)
            c.semantics = 'exclusive'
            self.assertEqual(c.once(), 1)
            jobs = store.jobs(10)
            self.assertEqual([j['metadata']['action_name'] for j in jobs], ['Inspection1'])
            self.assertEqual(store.get(c.key), 3)


if __name__ == '__main__':
    unittest.main()


class MissionReview20261205(unittest.TestCase):
    """Findings of the 5 Dec review of the OC-RBT671-02/07/13/16 missions."""

    def test_a_lone_mains_voltage_is_not_read(self):
        from mission_inspection import hybrid
        row = {'instrument': 'display', 'reader': 'display_text', 'status': 'ok', 'value': 480.0, 'unit': 'V',
               'readings': [{'value': 480.0, 'unit': 'V', 'label': 'Display value 1', 'text': '480'}], 'reasons': []}
        hybrid.check_display_fields(row, {})
        self.assertEqual(row['status'], 'needs_review')
        self.assertIsNone(row['value'])
        self.assertIn('mains voltage', row['reasons'][0])

    def test_a_drive_screen_with_voltage_and_other_values_is_still_read(self):
        from mission_inspection import hybrid
        row = {'instrument': 'display', 'reader': 'display_text', 'status': 'ok', 'value': 18.39, 'unit': 'A',
               'readings': [{'value': 18.39, 'unit': 'A', 'label': 'Amps', 'text': '18.39'},
                            {'value': 480.0, 'unit': 'V', 'label': 'Out Vlts', 'text': '480'}], 'reasons': []}
        hybrid.check_display_fields(row, {})
        self.assertEqual(row['status'], 'ok')

    def test_vlts_is_volts(self):
        from gauge_reader import display
        self.assertEqual(display.unit_of('Vlts', attached=True), 'V')

    def test_listed_fields_are_not_called_missing_because_of_a_garbled_label(self):
        from mission_inspection import hybrid
        row = {'instrument': 'display', 'reader': 'display_text', 'status': 'ok', 'value': 2930.0, 'unit': 'rpm',
               'readings': [{'value': 2930.0, 'unit': 'rpm', 'label': 'AUTOR', 'text': '2930'},
                            {'value': 49.4, 'unit': 'Hz', 'label': 'AUTOR', 'text': '49.4'},
                            {'value': 66.5, 'unit': 'A', 'label': None, 'text': '66.5'}], 'reasons': []}
        hint = {'quantities': ['speed', 'frequency', 'current'],
                'fields': [{'name': 'Speed', 'unit': 'rpm', 'lo': 0.0, 'hi': 3600.0},
                           {'name': 'Frequency', 'unit': 'Hz', 'lo': 0.0, 'hi': 60.0, 'decimals': 1},
                           {'name': 'Current', 'unit': 'A', 'lo': 0.0, 'hi': 400.0, 'decimals': 1}]}
        self.assertEqual(hybrid.check_display_fields(row, hint), [])
        self.assertEqual(row['status'], 'ok')
