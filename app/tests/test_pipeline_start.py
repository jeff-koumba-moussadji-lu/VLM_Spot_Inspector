import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from mission_inspection.cli import parser
from mission_inspection.operations import start
from mission_inspection.services import await_worker_readiness
from mission_inspection.store import Store
from mission_inspection.util import atomic_json


class PipelineStartTests(unittest.TestCase):
    def test_auto_starts_without_fake_physical_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'spool', disk_reserve=0)
            atomic_json(root / 'bindings.json', {'bindings': []})
            atomic_json(root / 'reader/config/runtime.json', {})
            cfg = {'source':'daq', 'robot':'robot', 'username':'spotadmin', 'epoch':'same',
                   'publish_daq':True, 'reader':'auto', 'legacy_root':str(root/'reader'),
                   'bindings':str(root/'bindings.json')}
            calls = []
            def launch(store, name, command, credentials=None):
                calls.append((name, command))
                return {'service_id': name, 'log':name+'.log'}
            with patch('mission_inspection.operations.getpass.getpass', return_value='not saved'), \
                 patch('mission_inspection.services.launch_or_reuse', side_effect=launch), \
                 patch('mission_inspection.services.await_readiness', return_value={'first_poll':1,'last_poll':1}), \
                 patch('mission_inspection.services.await_worker_readiness') as ready, \
                 patch('mission_inspection.worker.model_idle'):
                start(store,cfg)
            # 1.3.0: the live service is off unless the config switches it on (Spot waits at every call)
            self.assertEqual([r[0] for r in calls],['collector','publisher','worker'])
            cmd=dict(calls)['worker']
            self.assertEqual(cmd[cmd.index('--reader')+1], 'auto')
            self.assertIn('--watch',cmd)
            ready.assert_called_once()
            self.assertEqual((root/'bindings.json').read_text().count('element_id'),0)

    def test_live_service_failure_or_opt_out_leaves_the_photo_pipeline_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'spool', disk_reserve=0)
            atomic_json(root / 'bindings.json', {'bindings': []})
            atomic_json(root / 'reader/config/runtime.json', {})
            cfg = {'source':'daq', 'robot':'robot', 'username':'spotadmin', 'epoch':'same',
                   'publish_daq':True, 'reader':'auto', 'legacy_root':str(root/'reader'),
                   'bindings':str(root/'bindings.json')}
            for opt_out in (False, True):         # opt_out False = switched on explicitly, and it fails
                calls = []
                def launch(store, name, command, credentials=None):
                    if name == 'live':
                        raise OSError('port 21600 already in use')
                    calls.append(name)
                    return {'service_id': name, 'log':name+'.log'}
                with patch('mission_inspection.operations.getpass.getpass', return_value='not saved'), \
                     patch('mission_inspection.services.launch_or_reuse', side_effect=launch), \
                     patch('mission_inspection.services.await_readiness', return_value={'first_poll':1,'last_poll':1}), \
                     patch('mission_inspection.services.await_worker_readiness'), \
                     patch('mission_inspection.worker.model_idle'):
                    start(store, cfg if opt_out else dict(cfg, live_service=True))
                self.assertEqual(calls, ['collector','publisher','worker'])
            with store.connection() as db:
                kinds = [row[0] for row in db.execute('SELECT kind FROM events').fetchall()]
            self.assertEqual(kinds.count('live_service_not_started'), 1, 'opting out records nothing')

    def test_old_worker_row_cannot_pass_new_worker_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(tmp,disk_reserve=0)
            store.set('worker_status',{'service_id':'old','state':'ready','last_poll':time.time()})
            with patch('mission_inspection.services.owned_running',return_value=True):
                with self.assertRaisesRegex(RuntimeError,'Worker is starting'):
                    await_worker_readiness(store,{'service_id':'new','log':'new.log'},timeout=0)
            store.set('worker_status',{'service_id':'new','state':'processing','last_poll':time.time()})
            with patch('mission_inspection.services.owned_running',return_value=True):
                self.assertEqual(await_worker_readiness(store,{'service_id':'new','log':'new.log'},timeout=0)['state'],'processing')

    def test_pipeline_flags_explicit_and_old_default_remains(self):
        self.assertEqual(parser().parse_args(['worker']).reader, 'legacy')
        args=parser().parse_args(['start','--reader','auto','--publish-results'])
        self.assertEqual(args.reader,'auto')
        self.assertTrue(args.publish_results)
        self.assertTrue(parser().parse_args(['worker','--resume-configuration']).resume_configuration)
