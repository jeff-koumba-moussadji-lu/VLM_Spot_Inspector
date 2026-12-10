"""1.6.2: drive keypad screens read row by row and confirmed by motor physics (gauge_reader/keypad.py).
1.6.4: keypad also for rows listing speed and frequency as quantities; late retries at the start headroom."""
import unittest

from gauge_reader import keypad
from mission_inspection import gauge_adapter, hybrid, service

SPECS = [{'name': 'Speed', 'unit': 'rpm', 'lo': 0, 'hi': 3600},
         {'name': 'Frequency', 'unit': 'Hz', 'lo': 0, 'hi': 60, 'decimals': 1},
         {'name': 'Current', 'unit': 'A', 'lo': 0, 'hi': 400, 'decimals': 1}]


def screen(*rows):
    return {'rows': [{'text': t, 'votes': v, 'prob': p, 'unit': u, 'box': None} for t, u, v, p in rows]}


def status(fields):
    return {f['unit']: (f['status'], f['text']) for f in fields}


class Decide(unittest.TestCase):
    def test_two_pole_motor_is_read(self):
        fields, reasons, motor = keypad.decide(screen(('2757', 'rpm', 6, .99), ('46.1', 'Hz', 6, .95), ('48.2', 'A', 6, .87)), SPECS)
        self.assertTrue(motor)
        self.assertEqual(status(fields), {'rpm': ('ok', '2757'), 'Hz': ('ok', '46.1'), 'A': ('ok', '48.2')})
        self.assertEqual([f['label'] for f in fields], ['Speed', 'Frequency', 'Current'])

    def test_four_and_six_pole_motors(self):
        for rpm, hz in (('1270', '42.5'), ('916', '46.1'), ('1427', '48.0')):
            fields, _, motor = keypad.decide(screen((rpm, 'rpm', 6, .9), (hz, 'Hz', 6, .9), ('80.2', 'A', 6, .9)), SPECS)
            self.assertTrue(motor, (rpm, hz))

    def test_a_misread_digit_breaks_the_ratio(self):
        fields, reasons, motor = keypad.decide(screen(('2757', 'rpm', 6, .99), ('48.1', 'Hz', 6, .95), ('48.2', 'A', 6, .9)), SPECS)
        self.assertFalse(motor)
        self.assertEqual({s for s, _ in status(fields).values()}, {'needs_review'})
        self.assertTrue(any('do not agree with a motor' in r for r in reasons))

    def test_lost_decimal_point_restored_only_when_physics_holds(self):
        fields, reasons, motor = keypad.decide(screen(('2795', 'rpm', 6, .99), ('471', 'Hz', 6, .9), ('61.1', 'A', 6, .9)), SPECS)
        self.assertTrue(motor)
        self.assertEqual(status(fields)['Hz'], ('ok', '47.1'))
        self.assertTrue(any('digits 471' in r for r in reasons))
        fields, _, motor = keypad.decide(screen(('2795', 'rpm', 6, .99), ('521', 'Hz', 6, .9), ('61.1', 'A', 6, .9)), SPECS)
        self.assertFalse(motor)

    def test_stopped_drive(self):
        fields, _, motor = keypad.decide(screen(('0', 'rpm', 6, .3), ('0.0', 'Hz', 6, .9), ('0.0', 'A', 6, .9)), SPECS)
        self.assertTrue(motor)
        self.assertEqual(status(fields), {'rpm': ('ok', '0'), 'Hz': ('ok', '0.0'), 'A': ('ok', '0.0')})
        fields, _, _ = keypad.decide(screen(('0', 'rpm', 6, .3), ('0.0', 'Hz', 6, .9), ('12.4', 'A', 6, .9)), SPECS)
        self.assertEqual(status(fields)['A'][0], 'needs_review')      # current on a stopped drive: not believed

    def test_current_needs_votes_and_confidence(self):
        base = (('2757', 'rpm', 6, .99), ('46.1', 'Hz', 6, .95))
        self.assertEqual(status(keypad.decide(screen(*base, ('48.2', 'A', 4, .9)), SPECS)[0])['A'][0], 'needs_review')
        self.assertEqual(status(keypad.decide(screen(*base, ('48.2', 'A', 6, .6)), SPECS)[0])['A'][0], 'needs_review')
        self.assertEqual(status(keypad.decide(screen(*base, ('482', 'A', 6, .9)), SPECS)[0])['A'][0], 'needs_review')

    def test_speed_needs_four_votes(self):
        fields, _, motor = keypad.decide(screen(('2757', 'rpm', 3, .99), ('46.1', 'Hz', 6, .95), ('48.2', 'A', 6, .9)), SPECS)
        self.assertTrue(motor)
        self.assertEqual(status(fields)['rpm'][0], 'needs_review')

    def test_out_of_range_is_not_read(self):
        specs = [dict(SPECS[0], hi=1800), SPECS[1], SPECS[2]]
        fields, _, _ = keypad.decide(screen(('2757', 'rpm', 6, .99), ('46.1', 'Hz', 6, .95), ('48.2', 'A', 6, .9)), specs)
        self.assertEqual(status(fields)['rpm'][0], 'needs_review')

    def test_units_not_read_take_the_listed_order(self):
        fields, _, motor = keypad.decide(screen(('2757', None, 6, .99), ('46.1', 'Hz', 6, .95), ('48.2', None, 6, .9)), SPECS)
        self.assertTrue(motor)
        self.assertEqual(status(fields)['rpm'], ('ok', '2757'))
        # a read unit that contradicts the order: no guessing
        fields, reasons, _ = keypad.decide(screen(('2757', 'Hz', 6, .99), ('46.1', None, 6, .95)), SPECS)
        self.assertNotIn('rpm', status(fields))

    def test_only_drive_screens(self):
        self.assertTrue(keypad.applies(SPECS))
        self.assertFalse(keypad.applies([{'name': 'SP', 'unit': '%'}, {'name': 'Current', 'unit': 'A'}]))
        self.assertFalse(keypad.applies([]))


class Row(unittest.TestCase):
    def test_fields_keep_their_own_status(self):
        result = {'instrument': 'display', 'status': 'needs_review', 'version': 'keypad-1', 'confidence': .5,
                  'fields': [{'label': 'Speed', 'value': 2757.0, 'text': '2757', 'unit': 'rpm', 'status': 'ok'},
                             {'label': 'Current', 'value': 48.2, 'text': '48.2', 'unit': 'A', 'status': 'needs_review'}]}
        row = gauge_adapter.build_row(result, False)
        self.assertEqual(row['status'], 'needs_review')
        self.assertEqual([(f['status'], f['value'], f['candidate_value']) for f in row['readings']],
                         [('ok', 2757.0, None), ('needs_review', None, 48.2)])
        self.assertEqual(row['readings'][0]['method'], 'keypad_rows')

    def test_other_readers_unchanged(self):
        result = {'instrument': 'display', 'status': 'ok', 'fields': [{'value': 12.0, 'text': '12', 'unit': 'bar'}]}
        row = gauge_adapter.build_row(result, False)
        self.assertEqual((row['readings'][0]['status'], row['readings'][0]['method']), ('ok', 'display_text'))


class MainsVoltage(unittest.TestCase):
    def test_accepted_480v_inside_a_review_photo_is_demoted(self):
        row = {'instrument': 'display', 'status': 'needs_review', 'value': None, 'candidate_value': 480.0,
               'readings': [{'label': 'Display value 1', 'value': 480.0, 'candidate_value': None, 'unit': 'V',
                             'status': 'ok', 'text': '480', 'method': 'display_text'}], 'reasons': ['Listed but not found']}
        hybrid.check_display_fields(row, {})
        f = row['readings'][0]
        self.assertEqual((f['status'], f['value'], f['candidate_value']), ('needs_review', None, 480.0))
        self.assertTrue(row['reasons'][0].startswith('Only a mains voltage was read (480 V)'))


class Choice(unittest.TestCase):
    def reader(self, kp):
        h = hybrid.Hybrid.__new__(hybrid.Hybrid)
        h.keypad = type('K', (), {'applies': staticmethod(keypad.applies), 'read': staticmethod(lambda *a, **k: kp)})
        h.ocr = None
        return h

    def kp(self, status, n):
        return {'status': status, 'version': 'keypad-1', 'fields': [{'text': '1', 'unit': 'rpm', 'status': status}] * n}

    def test_confirmed_keypad_replaces_generic(self):
        generic = {'status': 'ok', 'fields': [{'text': '480', 'unit': 'V'}]}
        out = self.reader(self.kp('ok', 3))._keypad(None, {'fields': SPECS}, generic)
        self.assertEqual(out['version'], 'keypad-1')
        self.assertEqual(out['generic']['status'], 'ok')

    def test_accepted_generic_kept_against_unconfirmed_keypad(self):
        generic = {'status': 'ok', 'fields': [{'text': '2930', 'unit': 'rpm'}]}
        out = self.reader(self.kp('needs_review', 3))._keypad(None, {'fields': SPECS}, generic)
        self.assertIs(out, generic)
        self.assertEqual(out['keypad']['status'], 'needs_review')

    def test_unconfirmed_keypad_used_when_it_has_more_values(self):
        generic = {'status': 'needs_review', 'fields': [{'text': '2930', 'unit': 'rpm'}]}
        self.assertEqual(self.reader(self.kp('needs_review', 3))._keypad(None, {'fields': SPECS}, generic)['version'], 'keypad-1')
        generic = {'status': 'needs_review', 'fields': [{'text': '2930', 'unit': 'rpm'}, {'text': '1', 'unit': 'Hz'}]}
        self.assertIs(self.reader(self.kp('needs_review', 1))._keypad(None, {'fields': SPECS}, generic), generic)

    def test_not_a_drive_screen(self):
        generic = {'status': 'needs_review', 'fields': []}
        self.assertIs(self.reader(self.kp('ok', 3))._keypad(None, {'fields': [{'unit': '%'}]}, generic), generic)

    def test_reader_error_keeps_generic(self):
        generic = {'status': 'needs_review', 'fields': []}
        out = self.reader({'error': 'ValueError: x'})._keypad(None, {'fields': SPECS}, generic)
        self.assertIs(out, generic)
        self.assertIn('Keypad reader skipped (ValueError: x)', out['reasons'])

    def test_model_not_asked_when_confirmed(self):
        h = hybrid.Hybrid.__new__(hybrid.Hybrid)
        self.assertIsNone(h._model_kind({'instrument': 'display', 'status': 'ok'}, {'version': 'keypad-1'}, {}))
        self.assertEqual(h._model_kind({'instrument': 'display', 'status': 'needs_review'}, {'version': 'keypad-1'}, {}), 'display')
        self.assertEqual(h._model_kind({'instrument': 'display', 'status': 'ok'}, {}, {}), 'display')


if __name__ == '__main__':
    unittest.main()


class V164(unittest.TestCase):
    def test_late_retry_runs_on_a_shared_core_io(self):
        self.assertLessEqual(service.LATE_RETRY_MEMORY, 2.5)      # OC-RBT671-07-00 idles at 2.5 GiB (9 Dec)
        self.assertGreaterEqual(service.LATE_RETRY_MEMORY, 2.0)   # never below the worker's start headroom

    def test_quantities_switch_the_keypad_reader_on(self):
        specs = hybrid.keypad_specs({'quantities': ['speed', 'frequency', 'current']})
        self.assertEqual([(s['name'], s['unit']) for s in specs], [('Speed', 'rpm'), ('Frequency', 'Hz'), ('Current', 'A')])
        self.assertTrue(keypad.applies(specs))
        self.assertEqual(hybrid.keypad_specs({'quantities': ['speed', 'frequency']})[1]['decimals'], 1)
        self.assertEqual(hybrid.keypad_specs({'quantities': ['pressure']}), [])
        self.assertIs(hybrid.keypad_specs({'fields': SPECS, 'quantities': ['speed', 'frequency']}), SPECS)
