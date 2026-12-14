"""1.6.5: only instrument-camera photos are read; photos stopped by the memory guard are really read again."""
import tempfile
import time
import unittest
from pathlib import Path

from gauge_reader import hints
from mission_inspection import daq_files, service, worker
from mission_inspection.store import Store

GUARD = 'Host RAM guard crossed; client stopped; server cancellation UNCONFIRMED'
# what worker.result_envelope stores with a failed attempt (1.6.4 never retried a job carrying it)
ENVELOPE = {'ok': False, 'error': GUARD, 'result': {'status': 'error', 'value': None}}


class Channels(unittest.TestCase):
    def test_only_the_ptz_camera_is_an_instrument(self):
        self.assertTrue(hints.is_inspection('OCPB1A-PI212-1-30RA', 'spot-cam-ptz'))
        for channel in ('Acoustic-streaming-service_Soundsurface', 'Acoustic_measurements', 'spot-cam-ir-raw',
                        'thermal-inspection_advanced-anomaly_isotherm_image', 'hand_color_image',
                        'frontleft_fisheye_image'):
            self.assertFalse(hints.is_inspection('OCPB1A-AI212-1-00RA', channel), channel)
        self.assertFalse(hints.is_inspection('Resume Mission', 'spot-cam-ptz'))

    def test_daq_files_of_other_extensions_are_not_queued(self):
        class Action:
            action_name = 'OCPB1A-AI212-1-00RA'

        class Ident:
            action_id = Action()
            channel = 'Acoustic_measurements'
        self.assertFalse(daq_files._instrument(Ident()))
        Ident.channel = 'spot-cam-ptz'
        self.assertTrue(daq_files._instrument(Ident()))

    def test_acoustic_stops_are_none_by_name(self):
        self.assertEqual(hints.parse(action_name='OCPB1A-AI216-7-00RB').get('family'), 'none')


class GuardRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'spool', disk_reserve=0)
        self.n = 0

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, channel='spot-cam-ptz', name='OCPB1A-PI212-9-30RA'):
        self.n += 1
        ident, _ = self.store.enqueue('robot:%d' % self.n, b'\xff\xd8\xffphoto%d\xff\xd9' % self.n,
                                      {'action_name': name, 'group_name': 'g', 'channel': channel}, mode='live')
        return ident

    def stop(self, ident, error=GUARD):
        self.assertEqual(self.store.claim(['live'])['id'], ident)
        self.store.finish(ident, 'blocked', dict(ENVELOPE, error=error), error)

    def state(self, ident):
        return self.store.job(ident)['state']

    def test_guard_stops_with_a_diagnostic_are_retried_without_a_limit_when_memory_allows(self):
        ident = self.add()
        for _ in range(10):
            self.stop(ident)
            self.assertEqual(service.requeue_soft(self.store, available=lambda: 1.2), [])   # robot walking
            self.assertEqual(self.state(ident), 'blocked')
            self.assertEqual(service.requeue_soft(self.store, available=lambda: 2.3), [ident])  # at rest
            self.assertEqual(self.state(ident), 'queued')
        self.assertEqual(self.store.job(ident)['attempts'], 10)

    def test_guard_retries_end_after_two_days(self):
        ident = self.add()
        self.stop(ident)
        later = lambda: time.time() + (service.GUARD_RETRY_HOURS + 1) * 3600
        self.assertEqual(service.requeue_soft(self.store, clock=later, available=lambda: 3.0), [])

    def test_deadline_and_interrupted_stay_limited(self):
        ident = self.add()
        self.stop(ident, 'Reader deadline exceeded; server cancellation UNCONFIRMED')
        self.assertEqual(service.requeue_soft(self.store, available=lambda: 3.0), [ident])
        self.stop(ident, 'Reader deadline exceeded; server cancellation UNCONFIRMED')
        self.assertEqual(service.requeue_soft(self.store, available=lambda: 3.0), [])  # late retry waits 10 min

    def test_a_real_reading_is_never_retried(self):
        ident = self.add()
        self.store.claim(['live'])
        self.store.finish(ident, 'blocked', {'ok': True, 'result': {'status': 'ok'}}, 'Post-result: ' + GUARD)
        self.assertIsNone(service.soft_kind(self.store.job(ident)))
        self.assertEqual(service.requeue_soft(self.store, available=lambda: 3.0), [])

    def test_queued_acoustic_photos_from_before_the_update_are_not_retried(self):
        ident = self.add(channel='Acoustic_measurements', name='OCPB1A-AI212-1-00RA')
        self.stop(ident)
        self.assertEqual(service.requeue_soft(self.store, available=lambda: 3.0), [])

    def test_restart_requeues_the_guard_stopped_photos(self):
        ids = [self.add() for _ in range(3)]
        for ident in ids:
            self.stop(ident)
            self.store.job(ident)
        summary = service.auto_recover(self.store)
        self.assertEqual(sorted(summary['requeued']), sorted(ids))

    def test_older_than_the_newest_500_jobs_is_still_seen(self):
        old = self.add()
        self.stop(old)
        for _ in range(510):
            self.add()
        self.assertIn(old, service.requeue_soft(self.store, available=lambda: 3.0))


class Headroom(unittest.TestCase):
    def test_start_headroom_fits_the_measured_numbers(self):
        # guard 1.5 + reader peak 0.41 GiB < start headroom <= resting free memory on a shared Core I/O (2.2-2.5)
        self.assertGreaterEqual(worker.START_HEADROOM_GIB, 1.5 + 0.41)
        self.assertLessEqual(worker.START_HEADROOM_GIB, 2.2)
        self.assertEqual(service.LATE_RETRY_MEMORY, worker.START_FALLBACK_GIB)
        self.assertGreaterEqual(worker.START_FALLBACK_GIB, 1.5 + 0.42)


if __name__ == '__main__':
    unittest.main()
