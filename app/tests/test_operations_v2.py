import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from mission_inspection.store import Store
from mission_inspection.util import atomic_json
from mission_inspection.worker import resolve_element
from mission_inspection.operations import draft_live_bindings
from mission_inspection.services import launch_or_reuse

PNG = (Path(__file__).parents[1]/'examples/transport_fixture.png').read_bytes()

class OperationsTests(unittest.TestCase):
    def test_daq_ambiguous_cross_mission_name_requires_scope(self):
        job={'mode':'live','metadata':{'provenance':'live_daq_store','action_name':'Gauge 1','channel':'cam','group_name':'run1'}}
        b={'action_name':'Gauge 1','channel':'cam','approved':True,'approved_by':'operator','element_id':'e'}
        with self.assertRaises(RuntimeError): resolve_element(job,{'bindings':[b]})
        b['group_name']='run1'; self.assertEqual(resolve_element(job,{'bindings':[b]}),'e')
        b['group_name']='run2'
        with self.assertRaises(RuntimeError): resolve_element(job,{'bindings':[b]})
        del b['group_name'];b['globally_unique_action']=True
        self.assertEqual(resolve_element(job,{'bindings':[b]}),'e')

    def test_stable_element_identity_takes_priority_over_display_name(self):
        job={'mode':'live','metadata':{'orbit_site_element_uuid':'element-1','action_name':'Gauge new name','channel':'cam'}}
        b={'orbit_site_element_uuid':'element-1','action_name':'old','channel':'cam','approved':True,'approved_by':'operator','element_id':'e'}
        self.assertEqual(resolve_element(job,{'bindings':[b]}),'e')

    def test_repeated_group_names_do_not_create_duplicate_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);store=Store(root/'data',disk_reserve=0)
            atomic_json(root/'legacy/config/assets.json',{'assets':[{'element_id':'e'}]})
            for i in range(2): store.enqueue(str(i),PNG,{'provenance':'live_daq_store','action_name':'a','channel':'c','group_name':str(i)},mode='live')
            draft_live_bindings(store,{'legacy_root':str(root/'legacy')},root/'draft.json')
            rows=json.loads((root/'draft.json').read_text())['bindings']
            self.assertEqual(len(rows),1);self.assertFalse(rows[0]['globally_unique_action'])

    def test_matching_managed_collector_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(tmp,disk_reserve=0)
            record={'command':['collect','--start-now'],'pid':123}
            atomic_json(store.root/'service-collector.json',record)
            with patch('mission_inspection.services.owned_running',return_value=True), patch('mission_inspection.services.launch') as launch:
                self.assertEqual(launch_or_reuse(store,'collector',record['command']),record)
                launch.assert_not_called()
                with self.assertRaises(RuntimeError):launch_or_reuse(store,'collector',['different'])
