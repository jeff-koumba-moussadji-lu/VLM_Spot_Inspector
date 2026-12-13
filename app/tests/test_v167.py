"""1.6.7: a large faint arc no longer hides the gauges of a dual-gauge panel."""
import unittest
from unittest import mock

try:
    import cv2  # noqa: F401
    from gauge_reader import guided
except ImportError:  # pragma: no cover
    guided = None


@unittest.skipIf(guided is None, 'OpenCV not installed')
class PickRims(unittest.TestCase):
    def circles(self, *items):
        return [dict(cx=x, cy=y, r=r, support=s, visible=v) for x, y, r, s, v in items]

    def test_two_gauges_beat_one_big_dome(self):
        # OCPB1A-PI212-4-30RC, 2026-12-11: the dome (r 406) ranked first and hid both gauges
        found = self.circles((758, 427, 406, 0.54, 1.0), (787, 706, 182, 0.93, 1.0), (1274, 706, 181, 0.91, 1.0),
                             (1028, 923, 474, 0.56, 0.61), (1031, 581, 271, 0.39, 1.0))
        with mock.patch.object(guided.dial_mod, 'find_circles', return_value=found):
            rims = guided.pick_rims(__import__('numpy').zeros((1080, 1920), 'uint8'), 2)
        self.assertEqual([round(c['cx']) for c in rims], [787, 1274])

    def test_one_gauge_still_takes_the_best_circle(self):
        found = self.circles((900, 500, 300, 0.95, 1.0), (300, 200, 120, 0.5, 1.0))
        with mock.patch.object(guided.dial_mod, 'find_circles', return_value=found):
            rims = guided.pick_rims(__import__('numpy').zeros((1080, 1920), 'uint8'), 1)
        self.assertEqual(round(rims[0]['cx']), 900)

    def test_rims_of_very_different_size_are_not_paired(self):
        found = self.circles((500, 500, 200, 0.9, 1.0), (1200, 500, 80, 0.9, 1.0))
        with mock.patch.object(guided.dial_mod, 'find_circles', return_value=found):
            rims = guided.pick_rims(__import__('numpy').zeros((1080, 1920), 'uint8'), 2)
        self.assertEqual(len(rims), 1)


if __name__ == '__main__':
    unittest.main()
