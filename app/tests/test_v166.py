"""1.6.6: a thermal or acoustic stop's PTZ photo is skipped, and nothing is written to Orbit for it."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mission_inspection import worker
from mission_inspection.service_report import result_lines
from mission_inspection.store import Store


class Companions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'spool', disk_reserve=0)

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, name='OCPB1A-OCR420-1-70RA', group='2026-12-05T005949Z_UPW_PUMP'):
        ident, _ = self.store.enqueue('spot:S:1', b'\xff\xd8\xffptz\xff\xd9',
                                      {'action_name': name, 'group_name': group, 'channel': 'spot-cam-ptz'}, mode='live')
        return self.store.job(ident)

    def test_a_thermal_capture_at_the_same_stop_is_found(self):
        job = self.job()
        self.store.record('spot:S:2', 'skipped_not_inspection', {'action_name': job['metadata']['action_name'],
                          'group_name': job['metadata']['group_name'], 'channel': 'spot-cam-ir-raw'})
        self.store.record('spot:S:3', 'non_image_daq_file', {'data_id': {'channel': 'thermal-inspection_advanced-anomaly',
                          'action_id': {'group_name': job['metadata']['group_name'],
                                        'action_name': job['metadata']['action_name']}}})
        context = worker.asset_context(self.store, job, wait=0)
        self.assertEqual(context['companions'], ['thermal-inspection_advanced-anomaly', 'spot-cam-ir-raw'])

    def test_same_name_in_another_mission_does_not_count(self):
        job = self.job()
        self.store.record('spot:S:2', 'skipped_not_inspection', {'action_name': job['metadata']['action_name'],
                          'group_name': 'another run', 'channel': 'spot-cam-ir-raw'})
        self.assertEqual(worker.asset_context(self.store, job, wait=0)['companions'], [])

    def test_a_plain_gauge_stop_has_no_companion(self):
        job = self.job('OCPB1A-PI212-1-30RA')
        self.store.record('spot:S:2', 'metadata', {'action_name': 'OCPB1A-PI212-1-30RA',
                          'group_name': job['metadata']['group_name'], 'channel': 'spot-cam-ptz'})
        self.assertEqual(worker.asset_context(self.store, job, wait=0)['companions'], [])

    def test_photos_wait_for_the_rest_of_their_stop(self):
        self.assertGreaterEqual(worker.COMPANION_SETTLE, 10)

    def test_skipped_stops_are_listed_as_skipped(self):
        job = self.job()
        self.store.claim(['live'])
        self.store.finish(job['id'], 'done', {'ok': True, 'result': {'instrument': 'none', 'status': 'unreadable',
                          'reasons': ['No instrument at this inspection (a thermal inspection by another extension)']}})
        line = result_lines(self.store, 5)[0]
        self.assertIn('SKIPPED', line)
        self.assertIn('thermal', line)


class Reader(unittest.TestCase):
    def test_a_companion_makes_the_stop_none_unless_tagged(self):
        from mission_inspection import hybrid
        reader = hybrid.Hybrid.__new__(hybrid.Hybrid)
        reader.assets = mock.Mock(hint=mock.Mock(return_value={'family': 'display', 'source': 'asset_table'}))
        reader.hints = mock.Mock()
        reader._unit = lambda u: u
        hint = reader._hint({'companions': ['spot-cam-ir-raw']}, {'action_name': 'OCPB1A-OCR420-1-70RA'})
        self.assertEqual((hint['family'], hint['source']), ('none', 'companion'))
        hint = reader._hint({'companions': ['spot-cam-ir-raw'], 'custom_metadata': ['type=display']},
                            {'action_name': 'OCPB1A-OCR420-1-70RA'})
        self.assertEqual(hint['family'], 'display')
        hint = reader._hint({}, {'action_name': 'OCPB1A-OCR420-1-70RA'})
        self.assertEqual(hint['family'], 'display')


if __name__ == '__main__':
    unittest.main()
