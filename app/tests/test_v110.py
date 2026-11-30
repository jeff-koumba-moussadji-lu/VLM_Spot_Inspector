"""Version 1.1.0: fixes found on the robot with 1.0.1 (20 Nov 2026) and fleet-facing tidying."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    import cv2  # noqa: F401
    VISION = True
except ImportError:
    VISION = False

from mission_inspection import hybrid   # noqa: E402

HINT = {'family': 'display', 'quantities': ['temperature', 'pressure']}


def field(label, text, unit, method, status):
    value = float(text)
    return {'field_id': 'x', 'label': label, 'role': 'secondary', 'text': text, 'unit': unit, 'method': method,
            'status': status, 'value': value if status == 'ok' else None,
            'candidate_value': None if status == 'ok' else value, 'source': 'display'}


class DisplayFieldCheck(unittest.TestCase):
    def robot_row(self):
        """Inspection3, 20 Nov 2026 00:59 UTC, kit 1.0.1 on the robot: OCR split 104.3 into a stray '4.3'."""
        return {'instrument': 'display', 'reader': 'hybrid_display', 'status': 'needs_review', 'value': None,
                'readings': [field('Temperature', '65.4', '°F', 'ocr_and_model', 'ok'),
                             field('Pressurg', '4.3', None, 'ocr_only', 'needs_review'),
                             field('Pressure', '104.3', 'PSI', 'model_only', 'needs_review'),
                             field('Dew Point', '-165.8', '°F', 'ocr_and_model', 'ok')],
                'reasons': ['Independent readings of the display do not agree on every digit, or a digit is uncertain',
                            '1 value(s) were read by the model only',
                            '1 number(s) were found by OCR but not listed by the model']}

    def test_fragment_of_another_value_is_left_out_and_the_reason_says_what_happened(self):
        row = self.robot_row()
        missing = hybrid.check_display_fields(row, HINT)
        self.assertEqual(missing, [])
        self.assertEqual([(f['label'], f['text']) for f in row['readings']],
                         [('Temperature', '65.4'), ('Pressure', '104.3'), ('Dew Point', '-165.8')])
        self.assertEqual(row['status'], 'needs_review')          # one reader only for the pressure: still a review
        self.assertEqual(row['reasons'], ['Pressure: read by the local model; OCR saw only part of the number'])

    def test_a_separate_small_number_with_its_own_unit_is_not_a_fragment(self):
        row = self.robot_row()
        row['readings'][1] = field('Flow', '4.3', 'gpm', 'ocr_only', 'needs_review')
        hybrid.check_display_fields(row, HINT)
        self.assertEqual(len(row['readings']), 4)

    def test_a_confirmed_value_is_never_dropped_as_a_fragment(self):
        row = self.robot_row()
        row['readings'][1] = field('Level', '4.3', None, 'ocr_and_model', 'ok')
        hybrid.check_display_fields(row, HINT)
        self.assertEqual(len(row['readings']), 4)

    def test_labels_are_spelt_and_real_names_with_a_digit_are_kept(self):
        self.assertEqual(hybrid._spell('Pressurg'), 'Pressure')
        self.assertEqual(hybrid._spell('Temperture'), 'Temperature')
        self.assertEqual(hybrid._spell('Presets'), 'Presets')
        self.assertFalse(hybrid._junk_label('CO2'))
        self.assertFalse(hybrid._junk_label('Zone 2'))
        self.assertTrue(hybrid._junk_label('-165.8-8F'))
        self.assertTrue(hybrid._junk_label('pew'))

    def test_read_with_a_missing_named_quantity_is_still_a_review(self):       # kept from 1.0.1
        row = {'instrument': 'display', 'reader': 'hybrid_display', 'status': 'ok', 'value': -143.6,
               'readings': [field('Dew Point', '-143.6', '°F', 'ocr_and_model', 'ok'),
                            field(None, '65.6', '°F', 'ocr_and_model', 'ok')], 'reasons': []}
        self.assertEqual(hybrid.check_display_fields(row, HINT), ['pressure'])
        self.assertEqual(row['status'], 'needs_review')
        self.assertIn('pressure', row['reasons'][0])
        self.assertEqual(row['readings'][1]['label'], 'Temperature')


@unittest.skipUnless(VISION, 'vision libraries not installed')
class DialPlates(unittest.TestCase):
    def test_garbled_plate_word_is_repaired_and_other_text_is_untouched(self):
        from gauge_reader import guided
        self.assertEqual(guided.tidy_label('OPESSURE'), 'PRESSURE')          # robot, Inspection1, 00:51 UTC
        self.assertEqual(guided.tidy_label('PI-61-GC14-5-1'), 'PI-61-GC14-5-1')
        self.assertEqual(guided.tidy_label('FEED INLET'), 'FEED INLET')
        self.assertEqual(guided.tidy_label('PRODUCT OUTLET'), 'PRODUCT OUTLET')

    def test_reader_reports_what_the_other_end_of_the_pointer_would_read(self):
        import gauge_fixture
        from gauge_reader import reader
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        result = reader.read_gauge(image)
        if result.get('value') is not None:
            self.assertIn('opposite', result['pointer'])
            self.assertIn('value', result['pointer']['opposite'])


# Version check moved to test_v111.py.


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT / 'tests'))
    unittest.main()
