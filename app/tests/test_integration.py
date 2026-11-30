import ast
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from mission_inspection.store import Store
from mission_inspection.cli import export
from mission_inspection.dashboard import make_server
from mission_inspection.replay import import_manifest
from mission_inspection.util import atomic_json
ROOT=Path(__file__).parents[1]
PNG=(ROOT/'examples/transport_fixture.png').read_bytes()
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.store=Store(self.root/'queue',disk_reserve=0)
    def tearDown(self):self.tmp.cleanup()
    def test_cli_replay_persists_across_processes(self):
        source=self.root/'source';source.mkdir();(source/'image.png').write_bytes(PNG)
        atomic_json(source/'manifest.json',{'captures':[{'capture_id':'test','image':'image.png','action_name':'demo','element_id':'e','expected_value':999}]})
        cmd=[sys.executable,'-m','mission_inspection','--data',str(self.store.root),'import-manifest','--legacy-root',str(source),'--manifest','manifest.json']
        run=subprocess.run(cmd,cwd=str(ROOT),capture_output=True,text=True)
        self.assertEqual(run.returncode,0,run.stderr)
        self.assertEqual(len(self.store.jobs()),1)
        self.assertNotIn('expected_value',self.store.jobs()[0]['metadata'])
        self.assertEqual(subprocess.run(cmd,cwd=str(ROOT),capture_output=True).returncode,0)
        self.assertEqual(len(self.store.jobs()),1)
    def test_export_does_not_include_credential_file(self):
        self.store.enqueue('x',PNG,{'action_name':'fixture'})
        (self.store.root/'api_token').write_text('do-not-export')
        dest=self.root/'out.zip';export(self.store,dest,True)
        with zipfile.ZipFile(dest) as z:
            self.assertNotIn('api_token',z.namelist())
            self.assertEqual(len([n for n in z.namelist() if n.startswith('images/')]),1)
    def test_dashboard_is_local_readonly_and_survives_unknown_route(self):
        ident,_=self.store.enqueue('x',PNG,{'action_name':'<script>not executed</script>'})
        server=make_server(self.store,0);t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        http=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base='http://127.0.0.1:%s'%server.server_port
        try:
            with http.open(base+'/api/state') as r: state=json.load(r)
            self.assertEqual(state['jobs'][0]['state'],'queued')
            with http.open(base+'/image/'+ident) as r:self.assertEqual(r.read(),PNG)
            with self.assertRaises(urllib.error.HTTPError):http.open(base+'/../api_token')
            with self.assertRaises(urllib.error.HTTPError):
                http.open(urllib.request.Request(base+'/api/state',headers={'Host':'evil.example'}))
            with self.assertRaises(urllib.error.HTTPError):
                http.open(urllib.request.Request(base+'/run',data=b'{}'))
            self.assertEqual(self.store.job(ident)['state'],'queued')
        finally:server.shutdown();server.server_close();t.join()
    def test_no_motion_mission_write_or_lease_apis_in_application(self):
        forbidden={'robot_command','power_on','power_off','estop','acquire_lease','take','play_mission',
                   'pause_mission','upload_mission','stop_mission','dock_robot','navigate_to','acquire_data',
                   'store_metadata','store_image','delete_data'}
        for p in (ROOT/'mission_inspection').glob('*.py'):
            tree=ast.parse(p.read_text())
            for node in ast.walk(tree):
                if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute):
                    self.assertNotIn(node.func.attr,forbidden,str(p))
