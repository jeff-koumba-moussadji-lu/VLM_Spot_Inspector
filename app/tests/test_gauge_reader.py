"""CPU gauge reader on rendered dials: code-path tests, never an accuracy claim."""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import cv2
    import numpy as np
    from gauge_reader import calibration, ocr, reader
    import gauge_fixture
    VISION = True
except ImportError:                     # the kit's tests must still run before INSTALL_VISION.sh
    VISION = False

from mission_inspection.gauge_adapter import build_row, fuse, plain


@unittest.skipUnless(VISION, 'OpenCV is not installed; run INSTALL_VISION.sh')
class RenderedDial(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.has_ocr = ocr.self_test().get('ready') is True

    def test_flat_image_has_no_reading(self):
        result = reader.read_gauge(np.full((600, 1066, 3), 120, dtype=np.uint8), use_ocr=False)
        self.assertEqual(result['status'], 'unreadable')
        self.assertIsNone(result['value'])
        self.assertTrue(result['reasons'])

    def test_automatic_reading_uses_printed_numbers_and_unit(self):
        if not self.has_ocr:
            self.skipTest('bundled text recognition is not installed')
        for value, options in ((3.7, {}), (62.0, dict(lo=0, hi=100, unit='psi'))):
            image, _, _ = gauge_fixture.render(value, **options)
            result = reader.read_gauge(image)
            self.assertEqual(result['status'], 'ok', result['reasons'])
            self.assertAlmostEqual(result['value'], value, delta=0.02 * (options.get('hi', 10.0)))
            self.assertEqual(result['unit'], options.get('unit', 'bar'))
            self.assertFalse(result['calibrated'])
            self.assertIn('pivot', result['geometry'])

    def test_without_text_recognition_or_calibration_no_value_is_invented(self):
        image, _, _ = gauge_fixture.render(3.7)
        result = reader.read_gauge(image, use_ocr=False)
        self.assertIsNone(result['value'])
        self.assertNotEqual(result['status'], 'ok')

    def test_typed_scale_card_reads_without_text_recognition(self):
        card = calibration.from_scale(0, 10, 'bar')
        card.update(approved=True, approved_by='test')
        for value in (0.6, 5.0, 9.3):
            image, _, _ = gauge_fixture.render(value, center=(560, 310), radius=230)
            result = reader.read_gauge(image, calibration=card, use_ocr=False)
            self.assertAlmostEqual(result['value'], value, delta=0.2)
            self.assertEqual(result['unit'], 'bar')
            self.assertEqual(result['status'], 'ok', result['reasons'])
            self.assertEqual(result['calibration']['mode'], 'arc')
            self.assertTrue(result['calibrated'])

    def test_proposal_then_same_view_anchors(self):
        if not self.has_ocr:
            self.skipTest('bundled text recognition is not installed')
        reference, _, _ = gauge_fixture.render(2.0)
        proposal = calibration.from_reading(reader.read_gauge(reference), reference.shape, 'sha')
        self.assertFalse(proposal['approved'])
        self.assertIn('arc', proposal)
        proposal.update(approved=True, approved_by='test')
        anchors_only = {k: v for k, v in proposal.items() if k != 'arc'}
        image, _, _ = gauge_fixture.render(7.5)
        result = reader.read_gauge(image, calibration=anchors_only, use_ocr=False)
        self.assertAlmostEqual(result['value'], 7.5, delta=0.25)
        self.assertEqual(result['calibration']['mode'], 'same_view')

    def test_dial_that_contradicts_the_approved_scale_is_never_accepted(self):
        if not self.has_ocr:
            self.skipTest('bundled text recognition is not installed')
        card = calibration.from_scale(0, 10, 'bar')
        card.update(approved=True, approved_by='test')
        other_gauge, _, _ = gauge_fixture.render(150.0, lo=0, hi=300, majors=7, unit='psi')
        result = reader.read_gauge(other_gauge, calibration=card)
        self.assertEqual(result['calibration']['mode'], 'mismatch')
        self.assertNotEqual(result['status'], 'ok')
        self.assertTrue(any('does not fit the approved scale' in r for r in result['reasons']))

    def test_calibration_documents_are_validated(self):
        good = calibration.from_scale(0, 16, 'bar')
        self.assertTrue(calibration.validate(good))
        for broken in ({}, dict(good, schema='x'), dict(good, arc={'table': [{'f': 0, 'value': 1}]}),
                       dict(good, arc={'table': [{'f': 0, 'value': 1}, {'f': 1, 'value': 1}]}),
                       dict(good, unit=7), {k: v for k, v in good.items() if k != 'arc'}):
            with self.assertRaises(calibration.CalibrationError):
                calibration.validate(broken)
        value, position, _ = calibration.value_at(
            {'anchors': [{'clock_deg': 45, 'value': 0}, {'clock_deg': 315, 'value': 10}]}, 180.0)
        self.assertAlmostEqual(value, 5.0)
        self.assertEqual(position, 'on_scale')

    def test_marked_image_is_drawn_for_every_status(self):
        from gauge_reader import annotate
        image, _, _ = gauge_fixture.render(4.0)
        for result in (reader.read_gauge(image, use_ocr=False),
                       {'status': 'unreadable', 'readings': [], 'geometry': None}):
            marked = annotate.draw(image, result)
            self.assertEqual(marked.shape[1], image.shape[1])
            self.assertGreater(marked.shape[0], image.shape[0])


class RowContract(unittest.TestCase):
    def result(self, status='ok', value=4.2):
        return {'status': status, 'value': value, 'unit': 'bar', 'confidence': 0.9, 'reasons': ['r'],
                'readings': [{'value': value, 'unit': 'bar', 'method': 'interpolated', 'source': 'printed_scale',
                              'scale': {'min_number': 0.0, 'max_number': 10.0}},
                             {'value': 60.9, 'unit': 'psi', 'method': 'converted_from_primary'}],
                'geometry': {'dial': {'cx': 1, 'cy': 2, 'r': 3}, 'pivot': [1, 2], 'tip': [3, 4]},
                'timings': {'total_seconds': 0.5}, 'calibrated': False}

    def test_only_an_accepted_reading_has_a_value(self):
        row = build_row(self.result('ok'), False)
        self.assertEqual((row['status'], row['value'], row['candidate_value']), ('ok', 4.2, None))
        self.assertEqual([f['status'] for f in row['readings']], ['ok', 'ok'])
        self.assertEqual(row['marks_evidence'], 'measured_geometry')
        row = build_row(self.result('needs_review'), True)
        self.assertEqual((row['value'], row['candidate_value']), (None, 4.2))
        self.assertEqual(row['identity_scope'], 'commissioned_action')
        self.assertTrue(all(f['value'] is None for f in row['readings']))
        row = build_row({'status': 'ok', 'value': float('nan'), 'readings': []}, False)
        self.assertEqual(row['status'], 'unreadable')

    def test_rows_are_json_native(self):
        import json
        self.assertEqual(plain({'a': (1, 2.5, float('inf'))}), {'a': [1, 2.5, None]})
        if VISION:
            self.assertEqual(plain({'x': np.float32(1.5), 'y': np.arange(2)}), {'x': 1.5, 'y': [0, 1]})
        json.dumps(build_row(self.result(), False), allow_nan=False)

    def model_row(self, value, unit='bar'):
        return {'status': 'needs_review', 'reader': 'general_local_vlm', 'timings': {'vlm_seconds': 12.0},
                'readings': [{'label': 'gauge', 'candidate_value': value, 'value': None, 'unit': unit}]}

    def test_model_can_confirm_but_never_replace_a_measured_value(self):
        row = build_row(self.result('needs_review'), False)
        row['scale_span'] = 10.0
        confirmed = fuse(dict(row), self.model_row(4.3))
        self.assertEqual((confirmed['status'], confirmed['value']), ('ok', 4.2))
        self.assertEqual(confirmed['vlm_assist']['decision'], 'confirmed_geometry_reading')
        self.assertEqual(confirmed['timings']['vlm_seconds'], 12.0)
        rejected = fuse(dict(row), self.model_row(7.0))
        self.assertEqual((rejected['status'], rejected['value'], rejected['candidate_value']), ('needs_review', None, 4.2))
        other_unit = fuse(dict(row), self.model_row(4.2, unit='psi'))
        self.assertEqual(other_unit['status'], 'needs_review')
        accepted = build_row(self.result('ok'), False)
        untouched = fuse(dict(accepted), self.model_row(9.9))
        self.assertEqual((untouched['status'], untouched['value']), ('ok', 4.2))

    def test_model_candidates_are_review_only_when_nothing_was_measured(self):
        row = build_row({'status': 'unreadable', 'value': None, 'readings': [], 'reasons': ['no dial']}, False)
        merged = fuse(row, self.model_row(12.3))
        self.assertEqual(merged['reader'], 'general_local_vlm')
        self.assertEqual(merged['status'], 'needs_review')
        self.assertEqual(merged['gauge_attempt']['status'], 'unreadable')


if __name__ == '__main__':
    unittest.main()
