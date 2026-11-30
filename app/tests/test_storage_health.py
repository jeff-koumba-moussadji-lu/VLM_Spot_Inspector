import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mission_inspection.storage_health import append_bounded_log, maintenance_tick, GIB, MIB
from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import work


class StorageHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_rotation_bounds_total_diagnostics_and_preserves_current_tail(self):
        path = self.root / 'log.txt'
        for i in range(12):
            append_bounded_log(path, ('%02d:' % i).encode() + b'x' * 197, max_bytes=256, backups=2)
        self.assertTrue(path.read_bytes().startswith(b'11:'))
        self.assertTrue(path.with_name('log.txt.1').read_bytes().startswith(b'10:'))
        self.assertTrue(path.with_name('log.txt.2').read_bytes().startswith(b'09:'))
        segments = [p for p in self.root.iterdir() if p.name != 'log.txt.rotate.lock']
        self.assertEqual(len(segments), 3)
        self.assertLessEqual(sum(p.stat().st_size for p in segments), 3 * 256)

    def test_oversize_chunk_is_explicitly_truncated(self):
        path = self.root / 'log.txt'
        result = append_bounded_log(path, b'x' * 4096 + b'last', max_bytes=256, backups=0)
        self.assertGreater(result['chunk_bytes_dropped'], 0)
        self.assertIn(b'truncated', path.read_bytes())
        self.assertTrue(path.read_bytes().endswith(b'last'))
        self.assertEqual(path.stat().st_size, 256)

    def test_concurrent_writers_do_not_overrun_segments(self):
        path = self.root / 'log.txt'
        threads = [threading.Thread(target=lambda: [append_bounded_log(path, b'x' * 71,
                   max_bytes=256, backups=2) for _ in range(50)]) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(all(p.stat().st_size <= 256 for p in self.root.iterdir()))

    def test_symlink_log_or_backup_does_not_touch_target(self):
        target = self.root / 'original.jpg'
        target.write_bytes(b'private original')
        path = self.root / 'log.txt'
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            append_bounded_log(path, b'change', max_bytes=256, backups=1)
        path.unlink()
        path.write_bytes(b'a' * 250)
        path.with_name('log.txt.1').symlink_to(target)
        with self.assertRaises(ValueError):
            append_bounded_log(path, b'change', max_bytes=256, backups=1)
        self.assertEqual(target.read_bytes(), b'private original')
        self.assertEqual(path.read_bytes(), b'a' * 250)

    def test_hardlinked_log_is_rejected(self):
        original = self.root / 'original'
        original.write_bytes(b'private')
        path = self.root / 'log.txt'
        os.link(str(original), str(path))
        with self.assertRaises(ValueError):
            append_bounded_log(path, b'x')
        self.assertEqual(original.read_bytes(), b'private')

    def test_disk_pressure_hysteresis_preserves_all_evidence(self):
        store = Store(self.root / 'spool')
        artifacts = []
        for name in ('images/source.jpg', 'publications/job/a1/document.json', 'attempts/job/1/failure.json'):
            p = store.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'must remain')
            artifacts.append(p)
        def measured(free):
            return lambda _: SimpleNamespace(free=free)
        first = maintenance_tick(store, disk_usage=measured(GIB - 1))
        self.assertTrue(first['pause_new_work'])
        second = maintenance_tick(store, disk_usage=measured(GIB + 1))
        self.assertTrue(second['pause_new_work'])
        recovered = maintenance_tick(store, disk_usage=measured(GIB + 256 * MIB))
        self.assertFalse(recovered['pause_new_work'])
        self.assertTrue(all(p.read_bytes() == b'must remain' for p in artifacts))

    def test_low_reserve_is_not_silently_accepted(self):
        store = Store(self.root / 'spool')
        with self.assertRaises(ValueError):
            maintenance_tick(store, {'storage': {'minimum_free_bytes': 1}})

    def test_worker_storage_pause_does_not_claim_or_contact_model(self):
        store = Store(self.root / 'spool', disk_reserve=0)
        source = self.root / 'reader'
        atomic_json(source / 'config/runtime.json', {})
        ident, _ = store.enqueue('fixture-independent', b'\xff\xd8\xffsome bytes', {}, 'replay')
        store.set('storage_health', {'pause_new_work': True, 'free_bytes': 42})
        args = SimpleNamespace(enable_inference=True, strategy='hybrid', timeout=240,
                               reader='general', legacy_root=str(source), bindings=None,
                               allow_live=True, watch=False, limit=1, service_id='test-storage')
        with patch('mission_inspection.worker.model_idle') as idle, patch('mission_inspection.worker.run_child') as child:
            work(store, args)
        idle.assert_not_called()
        child.assert_not_called()
        self.assertEqual(store.job(ident)['state'], 'queued')
        self.assertEqual(store.job(ident)['attempts'], 0)
        self.assertEqual(store.get('worker_status')['state'], 'paused_storage')
        self.assertIsNone(store.get('worker_halt'))

    def test_storage_recovery_allows_next_job_without_retrying_old_failure(self):
        store = Store(self.root / 'spool', disk_reserve=0)
        source = self.root / 'reader'
        atomic_json(source / 'config/runtime.json', {})
        failed, _ = store.enqueue('old-failed', b'\xff\xd8\xffold bytes', {}, 'replay')
        store.claim(['replay'])
        store.finish(failed, 'blocked', error='uncertain old request')
        queued, _ = store.enqueue('new-capture', b'\xff\xd8\xffnew bytes', {}, 'replay')
        store.set('storage_health', {'pause_new_work': True})
        maintenance_tick(store, disk_usage=lambda _: SimpleNamespace(free=2 * GIB))
        args = SimpleNamespace(enable_inference=True, strategy='hybrid', timeout=240,
                               reader='general', legacy_root=str(source), bindings=None,
                               allow_live=False, watch=False, limit=1, service_id='test-storage')
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * GIB}), \
             patch('mission_inspection.worker.model_idle', return_value={'slots': []}), \
             patch('mission_inspection.worker.run_child', return_value={'ok': True, 'worker_wall_seconds': 1,
                   'result': {'status': 'needs_review', 'candidate_value': 1.2}}):
            work(store, args)
        self.assertEqual(store.job(failed)['state'], 'blocked')
        self.assertEqual(store.job(failed)['attempts'], 1)
        self.assertEqual(store.job(queued)['state'], 'done')
        self.assertEqual(store.job(queued)['attempts'], 1)


if __name__ == '__main__':
    unittest.main()
