"""1.0.1: fixes from the 2026-11-19 robot missions."""
import json
import tempfile
import unittest
from pathlib import Path

from mission_inspection import vlm
from mission_inspection.service_report import service_line

GIB = vlm.GIB
try:
    import cv2  # noqa: F401
    from mission_inspection.hybrid import check_display_fields
    VISION = True
except ImportError:
    VISION = False


class StatusFreshness(unittest.TestCase):
    def test_old_boot_stamp_with_live_session_is_running(self):
        now = 10000.0
        boot = {'state': 'session_running', 'at': now - 21 * 60, 'credential': 'payload'}
        session = {'state': 'running', 'at': now - 3, 'since': now - 21 * 60}
        self.assertTrue(service_line(boot, session, now).startswith('RUNNING'))

    def test_both_stamps_old_is_stopped(self):
        now = 10000.0
        self.assertTrue(service_line({'state': 'session_running', 'at': now - 600},
                                     {'state': 'running', 'at': now - 600}, now).startswith('STOPPED'))


class ModelChoice(unittest.TestCase):
    def test_2b_after_a_mission_4b_after_a_fresh_boot(self):
        both = ['4b', '2b']
        self.assertEqual(vlm.choose(int(5.3 * GIB), both), '2b')     # measured after a mission
        self.assertEqual(vlm.choose(int(9.7 * GIB), both), '4b')     # measured after a power cycle
        self.assertEqual(vlm.choose(int(9.7 * GIB), both, prefer='2b'), '2b')

    def test_no_auto_remove_so_a_crash_log_survives(self):
        args = vlm.run_args('2b', '/m', 'img', 1000, 1000)
        self.assertNotIn('--rm', args)


class Docker(object):
    def __init__(self):
        self.calls, self.running = [], 'true'

    def __call__(self, *args, timeout=60):
        self.calls.append(list(args))
        if args[0] == 'logs':
            return 0, 'llama server: out of memory'
        if args[0] == 'inspect':
            return 0, self.running
        return 0, ''


class BrokerLogs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dir = root / 'vlm'
        self.dir.mkdir()
        models = root / 'models'
        for key in ('2b', '4b'):
            folder, weights, projector, _ = vlm.MODELS[key]
            (models / folder).mkdir(parents=True)
            (models / folder / weights).write_bytes(b'x')
            (models / folder / projector).write_bytes(b'x')
        self.now, self.free, self.up = [1000.0], [6.0 * GIB], [True]
        self.docker = Docker()
        self.broker = vlm.Broker(self.dir, model_root=str(models), docker=self.docker, uid=1000, gid=1000,
                                 memory=lambda: self.free[0], health=lambda: self.up[0], clock=lambda: self.now[0],
                                 groups=[1000])

    def tearDown(self):
        self.tmp.cleanup()

    def request(self):
        (self.dir / 'request.json').write_text(json.dumps({'model': '2b', 'heartbeat': self.now[0]}))

    def test_memory_stop_keeps_the_model_log(self):
        self.request()
        self.broker.tick()
        self.broker.tick()
        self.assertTrue(self.broker.ready)
        self.free[0] = 1.0 * GIB
        self.request()
        self.broker.tick()
        logs = list((self.dir / vlm.LOG_DIR_NAME).glob('*.log'))
        self.assertEqual(len(logs), 1)
        self.assertIn('free memory fell', logs[0].read_text())
        self.assertIn('out of memory', logs[0].read_text())

    def test_a_dead_server_is_noticed_and_its_log_kept(self):
        self.request()
        self.broker.tick()
        self.broker.tick()
        self.up[0], self.docker.running = False, 'false'
        self.request()
        self.broker.tick()
        state = json.loads((self.dir / 'state.json').read_text())
        self.assertEqual(state['state'], 'failed')
        self.assertIn('stopped unexpectedly', state['detail'])
        self.assertEqual(len(list((self.dir / vlm.LOG_DIR_NAME).glob('*.log'))), 1)


class ScaleStrays(unittest.TestCase):
    def test_stray_end_number_is_dropped_regular_scales_kept(self):
        from gauge_reader.scale import _drop_off_step
        values = lambda vs: [a['value'] for a in _drop_off_step([{'value': float(v)} for v in vs])]
        self.assertEqual(values([10] + list(range(50, 551, 50))), list(range(50, 551, 50)))
        self.assertEqual(values([-30, -20, -10, 0, 20, 40, 60, 80, 100]), [-30, -20, -10, 0, 20, 40, 60, 80, 100])
        self.assertEqual(values(range(0, 161, 20)), list(range(0, 161, 20)))
        self.assertEqual(values([10, 50, 100, 150, 200]), [10, 50, 100, 150, 200])


def _field(label, text, unit, status='ok'):
    value = float(text)
    return {'label': label, 'text': text, 'value': value if status == 'ok' else None,
            'candidate_value': None if status == 'ok' else value, 'unit': unit, 'status': status}


HYGRO = {'family': 'display', 'quantities': ['temperature', 'pressure']}


@unittest.skipUnless(VISION, 'vision libraries not installed')
class DisplayChecks(unittest.TestCase):
    def test_missing_pressure_turns_read_into_review(self):
        # Inspection 6, 2026-11-19 23:25: READ with dew point and temperature, pressure not found
        row = {'instrument': 'display', 'status': 'ok', 'value': -143.6, 'candidate_value': None,
               'reasons': [], 'readings': [_field('Dew', '-143.6', '°F'), _field('Display value 2', '65.6', '°F')]}
        missing = check_display_fields(row, HYGRO)
        self.assertEqual(missing, ['pressure'])
        self.assertEqual(row['status'], 'needs_review')
        self.assertIsNone(row['value'])
        self.assertEqual(row['readings'][1]['label'], 'Temperature')
        self.assertIn('pressure', row['reasons'][0])

    def test_all_three_read_stays_read_without_contradictory_note(self):
        # Inspection 6, 2026-11-20 00:16: OCR and Qwen3-VL 2B agree on all three
        row = {'instrument': 'display', 'reader': 'hybrid_display', 'status': 'ok',
               'reasons': ['Independent readings of the display do not agree on every digit, or a digit is uncertain',
                           'Every value was read identically by OCR and by the local model'],
               'readings': [_field('Dew Point', '-144.2', '°F'), _field('Temperature', '64.9', '°F'),
                            _field('Pressure', '106.7', 'PSI')]}
        self.assertEqual(check_display_fields(row, HYGRO), [])
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(row['reasons'], ['Every value was read identically by OCR and by the local model'])

    def test_junk_labels_and_unitless_duplicate_are_removed(self):
        # Inspection3, 2026-11-20 00:11: 'Dew -165.8 °F; pew -165.8; Display value 3 65.4 °F'
        row = {'instrument': 'display', 'status': 'needs_review', 'reasons': [],
               'readings': [_field('Dew', '-165.8', '°F', 'needs_review'), _field('pew', '-165.8', None, 'needs_review'),
                            _field('-165.8-8F', '65.4', '°F', 'needs_review')]}
        check_display_fields(row, HYGRO)
        self.assertEqual([f['label'] for f in row['readings']], ['Dew', 'Temperature'])
        self.assertEqual([f['field_id'] for f in row['readings']], ['field-1', 'field-2'])
        self.assertIn('pressure', row['reasons'][0])

    def test_dials_are_untouched(self):
        row = {'instrument': 'dial', 'status': 'ok', 'readings': [{'label': 'x1', 'value': 1.0}]}
        self.assertEqual(check_display_fields(row, {'quantities': ['pressure']}), [])
        self.assertEqual(row['readings'][0]['label'], 'x1')


class OneRetry(unittest.TestCase):
    def test_a_dropped_answer_is_asked_again_once_on_2b(self):
        try:
            from mission_inspection.hybrid import Hybrid
        except ImportError:
            self.skipTest('vision libraries not installed')

        class Model(object):
            def __init__(self):
                self.calls, self.prefers = 0, []

            def acquire(self, deadline, prefer=None):
                self.prefers.append(prefer)
                return '2b'

            def ask(self, jpeg, prompt, timeout, max_tokens=512):
                self.calls += 1
                if self.calls == 1:
                    raise vlm.Unavailable('Model request failed: RemoteDisconnected')
                return {'readings': []}, {'seconds': 40.0, 'model': 'Qwen3-VL 2B'}

            def release(self):
                pass
        with tempfile.TemporaryDirectory() as tmp:
            model = Model()
            h = Hybrid(Path(tmp), settings={}, vlm_client=model)
            h._crop = lambda *a: (b'\xff\xd8', [0, 0, 1, 1])
            import time
            h.deadline = time.monotonic() + 400
            answer, note = h._ask(None, {}, {}, {}, 'display')
        self.assertEqual(model.calls, 2)
        self.assertEqual(model.prefers, [None, '2b'])
        self.assertTrue(note['used'])
        self.assertIn('RemoteDisconnected', note['retried'])


if __name__ == '__main__':
    unittest.main()
