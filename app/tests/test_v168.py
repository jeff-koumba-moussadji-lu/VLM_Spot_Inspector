"""1.6.8: a value read on another, smaller scale is not accepted, and a unit is not relabelled silently."""
import unittest

try:
    import cv2  # noqa: F401
    from gauge_reader import guided
except ImportError:  # pragma: no cover
    guided = None


def result(value, unit, top, bottom=0.0, status='ok', confidence=0.9):
    return {'status': status, 'value': value, 'unit': unit, 'confidence': confidence, 'reasons': [],
            'readings': [{'value': value, 'unit': unit, 'scale': {'max_number': top, 'min_number': bottom}}]}


@unittest.skipIf(guided is None, 'OpenCV not installed')
class Hint(unittest.TestCase):
    hint = {'family': 'dial', 'lo': 0.0, 'hi': 200.0, 'unit': 'psi'}

    def test_inner_bar_ring_of_a_cut_off_gauge_goes_to_review(self):
        # press_200_01, 9 Dec 19:41: numbers 2-12 (bar ring) read, 7.13 called psi
        out = guided._apply_hint(result(7.13, 'inHg', 12.0, 2.0), dict(self.hint))
        self.assertEqual(out['status'], 'needs_review')

    def test_a_full_scale_reading_is_still_accepted(self):
        out = guided._apply_hint(result(103.8, 'psi', 200.0), dict(self.hint))
        self.assertEqual(out['status'], 'ok')

    def test_a_gauge_with_its_upper_numbers_missed_is_still_accepted(self):
        out = guided._apply_hint(result(55.0, 'psi', 100.0), dict(self.hint))
        self.assertEqual(out['status'], 'ok')

    def test_another_unit_on_an_unconfirmed_scale_is_not_relabelled_silently(self):
        out = guided._apply_hint(result(90.0, 'kPa', 160.0), dict(self.hint))
        self.assertEqual(out['status'], 'needs_review')
        self.assertTrue(any('reader had picked kPa' in n for n in out['reasons']))

    def test_another_unit_on_a_confirmed_scale_takes_the_record_unit(self):
        # FB1A-PI243-3A-40RB: reader saw 'psi' (outer ring), record says 0-600 kPa and the 600 is printed
        out = guided._apply_hint(result(550.0, 'psi', 600.0), {'family': 'dial', 'lo': 0, 'hi': 600, 'unit': 'kPa'})
        self.assertEqual((out['status'], out['unit']), ('ok', 'kPa'))


if __name__ == '__main__':
    unittest.main()
