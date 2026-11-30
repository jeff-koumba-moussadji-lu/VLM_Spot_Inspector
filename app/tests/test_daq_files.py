"""Verify enrolled native file channels survive restart and can never advance on a bad image."""
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from mission_inspection.collector import Poller
from mission_inspection.daq_files import FilePoller, observed_channels, remember_channel
from mission_inspection.store import Store
from mission_inspection.util import sha

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
except ImportError:
    pb = None


class Enrollment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)

    def test_enrollment_is_scoped_and_cannot_be_reset_by_reimport(self):
        remember_channel(self.store, 'S', 'E', 'CAM', 17)
        remember_channel(self.store, 'S', 'E', 'CAM', 25)
        remember_channel(self.store, 'S', 'next-epoch', 'other', 38)
        self.assertEqual(observed_channels(self.store, 'S', 'E'), [{'channel': 'CAM', 'after_id': 17}])
        self.assertEqual(observed_channels(self.store, 'other-robot', 'E'), [])
        with self.assertRaises(ValueError):
            remember_channel(self.store, 'S', 'E', 'project-gauge-ai/overlay', 42)


@unittest.skipUnless(pb, 'requires actual Spot SDK protos')
class FileBodies(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, disk_reserve=0)
        self.client = MagicMock()
        self.native = Poller(self.store, self.client, pb.QueryParameters, 'ns', group='mission-group')
        self.native.semantics = 'inclusive'
        self.follower = FilePoller(self.store, 'S', 'E', self.native)
        self.cursor = 'daq_file_cursor:ns:' + sha(b'CAM')
        self.current_data = b'\xff\xd8\xff1234'
        self.ext = '.jpg'
        self.variant = 'data'
        self.part_offsets = None
        self.body_requests = []
        self.client.query_max_capture_id.return_value = 43
        self.page_mock = patch('mission_inspection.daq_history.BoundedDAQ')
        self.transport = self.page_mock.start()
        self.addCleanup(self.page_mock.stop)
        self.transport.return_value.page.side_effect = self.page

    def page(self, q):
        self.assertIsInstance(q, pb.QueryParameters)
        self.assertTrue(q.include_data and q.include_large)
        self.assertFalse(q.include_images)
        self.assertEqual(list(q.channels), ['CAM'])
        res = pb.QueryStoredCapturesResponse()
        if q.only_include_identifiers:
            self.assertEqual([a.group_name for a in q.action_ids], ['mission-group'])
        else:
            self.assertEqual(q.action_ids[0].group_name, 'mission-group')
            self.assertEqual(q.action_ids[0].action_name, 'gauge')
            self.assertEqual(q.action_ids[0].timestamp.seconds, 170)
            self.body_requests.append(q)
        inclusive = self.native.semantics == 'inclusive'
        if q.captures_from_id > 42 or (not inclusive and q.captures_from_id == 42):
            return res
        parts = [(0, self.current_data)]
        if self.variant == 'large_data' and not q.only_include_identifiers:
            parts = self.part_offsets or [(0, self.current_data[:3]), (3, self.current_data[3:])]
        for offset, data in parts:
            row = res.results.add()
            i = row.data_id
            i.id, i.channel = 42, 'CAM'
            i.action_id.action_name, i.action_id.group_name = 'gauge', 'mission-group'
            i.action_id.timestamp.seconds = 170
            if q.only_include_identifiers:
                continue
            dest = getattr(row, self.variant)
            dest.file_extension = self.ext
            if self.variant == 'data':
                dest.data = data
            else:
                dest.offset = offset
                dest.chunk.total_size, dest.chunk.data = len(self.current_data), data
        return res

    def test_unknown_channels_do_not_request_file_identifiers_or_bodies(self):
        self.assertEqual(self.follower.once(None), (0, []))
        self.transport.assert_not_called()
        self.client.query_max_capture_id.assert_not_called()

    def test_normal_file_enrolled_after_native_cursor_passes_id(self):
        self.store.set(self.native.key, 99)
        remember_channel(self.store, 'S', 'E', 'CAM', 41)
        self.assertEqual(self.follower.once(None), (1, ['CAM']))
        meta = self.store.jobs()[0]['metadata']
        self.assertEqual(meta['daq_payload_type'], 'data')
        self.assertEqual(meta['timestamp_clock'], 'robot_unsynchronized')
        self.assertEqual(self.store.get(self.cursor), 42)
        self.assertEqual(self.store.get(self.native.key), 99)
        restarted = FilePoller(self.store, 'S', 'E', self.native)
        self.assertEqual(restarted.once(None)[0], 0)
        self.assertEqual(len(self.body_requests), 1)

    def test_partial_large_file_preserves_cursor_and_complete_retry_enqueues_one(self):
        self.native.semantics = 'exclusive'
        self.variant = 'large_data'
        self.part_offsets = [(0, self.current_data[:3])]
        remember_channel(self.store, 'S', 'E', 'CAM', 41)
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            self.follower.once(None)
        self.assertIsNone(self.store.get(self.cursor))
        self.assertFalse(self.store.jobs())
        self.part_offsets = None
        self.assertEqual(self.follower.once(None)[0], 1)
        self.assertEqual(self.store.jobs()[0]['metadata']['daq_payload_type'], 'large_data')
        self.assertEqual(self.follower.once(None)[0], 0)

    def test_nonimage_has_a_disposition_before_checkpoint(self):
        self.ext, self.current_data = '.json', b'{}'
        remember_channel(self.store, 'S', 'E', 'CAM', 41)
        self.assertEqual(self.follower.once(None)[0], 0)
        self.assertEqual(self.store.get(self.cursor), 42)
        with self.store.connection() as db:
            row = db.execute("SELECT kind FROM records WHERE source_key='ns:42'").fetchone()
        self.assertEqual(row[0], 'non_image_daq_file')

    def test_bounded_payload_failure_is_never_acknowledged(self):
        remember_channel(self.store, 'S', 'E', 'CAM', 41)
        def oversized(q):
            if q.only_include_identifiers:
                return self.page(q)
            raise RuntimeError('DAQ byte limit')
        self.transport.return_value.page.side_effect = oversized
        with self.assertRaisesRegex(RuntimeError, 'byte limit'):
            self.follower.once(None)
        self.assertIsNone(self.store.get(self.cursor))
