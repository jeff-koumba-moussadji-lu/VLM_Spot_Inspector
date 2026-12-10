import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import model_idle, resolve_element, run_child, prepare, work
PNG=(Path(__file__).parents[1]/'examples/transport_fixture.png').read_bytes()

class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.store=Store(self.root/'queue',disk_reserve=0)
        self.source=self.root/'legacy';(self.source/'edge').mkdir(parents=True)
        (self.source/'edge/__init__.py').write_text('')
        (self.source/'config').mkdir()
        atomic_json(self.source/'config/runtime.json',{'existing_vlm':{'url':'http://127.0.0.1:8080/v1'},'cpu_threads':2})
        atomic_json(self.source/'config/profiles.json',{'p':{'reader':'ocr','unit':'unit'}})
        atomic_json(self.source/'config/assets.json',{'assets':[{'element_id':'e','asset_id':'a','profile_id':'p','roi':[0,0,1,1]}]})
    def tearDown(self):self.tmp.cleanup()
    def fake_reader(self,body):
        # This fake exercises the real ReaderV2 and subprocess bridge, including
        # annotation regeneration. Only the external legacy engine is replaced.
        text = """from pathlib import Path
class Hybrid:
    def __init__(self, **kwargs):
        self.identity = {"test_fixture": True}
        self.root = Path(kwargs['root'])
        self.pipe = self
        self.vlm = None
        self.assets = {}
        self.profiles = {}
    def close(self): pass
    def inspect(self, cap, out):
        row = self.fixture_result(cap, out)
        out.mkdir(parents=True, exist_ok=True)
        row.setdefault('marked_image', str((out / (cap['capture_id'] + '.jpg')).relative_to(self.root)))
        row.setdefault('timings', {'total_seconds': 0.0})
        row.setdefault('status', 'needs_review')
        return row
    def fixture_result(self, cap, out):
""" + ''.join('        ' + line + '\n' for line in body.splitlines())
        text += "\ndef fuse(primary, secondary, tolerance):\n    raise AssertionError('Fast test must not invoke VLM fusion')\n"
        (self.source/'edge/hybrid.py').write_text(text)
        (self.source/'edge/common.py').write_text('from pathlib import Path\ndef safe_path(root, name): return Path(root) / name\n')
        (self.source/'edge/vision.py').write_text(
            'import numpy as np\nfrom PIL import Image\ndef load_image(path):\n'
            '    with Image.open(path) as image: return np.asarray(image.convert("RGB"))[:, :, ::-1].copy()\n')
        (self.source/'cv2.py').write_text('def warpPerspective(*args, **kwargs): raise AssertionError("No registration in this fixture")\n')
    def attempt(self):
        ident,_=self.store.enqueue('k',PNG,{'action_name':'test','element_id':'e'},'replay')
        job=self.store.claim(['replay']);folder=self.root/'attempt';folder.mkdir()
        prepare(self.store,job,self.source,{},folder,'fast')
        return folder
    def test_inference_requires_explicit_enable(self):
        with self.assertRaises(RuntimeError):work(self.store,SimpleNamespace(enable_inference=False))
    def test_draft_live_mapping_is_rejected(self):
        job={'mode':'live','metadata':{'action_name':'a','channel':'c'}}
        mapping={'bindings':[{'action_name':'a','channel':'c','element_id':'e','approved':False}]}
        with self.assertRaises(RuntimeError):resolve_element(job,mapping)
    def test_live_mapping_requires_channel_and_operator(self):
        j={'mode':'live','metadata':{'action_name':'a','channel':'c'}}
        m={'bindings':[{'action_name':'a','channel':'c','element_id':'e','approved':True,'approved_by':'reviewer'}]}
        self.assertEqual(resolve_element(j,m),'e')
        m['bindings'][0]['channel']='wrong'
        with self.assertRaises(RuntimeError):resolve_element(j,m)
    def test_duplicate_bindings_fail_closed(self):
        j={'mode':'live','metadata':{'action_name':'a','channel':'c'}}
        b={'action_name':'a','channel':'c','element_id':'e','approved':True,'approved_by':'operator'}
        with self.assertRaises(RuntimeError):resolve_element(j,{'bindings':[b,b]})
    def test_reference_escape_rejected(self):
        a={'assets':[{'element_id':'e','reference_image':'../../secret'}]}
        atomic_json(self.source/'config/assets.json',a)
        with self.assertRaises(ValueError):self.attempt()
    def test_subprocess_adapter_returns_fixture_response(self):
        self.fake_reader("return {'status':'needs_review','candidate_value':None,'unit':'','timings':{'total_seconds':0.0},'test_fixture':True}")
        response=run_child(self.attempt(),sampler=lambda:{'MemAvailable':4*1024**3})
        self.assertTrue(response['ok']);self.assertTrue(response['result']['test_fixture'])
    def test_http_500_body_retained(self):
        self.fake_reader("import urllib.error, io\nraise urllib.error.HTTPError('http://127.0.0.1/test',500,'test error',{},io.BytesIO(b'{\"error\":\"fixture failure\"}'))")
        response=run_child(self.attempt(),sampler=lambda:{'MemAvailable':4*1024**3})
        self.assertFalse(response['ok']);self.assertEqual(response['http_status'],500)
        self.assertIn('fixture failure',response['server_error_body'])
    def test_timeout_stops_child_not_external_server(self):
        self.fake_reader('import time\ntime.sleep(30)')
        with self.assertRaises(TimeoutError):run_child(self.attempt(),timeout=.2,sampler=lambda:{'MemAvailable':4*1024**3})
    def test_memory_guard_stops_child(self):
        self.fake_reader('import time\ntime.sleep(30)')
        with self.assertRaises(RuntimeError):run_child(self.attempt(),sampler=lambda:{'MemAvailable':1024})
    def test_configuration_is_copied_not_modified(self):
        self.fake_reader("return {'status':'needs_review'}")
        before=(self.source/'config/assets.json').read_bytes();f=self.attempt()
        self.assertEqual(before,(self.source/'config/assets.json').read_bytes())
        self.assertTrue((f/'provenance.json').exists())
        self.assertFalse((f/'workspace/evaluation').exists())

class EndpointTests(unittest.TestCase):
    def check(self,slots,health='ok'):
        class H(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                data={'status':health} if self.path=='/health' else slots
                b=json.dumps(data).encode();self.send_response(200);self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
        server=ThreadingHTTPServer(('127.0.0.1',0),H)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:return model_idle('http://127.0.0.1:%d/v1'%server.server_port)
        finally:server.shutdown();server.server_close();thread.join()
    def test_idle(self):self.assertTrue(self.check([{'is_processing':False}]))
    def test_busy(self):
        with self.assertRaises(RuntimeError):self.check([{'is_processing':True}])
    def test_unknown_is_not_idle(self):
        with self.assertRaises(RuntimeError):self.check([{}])
    def test_empty_slots_not_ready(self):
        with self.assertRaises(RuntimeError):self.check([])
    def test_unhealthy(self):
        with self.assertRaises(RuntimeError):self.check([{'is_processing':False}],'loading')
    def test_external_endpoint_rejected(self):
        with self.assertRaises(ValueError):model_idle('http://example.com/v1')

class CircuitTests(unittest.TestCase):
    setUp = WorkerTests.setUp
    tearDown = WorkerTests.tearDown
    fake_reader = WorkerTests.fake_reader
    def test_http_failure_retains_pending_jobs_and_opens_circuit(self):
        self.fake_reader("return {'status':'needs_review'}")
        for i in range(3):self.store.enqueue('job'+str(i),PNG,{'element_id':'e','action_name':'a'},'replay')
        args=SimpleNamespace(enable_inference=True,strategy='fast',legacy_root=str(self.source),bindings=None,
                             allow_live=False,limit=36,watch=False,timeout=240)
        answer={'ok':False,'error':'HTTP 500 fixture','http_status':500,'server_error_body':'test body'}
        with patch('mission_inspection.worker.memory',return_value={'MemAvailable':4*1024**3}), \
             patch('mission_inspection.worker.run_child',return_value=answer):
            work(self.store,args)
        self.assertEqual(self.store.summary()['states'],{'error':1,'queued':2})
        self.assertIsNotNone(self.store.get('worker_halt'))
        with self.assertRaises(RuntimeError):work(self.store,args)
    def test_reader_source_mismatch_blocks_without_relabeling_image(self):
        self.fake_reader("return {'status':'needs_review'}")
        ident, _ = self.store.enqueue('job', PNG, {'element_id': 'e'}, 'replay')
        args = SimpleNamespace(enable_inference=True, strategy='fast', legacy_root=str(self.source), bindings=None,
                               allow_live=False, limit=1, watch=False, timeout=240)
        answer = {'ok': True, 'result': {'status': 'needs_review', 'candidate_value': 12,
                                       'source_sha256': 'wrong-pixels'}, 'worker_wall_seconds': 1}
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 4 * 1024**3}), \
             patch('mission_inspection.worker.run_child', return_value=answer):
            with self.assertRaises(RuntimeError):
                work(self.store, args)
        self.assertEqual(self.store.job(ident)['state'], 'blocked')
        self.assertIsNotNone(self.store.get('worker_halt'))
        self.assertEqual(self.store.job(ident)['result']['result']['source_sha256'], 'wrong-pixels')

    def test_post_result_pressure_keeps_returned_result(self):
        self.fake_reader("return {'status':'needs_review'}")
        self.store.enqueue('job',PNG,{'element_id':'e'},'replay')
        args=SimpleNamespace(enable_inference=True,strategy='fast',legacy_root=str(self.source),bindings=None,
                             allow_live=False,limit=36,watch=False,timeout=240)
        answer={'ok':True,'result':{'status':'needs_review','candidate_value':None},'worker_wall_seconds':1}
        with patch('mission_inspection.worker.memory',side_effect=[{'MemAvailable':4*1024**3},{'MemAvailable':1024},{'MemAvailable':1024}]), \
             patch('mission_inspection.worker.run_child',return_value=answer):
            work(self.store,args)
        self.assertEqual(self.store.jobs()[0]['state'],'done')
        # 1.6.5: low memory after a result is other extensions working; the worker waits, it does not halt
        self.assertIsNone(self.store.get('worker_halt'))
