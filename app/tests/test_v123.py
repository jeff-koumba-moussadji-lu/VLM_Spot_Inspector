"""Version 1.2.3: the collector never reads the live service's own output again."""
import functools
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mission_inspection.store import Store  # noqa: E402
from mission_inspection.util import sha  # noqa: E402

try:
    from bosdyn.api import data_acquisition_store_pb2 as pb
    from mission_inspection.collector import Poller, decode_record
    from test_pipeline_end_to_end import FixtureRobotStore
    from PIL import Image
    HAS_SDK = True
except ImportError:
    HAS_SDK = False


def jpeg(colour):
    out = io.BytesIO()
    Image.new('RGB', (40, 30), colour).save(out, format='JPEG')
    return out.getvalue()


@unittest.skipUnless(HAS_SDK, 'Spot SDK not installed')
class LiveOutputIsNotReadAgain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)
        self.robot = None
        self.next_id = 100

    def tearDown(self):
        self.tmp.cleanup()

    def stored(self, channel, data):
        response = pb.QueryStoredCapturesResponse()
        record = response.results.add()
        record.data_id.id = self.next_id
        self.next_id += 1
        record.data_id.channel = channel
        record.data_id.data_name = 'x%d' % record.data_id.id
        record.data_id.action_id.action_name = 'Inspection3'
        record.data_id.action_id.group_name = 'g'
        record.data_id.action_id.timestamp.FromSeconds(int(time.time()))
        record.image.image.data = data
        if self.robot is None:
            self.robot = FixtureRobotStore(record)
            self.poller = Poller(self.store, self.robot, pb.QueryParameters, 'spot:R:epoch',
                                 decoder=functools.partial(decode_record, time_converter=N(
                                     local_seconds_from_robot_timestamp=lambda s: s.ToSeconds())))
            self.poller.initialise(after_id=record.data_id.id - 1)
        else:
            self.robot.records.append(record)
        return self.poller.once()

    def test_images_on_the_live_service_channels_are_ignored(self):
        self.assertEqual(self.stored('spot-gauge-ai-reader_gauge-reading_reading', jpeg('red')), 0)
        self.assertEqual(self.stored('spot-gauge-ai-reader', jpeg('blue')), 0)
        self.assertEqual(self.store.jobs(), [])

    def test_bytes_the_live_service_returned_are_ignored_whatever_the_channel(self):
        answer = jpeg('green')
        self.store.set('live_output:' + sha(answer), {'job': 'j', 'at': time.time()})
        self.assertEqual(self.stored('some-other-name', answer), 0)
        self.assertEqual(self.stored('spot-cam-ptz', jpeg('white')), 1, 'the plain PTZ photo is still read')
        self.assertEqual([j['metadata']['channel'] for j in self.store.jobs()], ['spot-cam-ptz'])


@unittest.skipUnless(HAS_SDK, 'Spot SDK not installed')
class LiveAnswerIsRecorded(unittest.TestCase):
    def test_build_response_records_the_returned_image(self):
        from bosdyn.api import image_pb2
        from mission_inspection import live_service
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp, disk_reserve=0)
            ident, _ = store.enqueue('ncb:r', jpeg('grey'), {'provenance': 'network_compute'}, 'ncb')
            store.claim(['ncb'])
            store.finish(ident, 'done', {'ok': True, 'result': {'status': 'ok', 'readings': []}})
            source = image_pb2.ImageCaptureAndSource()
            source.source.name = 'ptz'
            response = live_service.build_response(store, store.job(ident), source)
            data = response.output_images['reading'].image_response.shot.image.data
            self.assertEqual(store.get('live_output:' + sha(data))['job'], ident)




if __name__ == '__main__':
    unittest.main()
