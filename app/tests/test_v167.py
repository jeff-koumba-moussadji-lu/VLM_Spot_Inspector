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



class MemoryGate(unittest.TestCase):
    def setUp(self):
        from mission_inspection import worker
        self.w = worker
        self.gib = worker.GIB

    def test_normal_robot_starts_at_2_1(self):
        ok, level, gate = self.w.memory_gate(2.3 * self.gib, None, 0)
        self.assertTrue(ok)
        ok, level, gate = self.w.memory_gate(2.0 * self.gib, gate, 10)
        self.assertFalse(ok)
        self.assertEqual(level, 2.1)

    def test_a_robot_that_never_reaches_2_1_reads_after_an_hour_at_1_95(self):
        gate = None
        for t in range(0, 3600, 60):
            ok, level, gate = self.w.memory_gate(2.0 * self.gib, gate, t)
            self.assertFalse(ok)
        ok, level, gate = self.w.memory_gate(2.0 * self.gib, gate, 3600)
        self.assertTrue(ok)
        self.assertEqual(level, 1.95)
        ok, level, gate = self.w.memory_gate(2.0 * self.gib, gate, 3700)      # stays at the lower level
        self.assertTrue(ok)
        ok, level, gate = self.w.memory_gate(1.8 * self.gib, gate, 3800)      # never below guard + reader
        self.assertFalse(ok)
        ok, level, gate = self.w.memory_gate(2.4 * self.gib, gate, 3900)      # back to normal once 2.1 is seen
        self.assertEqual(gate, {'since': None, 'low': False})

    def test_a_walk_shorter_than_an_hour_does_not_lower_the_level(self):
        gate = None
        for t in range(0, 3000, 60):
            ok, level, gate = self.w.memory_gate(1.0 * self.gib, gate, t)
        ok, level, gate = self.w.memory_gate(2.0 * self.gib, gate, 3000)
        self.assertFalse(ok)
        self.assertEqual(level, 2.1)


if __name__ == '__main__':
    unittest.main()
