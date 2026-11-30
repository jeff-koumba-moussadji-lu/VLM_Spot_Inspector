"""Version 1.3.0: plant tags are not read as scales, the asset table, no-instrument stops, the mismatch guard."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gauge_reader import hints  # noqa: E402
from mission_inspection import asset_table, key_results  # noqa: E402

try:
    import cv2  # noqa: F401
    import numpy  # noqa: F401
    VISION = True
except ImportError:
    VISION = False

# Real Orbit Asset IDs from the 2026-11-22 mission exports (33 missions, 5 sites).
# The first group was misread by 1.2.3 as dials with a °C scale ("-20C" -> 20 °C).
MISREAD_BY_123 = ['FB1A-HX243-2C-40', 'FB1A-VP243-2C-40', 'OCPB1A-UVR420-1A-20C', 'OCPB1A-UVR420-1B-20C',
                  'OCPB1A-UVR420-1C-20A', 'OCPB1A-UVR420-1C-20B', 'OCPB1A-UVR420-1C-20C', 'OCPB1A-UVR420-1C-20D',
                  'OCPB1A-UVR420-2A-20C', 'OCPB1A-UVR420-2B-20C', 'OCPB1A-UVR420-2C-20A', 'OCPB1A-UVR420-2C-20B',
                  'OCPB1A-UVR420-2C-20C', 'OCPB1A-UVR420-2C-20D', 'SS6-MMF241-01C']
PLANT_TAGS = ['OCBC1-AFD111-1-00', 'OCBC1-PMP111-10-00', 'OC33-PMP111-4-00', 'FB1A-49%HF-CDM-1', 'FB1A-10%KOH-CDM-1',
              'OCPB1A-MP241-1/10-42', 'F42-PB1A-RO242-3-30', 'F42-PB1A-AFD241-6-74', 'OCPB1A-AFD118-1-20',
              'OCPB1A-DR212-1-30', 'D1X3A-PMP243-1-80', 'FB1A-FI243-1-40RA', 'FB1A-AFD-243-1A-10', 'OCBC1-AFD114-1-15']


class PlantTags(unittest.TestCase):
    def test_plant_tags_give_no_scale_and_no_unit(self):
        for tag in MISREAD_BY_123 + PLANT_TAGS:
            h = hints.parse(tag, 'Inspection')
            self.assertEqual((h['lo'], h['hi'], h['unit']), (None, None, None), tag)
            self.assertIn(h['family'], (None, 'display'), tag)

    def test_vfd_tags_still_say_display(self):
        self.assertEqual(hints.parse('OC33-VFD111-1-00')['family'], 'display')

    def test_instrument_style_ids_still_parse(self):
        cases = {'OC19-PG01_ASHCROFT_0-200PSI': ('dial', 1, 0.0, 200.0, 'psi'),
                 'OC19-TG01_ASHCROFT_0-550F': ('dial', 1, 0.0, 550.0, '°F'),
                 'ASHCROFT_550F': ('dial', 1, None, 550.0, '°F'),
                 'OC19-PG04_WIKA_-30-60PSI': ('dial', 1, -30.0, 60.0, 'psi'),
                 'OC19-PG03_2GAUGES_ASHCROFT_0-200PSI': ('dial', 2, 0.0, 200.0, 'psi'),
                 'ASHCROFT2_200PSI': ('dial', 2, None, 200.0, 'psi'),
                 'GRE_ASH_0-160': ('dial', 1, 0.0, 160.0, 'psi')}
        for text, want in cases.items():
            h = hints.parse(text)
            self.assertEqual((h['family'], h['count'], h['lo'], h['hi'], h['unit']), want, text)

    def test_thermometer_is_a_dial_not_a_display(self):
        self.assertEqual(hints.parse('ASHCROFT_THERMOMETER_0-550DEGF')['family'], 'dial')
        self.assertEqual(hints.parse('PIPE_THERMOMETER')['family'], 'dial')


TABLE = '''﻿asset_id_or_action,instrument,count,low,high,unit,quantities,note
OCBC1-PMP111-1-00,gauge,,0,160,PSI,,Ashcroft discharge
OCBC1-AFD111-1-00,display,,,,,speed;frequency;current,ABB keypad
OC33-PMP111-4-00,none,,,,,,motor (thermal stop)
F28-PIVFN158-RC2RA.PHOTOHELIC,photohelic,,0,1,,,LC F28 has no asset IDs
BAD-1,spaceship,,,,,,
BAD-2,dial,,10,5,psi,,
UNDECIDED-1,,,,,,,
'''


class Table(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'assets.csv'
        self.path.write_text(TABLE, encoding='utf-8')
        self.table = asset_table.AssetTable(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rows_and_aliases(self):
        h = self.table.hint('ocbc1-pmp111-1-00 ', 'Inspection 3')
        self.assertEqual((h['family'], h['lo'], h['hi'], h['unit'], h['source']), ('dial', 0.0, 160.0, 'PSI', 'asset_table'))
        d = self.table.hint('OCBC1-AFD111-1-00')
        self.assertEqual((d['family'], d['quantities']), ('display', ['speed', 'frequency', 'current']))
        self.assertEqual(self.table.hint('OC33-PMP111-4-00')['family'], 'none')

    def test_action_name_when_there_is_no_asset_id(self):
        h = self.table.hint(None, 'F28-PIVFN158-RC2RA.PHOTOHELIC')
        self.assertEqual((h['family'], h['unit'], h['hi']), ('photohelic', 'inH2O', 1.0))
        self.assertIsNone(self.table.hint(None, 'Somewhere else'))

    def test_bad_rows_are_reported_and_skipped(self):
        self.table.lookup('x')
        self.assertIsNone(self.table.hint('BAD-1'))
        self.assertIsNone(self.table.hint('BAD-2'))
        self.assertIsNone(self.table.hint('UNDECIDED-1'))
        text = ' '.join(self.table.problems)
        self.assertIn('spaceship', text)
        self.assertIn('high must be above low', text)
        self.assertNotIn('UNDECIDED', text)

    def test_the_table_is_reread_when_it_changes(self):
        self.assertEqual(self.table.hint('OC33-PMP111-4-00')['family'], 'none')
        self.path.write_text('asset_id_or_action,instrument\nOC33-PMP111-4-00,dial\n', encoding='utf-8')
        later = time.time() + 5
        os.utime(str(self.path), (later, later))
        self.assertEqual(self.table.hint('OC33-PMP111-4-00')['family'], 'dial')

    def test_no_table_means_no_rows(self):
        self.assertIsNone(asset_table.AssetTable(Path(self.tmp.name) / 'missing.csv').hint('OCBC1-PMP111-1-00'))

    def test_a_header_is_required(self):
        entries, problems = asset_table.parse_rows('OCBC1-PMP111-1-00,dial\n')
        self.assertEqual(entries, {})
        self.assertTrue(problems)


class Guard(unittest.TestCase):
    def row(self, instrument):
        return {'instrument': instrument, 'status': 'ok', 'value': 30.0, 'unit': 'bar', 'reasons': [],
                'readings': [{'label': 'Pressure', 'value': 30.0, 'unit': 'bar', 'status': 'ok', 'field_id': 'field-1'},
                             {'label': 'Temperature', 'value': 0.0, 'unit': '°C', 'status': 'ok', 'field_id': 'field-2'}]}

    def test_sign_text_read_as_a_display_where_a_gauge_is_expected_is_not_read(self):
        from mission_inspection.hybrid import withhold, family_mismatch
        row = self.row('display')
        hint = {'family': 'dial', 'source': 'asset_table'}
        reason = family_mismatch(hint, row)
        self.assertIn('expects an analog gauge', reason)
        withhold(row, reason)
        self.assertEqual(row['status'], 'needs_review')
        # 1.4.0: no number reaches Orbit's Key Results, only the status (REVIEW)
        self.assertEqual(key_results.from_result(row), [{'name': 'Reading status', 'value': 1.0, 'units': '', 'roi': 'Gauge AI'}])
        self.assertEqual([f['candidate_value'] for f in row['readings']], [30.0, 0.0])
        self.assertEqual(row['reasons'][0], reason)

    def test_matching_or_unknown_records_change_nothing(self):
        from mission_inspection.hybrid import family_mismatch
        self.assertIsNone(family_mismatch({'family': 'display', 'source': 'asset_table'}, self.row('display')))
        self.assertIsNone(family_mismatch({'family': 'photohelic', 'source': 'asset_table'}, self.row('dial')))
        self.assertIsNone(family_mismatch({'family': 'dial', 'source': 'action_name'}, self.row('display')))
        self.assertIsNone(family_mismatch({'family': None, 'source': None}, self.row('display')))


class DriveKeypad(unittest.TestCase):
    def test_unnamed_keypad_values_take_their_quantity_from_the_unit(self):
        from mission_inspection.hybrid import check_display_fields
        row = {'instrument': 'display', 'reader': 'hybrid_display', 'status': 'ok', 'reasons': [],
               'readings': [{'label': None, 'value': 1517.43, 'unit': 'rpm', 'status': 'ok', 'method': 'ocr_and_model'},
                            {'label': None, 'value': 50.9, 'unit': 'Hz', 'status': 'ok', 'method': 'ocr_and_model'},
                            {'label': None, 'value': 243.75, 'unit': 'A', 'status': 'ok', 'method': 'ocr_and_model'}]}
        missing = check_display_fields(row, {'family': 'display', 'quantities': ['speed', 'frequency', 'current']})
        self.assertEqual(missing, [])
        self.assertEqual(row['status'], 'ok')
        self.assertEqual([f['label'] for f in row['readings']], ['Speed', 'Frequency', 'Current'])


class ActionCodes(unittest.TestCase):
    """Instrument-tag letters in the inspection names of the 33 field missions."""

    def test_codes(self):
        cases = [('OCPB1A-PMP242-5-10', 'OCPB1A-PI242-5-10RA', 'dial'),
                 ('OC33-VFD126-1-00', 'OC33-TI126-1-00RA', 'none'),          # thermal stop at a drive: not a display
                 ('OC33-VFD117-5-00', 'OC33-OCR117-5-00RA', 'display'),
                 ('FB1A-37%HCL-CDM-1', 'FB1A-PI37%HCL-CDM-1RA', 'dial'),
                 ('FB1A-FI243-1-40RA', 'FB1A-FI243-3-40RA', 'rotameter'),
                 ('OCPB1A-MP241-1/10-42', 'OCPB1A-LI241-1-10-42RB', 'level'),
                 (None, 'F28-CGL113-RA.CHEMGUARD', 'display'),
                 (None, 'F28-OCRPSP600-2-RA.LIGHTS STATUS', 'lamp')]
        for asset, name, family in cases:
            h = hints.parse(asset, name)
            self.assertEqual((h['family'], h['source']), (family, 'action_code'), name)

    def test_instrument_codes_and_photohelic_names_keep_priority(self):
        self.assertEqual(hints.parse('GRE_ASH_0-160', 'OCPB1A-PI242-5-10RA')['hi'], 160.0)
        self.assertEqual(hints.parse('OC19-PG01_ASHCROFT_0-200PSI', 'OCPB1A-PI242-5-10RA')['unit'], 'psi')
        self.assertEqual(hints.parse(None, 'F28-PIVFN158-RC2RA.PHOTOHELIC')['family'], 'photohelic')
        self.assertEqual(hints.parse(None, 'PIPE RACK 3')['family'], None)
        self.assertEqual(hints.parse(None, 'TIE-IN 4')['family'], None)


class Units(unittest.TestCase):
    def test_placeholders_are_not_units(self):
        from mission_inspection.hybrid import Hybrid
        h = Hybrid.__new__(Hybrid)
        from gauge_reader import display, scale
        h.display, h.scale = display, scale
        self.assertIsNone(h._unit('printed unit'))
        self.assertIsNone(h._unit('printed unit or empty'))
        self.assertIsNone(h._unit('null'))
        self.assertEqual(h._unit('LPM'), 'L/min')
        self.assertEqual(h._unit('kpf/cm²'), 'kgf/cm²')
        self.assertEqual(h._shown_unit({'unit': 'psi', 'unit_text': 'PSIA'}), 'PSIA')
        self.assertEqual(h._shown_unit({'unit': '°C', 'unit_text': 'C'}), '°C')


class SignsAndDrives(unittest.TestCase):
    def test_numbers_on_a_warning_sign_are_left_out(self):
        from mission_inspection.hybrid import check_display_fields
        row = {'instrument': 'display', 'reader': 'display_text', 'status': 'ok', 'value': 480.0, 'reasons': [],
               'readings': [{'label': 'ShockHazard', 'value': 480.0, 'unit': 'V', 'status': 'ok', 'text': '480'}]}
        check_display_fields(row, {'family': 'display'})
        self.assertEqual(row['status'], 'unreadable')
        self.assertEqual(row['readings'], [])
        self.assertIn('warning sign', row['reasons'][0])
        self.assertEqual(key_results.from_result(row), [{'name': 'Reading status', 'value': 0.0, 'units': '', 'roi': 'Gauge AI'}])        # 1.4.0: status only

    def test_keypad_values_beside_a_sign_are_kept(self):
        from mission_inspection.hybrid import check_display_fields
        row = {'instrument': 'display', 'reader': 'hybrid_display', 'status': 'ok', 'value': 480.0, 'reasons': [],
               'readings': [{'label': 'DANGER', 'value': 480.0, 'unit': 'V', 'status': 'ok', 'method': 'ocr_only'},
                            {'label': 'Motor speed', 'value': 1225.33, 'unit': 'rpm', 'status': 'ok', 'method': 'ocr_and_model'}]}
        check_display_fields(row, {'family': 'display'})
        self.assertEqual([f['value'] for f in row['readings']], [1225.33])
        self.assertEqual(row['value'], 1225.33)

    def test_drive_names(self):
        from mission_inspection.hybrid import _drive
        self.assertTrue(_drive({'asset_id': 'OCBC1-AFD114-12-15'}, {'action_name': 'OCBC1-OCR114-12-15RA'}))
        self.assertTrue(_drive({'asset_id': 'OC33-VFD117-5-00'}, {}))
        self.assertFalse(_drive({'asset_id': 'OCBC1-PMP111-1-00'}, {'action_name': 'OCBC1-PI111-1-00RA'}))


class FakeModel(object):
    def __init__(self, answer=None):
        self.answer, self.calls = answer, 0

    def acquire(self, deadline, prefer=None):
        self.calls += 1
        return '2b'

    def ask(self, jpeg, prompt, timeout, max_tokens=512):
        self.calls += 1
        return self.answer, {'seconds': 1.0, 'model': 'Qwen3-VL 2B', 'finish_reason': 'stop'}

    def release(self):
        pass


@unittest.skipUnless(VISION, 'vision libraries not installed')
class Reader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'incoming').mkdir()
        (self.root / 'config').mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def capture(self, image, asset, name='Inspection1'):
        import cv2
        ok, data = cv2.imencode('.png', image)
        (self.root / 'incoming/photo.png').write_bytes(data.tobytes())
        return {'capture_id': 'job-1', 'image': 'incoming/photo.png', 'action_name': name,
                'timestamp': '2026-11-22T19:04:38.838275+00:00',
                'context': {'asset_id': asset, 'group_name': '2026-11-22T185619Z_OC20-2 - BCP - Chiller PMP',
                            'channel': 'spot-cam-ptz', 'custom_metadata': []}}

    def test_a_no_instrument_stop_is_not_read_and_the_model_is_not_started(self):
        import gauge_fixture
        from mission_inspection.hybrid import Hybrid
        (self.root / 'config/assets.csv').write_text(TABLE, encoding='utf-8')
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        model = FakeModel({'readings': [{'label': 'x', 'value': 1}]})
        row = Hybrid(self.root, settings={}, vlm_client=model).inspect(
            self.capture(image, 'OC33-PMP111-4-00'), self.root / 'output', deadline_seconds=400)
        self.assertEqual((row['status'], row['instrument']), ('unreadable', 'none'))
        self.assertEqual(model.calls, 0)
        self.assertIn('No instrument at this inspection', row['reasons'][0])
        self.assertEqual(key_results.from_result(row), [])
        self.assertTrue((self.root / row['marked_image']).is_file())
        self.assertEqual(row['asset']['hint']['source'], 'asset_table')

    def test_the_table_gives_the_scale_and_unit_of_a_plant_tag(self):
        import gauge_fixture
        from mission_inspection.hybrid import Hybrid
        (self.root / 'config/assets.csv').write_text(
            'asset_id_or_action,instrument,count,low,high,unit\nOCBC1-PMP111-1-00,dial,,0,10,bar\n', encoding='utf-8')
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        row = Hybrid(self.root, settings={}, vlm_client=None).inspect(
            self.capture(image, 'OCBC1-PMP111-1-00'), self.root / 'output', deadline_seconds=400)
        value = row['value'] if row['value'] is not None else row['candidate_value']
        self.assertAlmostEqual(value, 6.3, delta=0.2)
        self.assertEqual(row['asset']['hint']['hi'], 10.0)
        self.assertEqual(row['asset']['hint']['unit'], 'bar')

    def test_a_damaged_table_never_stops_the_reading(self):
        import gauge_fixture
        from mission_inspection.hybrid import Hybrid
        (self.root / 'config/assets.csv').write_bytes(b'\xff\xfe\x00garbage')
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        row = Hybrid(self.root, settings={}, vlm_client=None).inspect(
            self.capture(image, 'GRE_TEST_0-10'), self.root / 'output', deadline_seconds=400)
        self.assertEqual(row['instrument'], 'dial')
        self.assertEqual(row['asset']['hint']['source'], 'asset_id')


    def test_a_dial_with_no_unit_anywhere_is_review(self):
        import gauge_fixture
        from mission_inspection.hybrid import Hybrid
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080), unit=None) if 'unit' in gauge_fixture.render.__code__.co_varnames \
            else gauge_fixture.render(6.3, size=(1920, 1080))
        row = Hybrid(self.root, settings={}, vlm_client=None).inspect(
            self.capture(image, 'OCPB1A-PMP242-5-10', 'OCPB1A-PI242-5-10RA'), self.root / 'output', deadline_seconds=400)
        if row['readings'] and all(f.get('unit') for f in row['readings'] if f.get('display', True)):
            self.skipTest('the fixture prints a unit, so this photo keeps it')
        self.assertNotEqual(row['status'], 'ok')
        self.assertTrue(any('No unit was found' in r for r in row['reasons']))

    def test_a_thermal_stop_is_not_read(self):
        import gauge_fixture
        from mission_inspection.hybrid import Hybrid
        image, _, _ = gauge_fixture.render(6.3, size=(1920, 1080))
        model = FakeModel({'readings': [{'label': 'x', 'value': 1}]})
        row = Hybrid(self.root, settings={}, vlm_client=model).inspect(
            self.capture(image, 'OC33-VFD126-1-00', 'OC33-TI126-1-00RA'), self.root / 'output', deadline_seconds=400)
        self.assertEqual((row['status'], row['instrument'], model.calls), ('unreadable', 'none', 0))
        self.assertIn('thermal-camera stop', row['reasons'][0])


class Release(unittest.TestCase):
    # version check: see test_v140.py

    def test_the_live_service_is_off_unless_switched_on(self):
        text = (ROOT / 'mission_inspection/operations.py').read_text(encoding='utf-8')
        self.assertIn("cfg.get('live_service', False) is True", text)

    def test_the_worker_points_the_reader_at_the_asset_table(self):
        text = (ROOT / 'mission_inspection/worker.py').read_text(encoding='utf-8')
        self.assertIn("settings['asset_table'] = str(store.root / 'assets.csv')", text)


if __name__ == '__main__':
    unittest.main()
