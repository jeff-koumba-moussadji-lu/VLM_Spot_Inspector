"""Run with a real installed Spot SDK; skipped, explicitly, in offline stdlib tests."""
import unittest
try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
    SDK=True
except ImportError:
    SDK=False
from mission_inspection.collector import decode_record

@unittest.skipUnless(SDK,'Spot SDK not installed: real protobuf/schema tests not executed')
class ActualSDKTests(unittest.TestCase):
    def test_query_schema(self):
        q=pb.QueryParameters(captures_from_id=17,include_images=True,include_metadata=True,order_descending=False)
        self.assertEqual(q.captures_from_id,17)
    def test_decode_real_image_proto(self):
        record=pb.QueryStoredCaptureResult()
        record.data_id.id=7
        record.data_id.action_id.action_name='a'
        record.data_id.action_id.group_name='group'
        record.image.image.data=b'\xff\xd8\xffx'
        ident,kind,data,meta=decode_record(record)
        self.assertEqual((ident,kind,data),(7,'image',b'\xff\xd8\xffx'))
        self.assertNotIn('data',meta['image_capture'].get('image',{}))
    def test_decode_real_metadata_proto(self):
        record=pb.QueryStoredCaptureResult();record.data_id.id=8
        record.metadata.metadata.data.update({'element_id':'test'})
        self.assertEqual(decode_record(record)[1],'metadata')
