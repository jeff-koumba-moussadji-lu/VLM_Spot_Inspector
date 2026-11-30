"""Display reader and instrument router on drawn screens: code-path tests, never an accuracy claim."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import cv2  # noqa: F401
    import numpy as np
    from gauge_reader import display, ocr, router
    import gauge_fixture
    VISION = True
except ImportError:
    VISION = False

from mission_inspection.gauge_adapter import build_row


@unittest.skipUnless(VISION, 'OpenCV is not installed; run INSTALL_VISION.sh')
class DisplayText(unittest.TestCase):
    def line(self, text, x=0, y=0, h=20):
        w = 12 * len(text)
        return {'text': text, 'score': 0.95, 'box': [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
                'chars': [], 'char_boxes': [], 'char_scores': []}

    def test_numbers_units_and_things_that_are_not_readings(self):
        self.assertEqual(display.parse_number('893.45'), (893.45, '893.45', None))
        self.assertEqual(display.parse_number('45.0Hz'), (45.0, '45.0', 'Hz'))
        self.assertEqual(display.parse_number('0.60MPa'), (0.6, '0.60', 'MPa'))
        self.assertEqual(display.parse_number('10.0C')[2], '°C')
        self.assertEqual(display.parse_number('O.5')[0], 0.5)         # a digit look-alike beside real digits
        self.assertIsNone(display.parse_number('O.OO'))               # letters alone are never turned into a number
        for not_a_reading in ('11:07', '10:39P', 'PB1A-VFD13', '2026-11-16', 'F41', 'Menu', '480VOLT1'):
            self.assertIsNone(display.parse_number(not_a_reading), not_a_reading)
        self.assertIsNone(display.unit_of('A'))                       # a lone letter is not a unit ...
        self.assertEqual(display.unit_of('A', attached=True), 'A')    # ... unless it stands beside a number
        self.assertEqual(display.unit_of('LPM'), 'L/min')
        self.assertIsNone(display.unit_of('H'))

    def test_a_number_glued_to_its_label_becomes_its_own_token(self):
        tokens = display.tokens_from_lines([self.line('PV10.0C'), self.line('BORON=0.010PPB', y=40),
                                            self.line('PB1A-VFD13..45.0Hz', y=80), self.line('11:07 a.m.', y=120)])
        texts = [t['text'] for t in tokens]
        self.assertEqual(texts[:4], ['PV', '10.0C', 'BORON', '0.010PPB'])
        fields = display.find_fields(tokens)
        self.assertEqual(sorted(f['digits'] for f in fields), ['0.010', '10.0'])   # tag and clock are not readings

    def test_unit_at_the_left_of_the_row_and_unit_from_the_label(self):
        big = lambda text, y: {'text': text, 'score': 0.99, 'box': [[400, y], [560, y], [560, y + 60], [400, y + 60]]}
        small = lambda text, x, y: {'text': text, 'score': 0.97, 'box': [[x, y], [x + 14 * len(text), y], [x + 14 * len(text), y + 24], [x, y + 24]]}
        tokens = [small('Motor', 20, 0), small('speed', 100, 0), small('rpm', 20, 34), big('893.45', 0),
                  small('Output', 20, 80), small('frequency', 110, 80), small('Hz', 20, 114), big('45.00', 80),
                  small('Motor', 20, 160), small('current', 100, 160), big('45.29', 160)]
        fields = display.find_fields(tokens)
        self.assertEqual([(f['digits'], f['unit'], f['unit_from']) for f in fields],
                         [('893.45', 'rpm', 'row_left'), ('45.00', 'Hz', 'row_left'), ('45.29', 'A', 'label')])
        self.assertEqual(fields[1]['label'], 'Output frequency')

    def test_commissioned_fields_are_required_and_keep_their_approved_unit(self):
        read = [{'label': 'Motor speed usec', 'unit': 'rpm', 'digits': '893.45', 'value': 893.45, 'confidence': 1.0},
                {'label': 'Motor current', 'unit': None, 'digits': '45.29', 'value': 45.29, 'confidence': 1.0},
                {'label': 'Clock', 'unit': None, 'digits': '7', 'value': 7.0, 'confidence': 1.0}]
        expected = [{'label': 'Motor speed used', 'unit': 'rpm'}, {'label': 'Output frequency', 'unit': 'Hz'},
                    {'label': 'Motor current', 'unit': 'A'}]
        kept, missing = display.apply_template(read, expected)
        self.assertEqual([(f['label'], f['unit'], f['digits']) for f in kept],
                         [('Motor speed used', 'rpm', '893.45'), ('Motor current', 'A', '45.29')])
        self.assertEqual(missing, ['Output frequency'])

    def test_drawn_screen_is_read_routed_and_marked(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        image = gauge_fixture.render_display()
        result = router.read_instrument(image)
        self.assertEqual(result['instrument'], 'display')
        self.assertEqual(result['routing']['instrument'], 'display')
        self.assertEqual([(f['text'], f['unit']) for f in result['fields']],
                         [('893.45', 'rpm'), ('45.00', 'Hz'), ('45.29', 'A')])
        self.assertEqual(result['status'], 'ok', result['reasons'])
        row = build_row(result, False)
        self.assertEqual((row['reader'], row['status'], row['value'], row['unit']), ('display_text', 'ok', 893.45, 'rpm'))
        self.assertEqual([r['value'] for r in row['readings']], [893.45, 45.0, 45.29])
        self.assertEqual(row['readings'][1]['label'].replace(' ', '').lower(), 'outputfrequency')
        from gauge_reader import annotate
        marked = annotate.draw_display(image, result)
        self.assertGreater(marked.shape[0], 0)
        template = display.template_from(result)
        other = gauge_fixture.render_display(rows=(('Motor speed used', 'rpm', '1776.26'), ('Output frequency', 'Hz', '60.00'),
                                                   ('Motor current', 'A', '13.44')))
        again = router.read_instrument(other, template=template)
        self.assertEqual((again['status'], [f['text'] for f in again['fields']]), ('ok', ['1776.26', '60.00', '13.44']))
        more = {'fields': template['fields'] + [{'label': 'DC voltage', 'unit': 'V'}]}
        incomplete = router.read_instrument(other, template=more)
        self.assertEqual(incomplete['status'], 'needs_review')
        self.assertIn('DC voltage', incomplete['reasons'][0])
        self.assertIsNone(build_row(incomplete, True)['value'])

    def test_a_dial_is_not_read_as_a_display_and_nothing_is_read_from_nothing(self):
        if ocr.self_test().get('ready') is not True:
            self.skipTest('bundled text recognition is not installed')
        dial, _, _ = gauge_fixture.render(6.3)
        result = router.read_instrument(dial)
        self.assertEqual((result['instrument'], result['routing']['decision']), ('dial', 'graduation_marks'))
        self.assertAlmostEqual(result['value'], 6.3, delta=0.2)
        blank = np.full((1080, 1920, 3), 96, dtype=np.uint8)
        nothing = router.read_instrument(blank)
        self.assertIsNone(nothing['instrument'])
        self.assertEqual((nothing['status'], nothing['value']), ('unreadable', None))
        row = build_row(nothing, False)
        self.assertEqual((row['status'], row['value'], row['candidate_value'], row['reading_marks']), ('unreadable', None, None, []))
        with self.assertRaises(ValueError):
            router.read_instrument(blank, instrument='thermometer')

    def test_time_budget_stops_before_a_second_reader_and_accepts_nothing(self):
        calls = []
        from gauge_reader import reader
        original = reader.read_gauge
        reader.read_gauge = lambda *a, **k: calls.append('dial') or original(*a, **k)
        try:
            lines = lambda view: []                       # the display reader finds no text
            result = router.read_instrument(np.full((600, 1066, 3), 90, dtype=np.uint8), line_ocr_fn=lines,
                                            budget_seconds=-1.0)
        finally:
            reader.read_gauge = original
        self.assertEqual(calls, [], 'the dial reader must not start once the budget is spent')
        self.assertEqual((result['status'], result['value'], result['instrument']), ('unreadable', None, None))
        self.assertTrue(result['routing']['time_budget_reached'])
        self.assertTrue(any('Time budget' in reason for reason in result['reasons']))


if __name__ == '__main__':
    unittest.main()
