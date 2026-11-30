"""Version 1.1.1: readings also written as metadata.key_results, the shape Orbit's own thermal
inspection stores (export of VN_SS6 - UPW - RODI Mission 1, 19 Nov 2026)."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mission_inspection.daq_publish import _build_payloads, orbit_key_results   # noqa: E402
from mission_inspection.store import Store   # noqa: E402

try:
    from bosdyn.api import data_acquisition_pb2  # noqa: F401
    from google.protobuf.json_format import MessageToDict
    HAS_SDK = True
except ImportError:
    HAS_SDK = False

PNG = (ROOT / 'examples/transport_fixture.png').read_bytes()

# Exactly as Orbit's thermal inspection stored it (SS6-TI241-1B-02RA ..._isotherm.json).
THERMAL_RECORD = {'units': 'K', 'value': 311.2, 'roi': 'Region 1', 'name': 'Max Temperature'}


def card_field(label, text, unit, status):
    return {'label': label, 'text': text, 'unit': unit, 'status': status}


def display_row():
    """Inspection3 on 1.1.0 replay: two READ values, one REVIEW value."""
    return {'status': 'needs_review', 'physical_asset_id': 'OCR_GTA_CHL', 'readings': [{}],
            'card': {'fields': [card_field('Temperature', '65.4', '°F', 'ok'),
                                card_field('Pressure', '104.3', 'PSI', 'needs_review'),
                                card_field('Dew Point', '-165.8', '°F', 'ok')]},
            'timings': {'total_seconds': 41.0}}


class KeyResultShape(unittest.TestCase):
    def document(self, row):
        from mission_inspection.daq_publish import reading_summary
        return {'summary': reading_summary(row), 'physical_asset_id': row.get('physical_asset_id')}

    def test_same_keys_and_types_as_orbits_thermal_record(self):
        results = orbit_key_results(self.document(display_row()))
        self.assertTrue(results)
        for item in results:
            self.assertEqual(set(item), set(THERMAL_RECORD))
            self.assertIsInstance(item['value'], float)
            self.assertIsInstance(item['units'], str)

    def test_every_value_and_the_reading_status_are_listed(self):
        # 1.4.0: REVIEW values are reported too (the data platform judges); the verdict is 'Reading status'
        results = orbit_key_results(self.document(display_row()))
        self.assertEqual([(r['name'], r['value'], r['units']) for r in results],
                         [('Temperature', 65.4, '°F'), ('Pressure', 104.3, 'PSI'), ('Dew Point', -165.8, '°F'),
                          ('Reading status', 1.0, '')])
        # 1.2.4: one heading for all our values in Orbit's Key Results panel
        self.assertEqual({r['roi'] for r in results}, {'Gauge AI'})

    def test_non_numeric_values_are_left_out(self):
        row = display_row()
        row['card']['fields'] = [card_field('Pressure', '104.3', 'PSI', 'needs_review'),
                                 card_field('State', 'RUN', None, 'ok'), card_field('Level', 'nan', '%', 'ok')]
        self.assertEqual([(r['name'], r['value']) for r in orbit_key_results(self.document(row))],
                         [('Pressure', 104.3), ('Reading status', 1.0)])
        self.assertEqual(orbit_key_results({}), [])

    def test_roi_falls_back_when_no_asset_id(self):
        row = display_row()
        row.pop('physical_asset_id')
        # 1.2.4: the heading no longer depends on the Asset ID (shown by Orbit under Action Metadata)
        self.assertEqual({r['roi'] for r in orbit_key_results(self.document(row))}, {'Gauge AI'})


@unittest.skipUnless(HAS_SDK, 'Optional bosdyn-api is not installed')
class PublishedRecord(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name, disk_reserve=0)
        self.original = {'action_id': {'group_name': 'mission-run-17', 'action_name': 'Inspection3',
                                       'timestamp': '2026-11-20T00:59:00Z'},
                         'channel': 'spot-cam-ptz', 'data_name': 'ptz', 'id': '77'}
        ident, _ = self.store.enqueue('spot:ROBOT123:epoch:77', PNG,
                                      {'provenance': 'live_daq_store', 'data_id': self.original}, 'live')
        self.store.claim(['live'])
        self.store.finish(ident, 'done', {'result': display_row()})
        self.job = self.store.job(ident)

    def tearDown(self):
        self.tmp.cleanup()

    def metadata(self):
        payloads = _build_payloads(self.store, self.job, self.original, self.job['result'])
        return [p for p in payloads if p[1] == 'store_metadata'][0]

    def test_reading_record_carries_only_the_document(self):
        # 1.2.4: the flat key_results copy (ignored by Orbit) moved to its own record, see test_v124
        associated = self.metadata()[2]
        data = MessageToDict(associated.metadata)['data']
        self.assertEqual(set(data), {'project_gauge_ai'})

    def test_document_bytes_and_hash_unchanged_by_key_results(self):
        first = self.metadata()
        second = self.metadata()     # retry from the frozen document
        self.assertEqual(first[4], second[4])
        self.assertEqual(MessageToDict(first[2].metadata), MessageToDict(second[2].metadata))
        frozen = (self.store.root / 'publications' / self.job['id'] / ('a' + str(self.job['attempts'])) /
                  'document.json').read_text()
        self.assertNotIn('key_results', frozen)


# Version check moved to test_v120.py.


if __name__ == '__main__':
    unittest.main()
