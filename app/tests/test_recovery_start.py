import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from mission_inspection.operations import start, draft_live_bindings
from mission_inspection.services import await_readiness, readiness
from mission_inspection.store import Store
from mission_inspection.util import atomic_json


class RecoveryStartupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(self.tmp.name, disk_reserve=0)
        self.record={'service_id':'current','log':'collector.log'}

    def test_old_healthy_row_cannot_verify_a_new_process(self):
        self.store.set('collector_status',{'connected':True,'first_poll':time.time(), 'last_poll':time.time(),'service_id':'older'})
        with patch('mission_inspection.services.owned_running',return_value=True):
            self.assertFalse(readiness(self.store,'collector',self.record)['ready'])

    def test_first_real_successful_poll_can_confirm_capture(self):
        self.store.set('collector_status',{'connected':True,'first_poll':time.time(),'last_poll':time.time(),'service_id':'current'})
        with patch('mission_inspection.services.owned_running',return_value=True):
            self.assertTrue(await_readiness(self.store,'collector',self.record,timeout=0)['connected'])

    def test_failed_login_does_not_launch_downstream_workers(self):
        self.store.set('collector_status',{'phase':'robot_auth','failed':True,'error':'InvalidLoginError','service_id':'current'})
        cfg={'source':'daq','robot':'robot','username':'operator','epoch':'test','publish_daq':True}
        with patch('mission_inspection.services.owned_running',return_value=False), \
             patch('mission_inspection.services.launch_or_reuse',return_value=self.record) as launched, \
             patch('mission_inspection.operations.getpass.getpass',return_value='test input'), \
             patch.dict('sys.modules',{'bosdyn':__import__('types').ModuleType('bosdyn'),
                 'bosdyn.client':__import__('types').ModuleType('bosdyn.client')}):
            with self.assertRaisesRegex(RuntimeError,'robot_auth.*InvalidLoginError'): start(self.store,cfg)
            self.assertEqual(launched.call_count,1)

    def test_zero_identity_does_not_create_empty_draft(self):
        root=Path(self.tmp.name)/'reader'; out=Path(self.tmp.name)/'draft.json'
        atomic_json(root/'config/assets.json',{'assets':[]})
        with self.assertRaisesRegex(RuntimeError,'No eligible live image'): draft_live_bindings(self.store,{'legacy_root':str(root)},out)
        self.assertFalse(out.exists())
