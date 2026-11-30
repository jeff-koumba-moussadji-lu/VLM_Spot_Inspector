"""Contract tests using the genuine Spot protobufs and simulated retained captures."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mission_inspection.daq_history import (BoundedDAQ, History, actions, import_rows, main,
                                            payload, select_rows, stamp)
from mission_inspection.store import Store
from mission_inspection.util import encode, sha

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
    from bosdyn.api.data_chunk_pb2 import DataChunk
    from bosdyn.util import RobotTimeConverter
except ImportError:
    pb = None


def record(i, when, group, name, channel, image=True):
    r = pb.QueryStoredCaptureResult()
    ident = r.data_id
    ident.id, ident.channel = i, channel
    ident.action_id.group_name, ident.action_id.action_name = group, name
    ident.action_id.timestamp.seconds = when
    if image:
        r.image.image.data = b'\xff\xd8\xff' + bytes([i])
    else:
        r.data.data, r.data.file_extension = b'value', '.txt'
    return r


class SimulatedDAQ:
    def __init__(self, inclusive, limit):
        self.inclusive, self.limit = inclusive, limit
        self.items = [
            record(1, 10, 'reused', 'camera', 'cam'),  # outside the selected window
            record(2, 21, 'reused', 'read', 'cam'),
            record(3, 21, 'reused', 'read', 'cam'),  # multiple photos per action and channel
            record(4, 22, 'other', 'read', 'cam'),
            record(5, 23, 'reused', 'read', 'project-gauge-ai/annotated'),
            record(6, 24, 'reused', 'other', 'cam', False),
            record(7, 25, 'reused', 'read', 'cam'),  # second run with same action/group name
        ]

    def page(self, q):
        assert q.include_large and q.include_images and q.include_data
        res = pb.QueryStoredCapturesResponse(max_capture_id=999)
        for r in self.items:
            d = r.data_id
            if d.id < q.captures_from_id or (not self.inclusive and d.id == q.captures_from_id):
                continue
            if not stamp(q.time_range.from_timestamp) <= stamp(d.action_id.timestamp) <= stamp(q.time_range.to_timestamp):
                continue
            if q.action_ids and d.action_id not in q.action_ids:
                continue
            if q.channels and d.channel not in q.channels:
                continue
            new = res.results.add()
            if q.only_include_identifiers:
                new.data_id.CopyFrom(d)
            else:
                new.CopyFrom(r)
            if len(res.results) >= self.limit:
                break
        return res


@unittest.skipUnless(pb, 'requires Spot SDK protobufs')
class DAQHistoryTests(unittest.TestCase):
    def test_both_cursor_conventions_small_pages_and_narrow_selection(self):
        for inclusive in [True, False]:
            for limit in [1, 2, 50]:
                with self.subTest(inclusive=inclusive, limit=limit):
                    client = SimulatedDAQ(inclusive, limit)
                    h = History(client.page, pb.QueryParameters, RobotTimeConverter(0), 20, 26, 7)
                    groups = actions(h.inventory())
                    self.assertEqual(sorted(groups), ['other', 'reused'])
                    selected = select_rows(groups['reused'], '1-2')
                    self.assertEqual([x.id for x in selected], [2, 3, 6])
                    for ident in selected[:2]:
                        image, meta = h.fetch(ident)
                        self.assertTrue(image.endswith(bytes([ident.id])))
                        self.assertEqual(meta['data_id']['action_id']['group_name'], 'reused')
                    self.assertIsNone(h.fetch(selected[2])[0])

    def test_import_dedup_matches_live_key_and_preserves_existing_cursor(self):
        client = SimulatedDAQ(True, 2)
        h = History(client.page, pb.QueryParameters, RobotTimeConverter(0), 20, 26, 7)
        ids = select_rows(actions(h.inventory())['reused'], '1')
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp, disk_reserve=0)
            ns = 'spot:serial:epoch:' + sha(encode({'group': None}).encode())[:12]
            store.set('daq_cursor:' + ns, 700)
            data, meta = h.fetch(ids[0])
            store.enqueue(ns + ':2', data, meta, mode='live')
            counts = import_rows(h, store, 'serial', 'epoch', ids)
            self.assertEqual((counts['new'], counts['already_present']), (1, 1))
            self.assertEqual(import_rows(h, store, 'serial', 'epoch', ids)['already_present'], 2)
            self.assertEqual(store.get('daq_cursor:' + ns), 700)
            with store.connection() as db:
                rows = db.execute('SELECT * FROM jobs ORDER BY source_key').fetchall()
                self.assertEqual([row['mode'] for row in rows], ['live'] * 2)
                self.assertEqual([json.loads(row['metadata'])['robot_capture_id'] for row in rows], [2, 3])
            client.items = [client.items[2]]
            counts = import_rows(h, store, 'serial', 'epoch', ids)
            self.assertEqual((counts['missing_or_invalid'], counts['already_present']), (1, 1))

    def test_recovery_enrolls_file_channel_once_and_live_follows_future_photo(self):
        from types import SimpleNamespace
        from mission_inspection.daq_files import FilePoller, observed_channels
        from mission_inspection.daq_history import payload
        client = SimulatedDAQ(True, 2)
        first = client.items[1]
        first.data.data, first.data.file_extension = b'\xff\xd8\xfforiginal', 'jpeg'
        h = History(client.page, pb.QueryParameters, RobotTimeConverter(0), 20, 26, 7)
        ids = select_rows(actions(h.inventory())['reused'], '1')
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp, disk_reserve=0)
            counts = import_rows(h, store, 'S', 'e', ids)
            self.assertEqual(counts['new'], 2)
            entry = observed_channels(store, 'S', 'e')
            self.assertEqual(entry, [{'channel': 'cam', 'after_id': 7}])
            future = record(8, 27, 'next run', 'gauge', 'cam', False)
            future.data.data, future.data.file_extension = b'\xff\xd8\xffnext', 'jpg'
            client.items.append(future)
            h.maximum = 8
            self.assertEqual(import_rows(h, store, 'S', 'e', ids)['already_present'], 2)
            self.assertEqual(observed_channels(store, 'S', 'e'), entry)
            ns = 'spot:S:e:' + sha(encode({'group': None}).encode())[:12]
            native = SimpleNamespace(store=store, namespace=ns, group=None, semantics='inclusive',
                                     factory=pb.QueryParameters, query=pb.QueryParameters)
            def file_page(q):
                self.assertEqual(list(q.channels), ['cam'])
                self.assertEqual(q.captures_from_id, 8)
                self.assertTrue(q.include_data and q.include_large)
                res = pb.QueryStoredCapturesResponse()
                if q.only_include_identifiers:
                    res.results.add().data_id.CopyFrom(future.data_id)
                else:
                    self.assertEqual(list(q.action_ids), [future.data_id.action_id])
                    res.results.add().CopyFrom(future)
                return res
            poller = FilePoller(store, 'S', 'e', native)
            self.assertEqual(poller._channel(entry[0], 8, file_page, payload, None), (1, 1))
            with store.connection() as db:
                job = db.execute('SELECT * FROM jobs WHERE source_key=?', (ns + ':8',)).fetchone()
                self.assertEqual(job['mode'], 'live')
                self.assertEqual(json.loads(job['metadata'])['timestamp_clock'], 'robot_unsynchronized')
            self.assertIsNone(store.get('daq_cursor:' + ns))

    def test_preview_with_installed_sdk_never_initializes_spool_or_fetches_payload(self):
        robot, client = Mock(), Mock()
        robot._time_sync_thread = None
        robot.time_sync.endpoint.get_robot_time_converter.return_value = RobotTimeConverter(0)
        client.query_max_capture_id.return_value = 7
        server = SimulatedDAQ(True, 3)
        with tempfile.TemporaryDirectory() as tmp:
            config, spool = Path(tmp) / 'cfg.json', Path(tmp) / 'spool'
            config.write_text(json.dumps(dict(source='daq', robot='robot', epoch='epoch', username='user')))
            with patch.dict(os.environ, {'MISSION_SPOOL': str(spool)}), \
                 patch('mission_inspection.daq_history.connect', return_value=(robot, client, pb.QueryParameters, 'S')), \
                 patch('mission_inspection.daq_history.BoundedDAQ') as transport:
                transport.return_value.page.side_effect = server.page
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = main(['--list', '--config', str(config), '--since', '1970-01-01T00:00:20Z',
                                 '--until', '1970-01-01T00:00:26Z'])
                self.assertEqual(code, 0)
                self.assertFalse(spool.exists())
                self.assertTrue(all(call.args[0].only_include_identifiers
                                    for call in transport.return_value.page.call_args_list))
                self.assertIn('1970-01-01T00:00:21', out.getvalue())
                self.assertIn('#2 channel=', out.getvalue())
                self.assertNotIn('project-gauge-ai/', out.getvalue())

    def test_record_cap_and_unordered_ids_fail_closed(self):
        client = SimulatedDAQ(True, 2)
        h = History(client.page, pb.QueryParameters, RobotTimeConverter(0), 20, 26, 7)
        with patch('mission_inspection.daq_history.MAX_IDS', 1), self.assertRaisesRegex(RuntimeError, 'Narrow'):
            h.inventory()
        client.items.reverse()
        with self.assertRaisesRegex(RuntimeError, 'unordered'):
            h.inventory()

    def test_large_jpeg_requires_whole_ordered_file(self):
        data = b'\xff\xd8\xffexample'
        first, second = record(2, 21, 'a', 'b', 'c'), record(2, 21, 'a', 'b', 'c')
        for row, start, part in ((first, 0, data[:3]), (second, 3, data[3:])):
            row.large_data.offset, row.large_data.file_extension = start, '.jpg'
            row.large_data.chunk.total_size, row.large_data.chunk.data = len(data), part
        out, meta = payload([second, first], RobotTimeConverter(0))
        self.assertEqual(out, data)
        self.assertEqual(meta['daq_payload_type'], 'large_data')
        _, meta_unsynced = payload([second, first], None)
        self.assertEqual(meta_unsynced['timestamp_clock'], 'robot_unsynchronized')
        self.assertEqual(meta_unsynced['timestamp'], meta_unsynced['robot_timestamp'])
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            payload([first], RobotTimeConverter(0))

    def test_authenticated_stream_with_real_protobuf_chunks(self):
        from bosdyn.api.header_pb2 import CommonError
        res = pb.QueryStoredCapturesResponse()
        res.header.error.code = CommonError.CODE_OK
        res.results.add().data_id.id = 7
        wire = res.SerializeToString()
        flags = []

        class Stream:
            def __iter__(self):
                yield DataChunk(data=wire[:3], total_size=len(wire))
                yield DataChunk(data=wire[3:], total_size=len(wire))
            def cancel(self):
                flags.append('closed')

        class Processor:
            def mutate(self, req):
                req.header.client_name = 'expected'

        def rpc(req, timeout):
            self.assertEqual(req.header.client_name, 'expected')
            self.assertTrue(req.query.include_large)
            return Stream()

        transport = BoundedDAQ.__new__(BoundedDAQ)
        transport.calls, transport.remaining, transport.records = 0, 10000, 0
        transport.client = type('Client', (), {'request_processors': [Processor()], 'response_processors': []})()
        transport.stub = type('Stub', (), {'QueryStoredCaptures': staticmethod(rpc)})()
        self.assertEqual(transport.page(pb.QueryParameters(include_large=True)), res)
        self.assertEqual((transport.calls, transport.remaining, transport.records, flags),
                         (1, 10000-len(wire), 1, ['closed']))

    def test_response_byte_cap_cancels_stream_before_join(self):
        class Stream:
            closed = False
            def __iter__(self):
                yield DataChunk(data=b'abc', total_size=100)
            def cancel(self):
                self.closed = True
        stream = Stream()
        transport = BoundedDAQ.__new__(BoundedDAQ)
        transport.calls, transport.remaining = 0, 4
        transport.client = type('Client', (), {'request_processors': []})()
        transport.stub = type('Stub', (), {'QueryStoredCaptures': staticmethod(lambda *args, **kwargs: stream)})()
        with self.assertRaisesRegex(RuntimeError, 'byte limit'):
            transport.page(pb.QueryParameters())
        self.assertTrue(stream.closed)
