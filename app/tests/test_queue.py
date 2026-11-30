import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from mission_inspection.store import Store, CapacityError
from mission_inspection.util import confined, lock, clean_error

PNG = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root/'queue', disk_reserve=0)
    def tearDown(self):
        self.tmp.cleanup()
    def add(self, key='capture-1'):
        return self.store.enqueue(key, PNG, {'action_name':'test'}, 'replay')[0]
    def test_duplicate_is_idempotent(self):
        a = self.add(); b, fresh = self.store.enqueue('capture-1', PNG, {'action_name':'test'})
        self.assertEqual(a,b); self.assertFalse(fresh)
        self.assertEqual(self.store.summary()['states']['queued'],1)
    def test_id_reuse_different_bytes_is_rejected(self):
        self.add()
        with self.assertRaises(RuntimeError):
            self.store.enqueue('capture-1', PNG+b'x', {})
    def test_database_survives_new_process_object(self):
        ident=self.add()
        new=Store(self.store.root,disk_reserve=0)
        self.assertEqual(new.job(ident)['image_sha256'],self.store.job(ident)['image_sha256'])
    def test_distinct_captures_same_pixels_are_retained(self):
        self.assertNotEqual(self.add('a'),self.add('b'))
    def test_claim_is_exclusive(self):
        self.add(); got=[]
        def claim(): got.append(self.store.claim(['replay']))
        threads=[threading.Thread(target=claim) for _ in range(4)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(sum(x is not None for x in got),1)
    def test_fixture_never_claimed_by_real_worker(self):
        self.store.enqueue('fixture',PNG,{},'fixture')
        self.assertIsNone(self.store.claim(['replay','live']))
    def test_live_not_claimed_by_replay_worker(self):
        self.store.enqueue('live',PNG,{},'live')
        self.assertIsNone(self.store.claim(['replay']))
    def test_interrupted_is_blocked_not_automatically_retried(self):
        ident=self.add();self.store.claim(['replay'])
        self.assertEqual(self.store.recover_interrupted(),1)
        self.assertEqual(self.store.job(ident)['state'],'blocked')
        self.assertIsNone(self.store.claim(['replay']))
    def test_success_preserves_uncertain_result(self):
        ident=self.add();self.store.claim(['replay'])
        self.store.finish(ident,'done',{'result':{'status':'needs_review','value':None}})
        self.assertEqual(self.store.job(ident)['result']['result']['status'],'needs_review')
    def test_error_retry_is_explicit(self):
        ident=self.add();self.store.claim(['replay']);self.store.finish(ident,'error',error='test')
        self.store.retry(ident)
        self.assertEqual(self.store.claim(['replay'])['attempts'],2)
    def test_unknown_or_completed_retry_rejected(self):
        with self.assertRaises(ValueError): self.store.retry('missing')
    def test_capacity_never_silently_drops(self):
        self.store.max_pending=1; self.add()
        with self.assertRaises(CapacityError):self.add('second')
        self.assertEqual(len(self.store.jobs()),1)
    def test_low_disk_does_not_acknowledge(self):
        with patch('mission_inspection.store.shutil.disk_usage') as disk:
            disk.return_value.free=1
            with self.assertRaises(CapacityError):self.add()
        self.assertEqual(self.store.jobs(),[])
    def test_raw_image_retained_but_not_queued(self):
        ident,_=self.store.enqueue('raw',b'rawdata',{},'live')
        self.assertEqual(self.store.job(ident)['state'],'unsupported')
        self.assertTrue((self.store.root/self.store.job(ident)['image_path']).exists())
    def test_lock_excludes_other_worker(self):
        with lock(self.root/'lock'):
            with self.assertRaises(RuntimeError):
                with lock(self.root/'lock'):pass
    def test_path_escape_rejected(self):
        with self.assertRaises(ValueError):confined(self.root,'../file')
    def test_secrets_redacted(self):
        text=clean_error('token=abc password=xyz Bearer 123.abc')
        self.assertNotIn('abc',text);self.assertNotIn('xyz',text)
    def test_nonfinite_metadata_rejected(self):
        with self.assertRaises(ValueError):self.store.enqueue('nan',PNG,{'x':float('nan')})
