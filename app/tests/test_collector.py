import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from mission_inspection.collector import Poller, scalar_max
from mission_inspection.store import Store, CapacityError
PNG=(Path(__file__).parents[1]/'examples/transport_fixture.png').read_bytes()
class Actions(list):
    def add(self,**kwargs): self.append(N(**kwargs))
class Query:
    def __init__(self,**kwargs):
        self.captures_from_id=0;self.only_include_identifiers=False;self.action_ids=Actions()
        self.__dict__.update(kwargs)
class Client:
    def __init__(self,ids,inclusive=True,page=2):
        self.ids=ids;self.inclusive=inclusive;self.page=page;self.calls=[]
    def query_max_capture_id(self,**kwargs):return max(self.ids) if self.ids else 0
    def query_stored_captures(self,q,**kwargs):
        self.calls.append(q)
        selected=[i for i in self.ids if i>=q.captures_from_id] if self.inclusive else [i for i in self.ids if i>q.captures_from_id]
        return N(results=[N(data_id=N(id=i)) for i in sorted(selected)[:self.page]],max_capture_id=999999)
def decode(r): return r.data_id.id,'image',PNG,{'action_name':'action-'+str(r.data_id.id)}
class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,disk_reserve=0)
    def tearDown(self):self.tmp.cleanup()
    def poller(self,client):return Poller(self.store,client,Query,'robot:epoch',decoder=decode)
    def test_max_is_integer_in_sdk(self):self.assertEqual(scalar_max(7),7)
    def test_max_message_also_accepted(self):self.assertEqual(scalar_max(N(max_capture_id=7)),7)
    def test_pagination_inclusive_no_id_skipped(self):
        p=self.poller(Client([1,2,3,4,5],True));p.initialise(after_id=0)
        for _ in range(4):p.once()
        self.assertEqual(len(self.store.jobs()),5)
        self.assertEqual(self.store.get(p.key),5)
    def test_pagination_exclusive_no_id_skipped(self):
        p=self.poller(Client([1,2,3,4,5],False));p.initialise(after_id=0)
        for _ in range(4):p.once()
        self.assertEqual(len(self.store.jobs()),5)
    def test_response_max_is_not_used_as_cursor(self):
        p=self.poller(Client([1,2,3,4,5],False));p.initialise(after_id=0);p.once()
        self.assertEqual(self.store.get(p.key),2)
    def test_start_now_skips_only_initial_history(self):
        c=Client([1,2]);p=self.poller(c);self.assertEqual(p.initialise(start_now=True),2)
        c.ids.extend([3,4]);self.assertEqual(p.initialise(start_now=True),2)
        p.once();self.assertEqual(len(self.store.jobs()),2)
    def test_capture_store_reset_is_not_silent(self):
        c=Client([10]);p=self.poller(c);p.initialise(start_now=True);c.ids=[1]
        with self.assertRaises(RuntimeError):p.once()
        self.assertEqual(self.store.get(p.key),10)
    def test_checkpoint_follows_durable_save(self):
        p=self.poller(Client([1,2],False));p.initialise(after_id=0);self.store.max_pending=1
        with self.assertRaises(CapacityError):p.once()
        self.assertEqual(self.store.get(p.key),1)
        self.assertEqual(len(self.store.jobs()),1)
    def test_restart_does_not_duplicate(self):
        c=Client([1,2],True);p=self.poller(c);p.initialise(after_id=0);p.once()
        p2=self.poller(c);p2.initialise(after_id=0);p2.once()
        self.assertEqual(len(self.store.jobs()),2)
    def test_empty_store_then_first_capture(self):
        c=Client([],True);p=self.poller(c);p.initialise(start_now=True);self.assertEqual(p.once(),0)
        c.ids=[1];self.assertEqual(p.once(),1)
    def test_first_connect_requires_deliberate_history_choice(self):
        with self.assertRaises(ValueError):self.poller(Client([1])).initialise()
