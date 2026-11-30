import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from mission_inspection.services import launch, stop, status, start_ticks, owned_running
from mission_inspection.store import Store
from mission_inspection.util import atomic_json

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.store=Store(self.root/'queue',disk_reserve=0)
        self.source=self.root/'legacy';(self.source/'edge').mkdir(parents=True);(self.source/'config').mkdir()
        (self.source/'edge/hybrid.py').write_text('# not invoked; no queued jobs')
        atomic_json(self.source/'config/runtime.json',{})
        self.records=[]
    def tearDown(self):
        for r in self.records:
            try:stop(self.store,r['name'])
            except Exception:pass
            try:os.waitpid(r['pid'],os.WNOHANG)
            except ChildProcessError:pass
        self.tmp.cleanup()
    def start(self):
        probe = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1)'])
        try:
            if not Path('/proc/%d/cmdline' % probe.pid).exists():
                self.skipTest('This execution host does not expose child PIDs in /proc; run service lifecycle tests on Linux Core I/O')
        finally:
            probe.terminate(); probe.wait(timeout=5)
        r=launch(self.store,'worker',['worker','--enable-inference','--strategy','fast',
            '--legacy-root',str(self.source),'--watch'])
        self.records.append(r);time.sleep(.4);return r
    def test_detached_service_identity_and_safe_stop(self):
        r=self.start();self.assertTrue(owned_running(r))
        self.assertEqual(os.getsid(r['pid']),r['pid'])
        stop(self.store,'worker');self.assertFalse(owned_running(r))
    def test_duplicate_service_is_refused(self):
        self.start()
        with self.assertRaises(RuntimeError):self.start()
    def test_unrelated_pid_is_not_owned(self):
        self.assertFalse(owned_running({'pid':os.getpid(),'start_ticks':start_ticks(os.getpid()),'service_id':'not-ours'}))
    def test_stale_record_never_signals_reused_pid(self):
        atomic_json(self.store.root/'service-worker.json',{'pid':os.getpid(),'start_ticks':0,'service_id':'old'})
        with patch('mission_inspection.services.os.kill') as kill:
            stop(self.store,'worker');kill.assert_not_called()
    def test_bad_service_name_rejected(self):
        with self.assertRaises(ValueError):stop(self.store,'entity_detection')
