"""Version 1.4.0: production pipeline for the OC19 pilot.

* every value goes to Orbit Key Results (READ and REVIEW), with 'Reading status' 2/1/0;
* metadata tags (type=, range=, unit=, count=, field=) > asset table (name patterns, fields) > Asset ID > name;
* values held against the expected range: a lost minus sign or decimal point is restored (REVIEW);
* stray numbers are left out; screen values not listed are left out;
* bimetal thermometers: the thin tip is read, not the broad counterweight (field photos 24 Nov 2026).
"""
import math
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from mission_inspection import asset_table, key_results   # noqa: E402
from mission_inspection.hybrid import check_expected, drop_stray_numbers, withhold   # noqa: E402

try:
    import cv2
    import numpy as np
    from gauge_fixture import render, clock_point
    from gauge_reader import guided, ocr
    import rapidocr_onnxruntime  # noqa: F401
    VISION = True
except Exception:
    VISION = False

STATUS = lambda code: {'name': 'Reading status', 'value': float(code), 'units': '', 'roi': 'Gauge AI'}


def field(label, value, unit, status='ok', text=None):
    return {'label': label, 'value': value if status == 'ok' else None, 'candidate_value': None if status == 'ok' else value,
            'unit': unit, 'status': status, 'text': text if text is not None else ('%g' % value)}


class Table(unittest.TestCase):
    TEXT = ('asset_id_or_action,instrument,count,low,high,unit,quantities,fields,note\n'
            'Temp_ashcroft_*,dial,1,50,550,°F,,Temperature:°F,\n'
            'rosemount*,display,,,,,,Pressure:psi:0:200,\n'
            'rosemount_digital_press*,display,,,,,,Pressure:psi:0:150,\n'
            'rosemount_digital_press11,display,,,,,,Pressure:psi,\n'
            'bad_fields,display,,,,,,Dew:°C:20:-10,\n')

    def table(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'assets.csv'
        path.write_text(self.TEXT, encoding='utf-8')
        return asset_table.AssetTable(path)

    def test_exact_name_beats_pattern_and_longer_pattern_beats_shorter(self):
        t = self.table()
        self.assertEqual(t.lookup(None, 'rosemount_digital_press11')['matched'], 'action_name')
        self.assertEqual(t.hint(None, 'rosemount_digital_press03')['fields'][0]['hi'], 150.0)
        self.assertEqual(t.hint(None, 'rosemount_other')['fields'][0]['hi'], 200.0)
        self.assertEqual(t.hint(None, 'temp_ASHCROFT_11')['lo'], 50.0)
        self.assertIsNone(t.lookup(None, 'VFD1'))

    def test_bad_fields_are_reported_not_fatal(self):
        t = self.table()
        t.lookup(None, None)
        self.assertTrue(any('high must be above low' in p for p in t.problems))
        self.assertEqual(t.hint(None, 'bad_fields')['family'], 'display')

    def test_tags(self):
        h = asset_table.tags_hint(['Pressure', 'type=gauge', 'range=-30-60', 'unit=psi', 'count=2'])
        self.assertEqual((h['family'], h['lo'], h['hi'], h['unit'], h['count'], h['source']),
                         ('dial', -30.0, 60.0, 'psi', 2, 'metadata_tags'))
        h = asset_table.tags_hint(['type=display', 'field=Dew Point:°C:-110:20'])
        self.assertEqual(h['quantities'], ['dew'])
        self.assertIsNone(asset_table.tags_hint(['PSI', 'Temperature ']))
        self.assertEqual(asset_table.tags_hint(['range=abc'])['tag_problems'][0][:9], 'range=abc')


class Expected(unittest.TestCase):
    def test_lost_minus_sign_is_restored_as_review(self):
        row = {'instrument': 'display', 'status': 'ok', 'readings': [field('Dew Point', 68.4, '°C')]}
        check_expected(row, {'fields': [{'name': 'Dew Point', 'unit': '°C', 'lo': -110.0, 'hi': 20.0}]})
        self.assertEqual(row['status'], 'needs_review')
        self.assertEqual(key_results.from_result(row), [
            {'name': 'Dew Point', 'value': -68.4, 'units': '°C', 'roi': 'Gauge AI'}, STATUS(1)])

    def test_lost_decimal_point_is_restored_as_review(self):
        row = {'instrument': 'display', 'status': 'needs_review',
               'readings': [field('PRESS', 1100.0, 'PSI', 'needs_review')]}
        check_expected(row, {'fields': [{'name': 'Pressure', 'unit': 'psi', 'lo': 0.0, 'hi': 200.0}]})
        self.assertEqual([(k['name'], k['value'], k['units']) for k in key_results.from_result(row)],
                         [('Pressure', 110.0, 'psi'), ('Reading status', 1.0, '')])

    def test_dial_value_outside_the_range_is_never_read(self):
        row = {'instrument': 'dial', 'status': 'ok', 'readings': [field('Pointer reading', 640.0, '°F')]}
        check_expected(row, {'lo': 50.0, 'hi': 550.0, 'unit': '°F', 'fields': [{'name': 'Temperature', 'unit': '°F', 'lo': None, 'hi': None}]})
        self.assertEqual(row['status'], 'needs_review')
        self.assertEqual(key_results.from_result(row)[0]['name'], 'Temperature')
        self.assertIn('outside the expected 50 to 550', row['reasons'][0])

    def test_only_listed_screen_values_are_reported(self):
        row = {'instrument': 'display', 'status': 'ok',
               'readings': [field('Screens Locked', 109.9, 'psi'), field('TT60', 99.7, '°C'), field('B61', 170.38, 'A')]}
        check_expected(row, {'fields': [{'name': 'Pressure', 'unit': 'psi', 'lo': 0.0, 'hi': 200.0}]})
        self.assertEqual(key_results.from_result(row), [
            {'name': 'Pressure', 'value': 109.9, 'units': 'psi', 'roi': 'Gauge AI'}, STATUS(2)])
        self.assertTrue(any('left out' in r for r in row['reasons']))

    def test_listed_value_not_found_makes_review(self):
        row = {'instrument': 'display', 'status': 'ok', 'readings': [field('Dew Point', -145.1, '°F')]}
        check_expected(row, {'fields': [{'name': 'Dew Point', 'unit': '°F', 'lo': -200.0, 'hi': 60.0},
                                        {'name': 'Pressure', 'unit': 'psig', 'lo': 0.0, 'hi': 250.0}]})
        self.assertEqual(row['status'], 'needs_review')

    def test_nothing_known_changes_nothing(self):
        row = {'instrument': 'dial', 'status': 'ok', 'readings': [field('Pointer reading', 108.0, 'psi')]}
        check_expected(row, {'family': 'dial'})
        self.assertEqual(row['status'], 'ok')


class Stray(unittest.TestCase):
    def test_stray_digit_beside_a_read_value_of_the_same_name(self):
        # Spot Cam - PTZ - 5, 23 Nov 2026: 'Temperature 4' (OCR only) beside 'Temperature 65.4 °F'
        row = {'instrument': 'display', 'status': 'needs_review', 'reasons': ['Independent readings of the display do not agree on every digit, or a digit is uncertain'],
               'readings': [field('Dew Point', -165.8, '°F'), field('Temperature', 4.0, '°F', 'needs_review'),
                            field('Temperature', 65.4, '°F'), field('Pressure', 104.3, 'PSIA')]}
        for f in row['readings']:
            if f['status'] == 'ok':
                f['candidate_value'], f['value'] = f['value'], None     # as the reader leaves them in a REVIEW row
        drop_stray_numbers(row)
        self.assertEqual(row['status'], 'ok')
        self.assertEqual([(k['name'], k['value']) for k in key_results.from_result(row)],
                         [('Dew Point', -165.8), ('Temperature', 65.4), ('Pressure', 104.3), ('Reading status', 2.0)])

    def test_single_digit_without_unit_is_left_out(self):
        row = {'instrument': 'display', 'status': 'needs_review',
               'readings': [field('voltage', 120.0, 'V'), field('Display value 3', 8.0, None, 'needs_review')]}
        drop_stray_numbers(row)
        self.assertEqual([k['name'] for k in key_results.from_result(row)], ['voltage', 'Reading status'])


class Reporting(unittest.TestCase):
    def test_no_instrument_gets_no_key_results(self):
        self.assertEqual(key_results.from_result({'instrument': 'none', 'status': 'unreadable', 'readings': []}), [])

    def test_no_reading_reports_status_zero(self):
        self.assertEqual(key_results.from_result({'instrument': 'dial', 'status': 'unreadable', 'readings': []}), [STATUS(0)])

    def test_wrong_instrument_reports_status_only(self):
        row = {'instrument': 'display', 'status': 'ok', 'readings': [field('Pressure', 30.0, 'bar')], 'reasons': []}
        withhold(row, 'The asset record expects an analog gauge but a digital display was read')
        self.assertEqual(key_results.from_result(row), [STATUS(1)])

    def test_read_value_keeps_the_name(self):
        row = {'instrument': 'display', 'status': 'needs_review',
               'readings': [field('Temperature', 4.0, '°F', 'needs_review'), field('Temperature', 65.4, '°F')]}
        names = {k['name']: k['value'] for k in key_results.from_result(row)}
        self.assertEqual((names['Temperature'], names['Temperature 2']), (65.4, 4.0))


def thermometer(value, lo=50.0, hi=550.0, start=45.0, end=315.0):
    """A drawn bimetal dial thermometer: a thin pointer and a broad counterweight almost as long (Ashcroft Maxivision)."""
    image, (cx, cy), r = render(lo, lo=lo, hi=hi, majors=11, unit='F', start=start, end=end)
    tip0, tail0 = clock_point((cx, cy), r * 0.80, start), clock_point((cx, cy), r * 0.18, start + 180)
    cv2.line(image, (int(tail0[0]), int(tail0[1])), (int(tip0[0]), int(tip0[1])), (245, 245, 245), 12, cv2.LINE_AA)
    phi = start + (end - start) * (value - lo) / (hi - lo)
    tip = clock_point((cx, cy), r * 0.80, phi)
    cv2.line(image, (cx, cy), (int(round(tip[0])), int(round(tip[1]))), (25, 25, 25), max(2, int(r * 0.012)), cv2.LINE_AA)
    back = phi + 180.0
    poly = np.array([clock_point((cx, cy), r * 0.06, back - 40.0), clock_point((cx, cy), r * 0.66, back - 5.0),
                     clock_point((cx, cy), r * 0.66, back + 5.0), clock_point((cx, cy), r * 0.06, back + 40.0)], dtype=np.int32)
    cv2.fillPoly(image, [poly], (25, 25, 25), cv2.LINE_AA)
    cv2.circle(image, (cx, cy), max(5, int(r * 0.06)), (60, 60, 60), -1, cv2.LINE_AA)
    return image


@unittest.skipUnless(VISION, 'OpenCV and the OCR engine are required')
class Counterweight(unittest.TestCase):
    def test_thin_tip_is_read_not_the_broad_counterweight(self):
        # 1.3.0 read 80 as 408 and 420 as 85 on this drawing, as on the Temp_ashcroft photos of 24 Nov 2026
        hint = {'family': 'dial', 'count': 1, 'lo': 50.0, 'hi': 550.0, 'unit': '°F', 'source': 'asset_table',
                'code': None, 'make': None, 'model': None}
        for value in (80.0, 220.0, 420.0):
            result = guided.read(thermometer(value), hint, line_ocr_fn=lambda view: ocr.read_lines(view, 2), threads=2)
            self.assertAlmostEqual(result['value'], value, delta=12.0, msg=str(value))

    def test_plain_pointer_is_unchanged(self):
        image, _, _ = render(6.3, lo=0.0, hi=10.0, unit='bar')
        hint = {'family': 'dial', 'count': 1, 'lo': 0.0, 'hi': 10.0, 'unit': 'bar', 'source': 'asset_table',
                'code': None, 'make': None, 'model': None}
        result = guided.read(image, hint, line_ocr_fn=lambda view: ocr.read_lines(view, 2), threads=2)
        self.assertAlmostEqual(result['value'], 6.3, delta=0.2)


class V141(unittest.TestCase):
    def test_below_scale_is_reported_as_the_listed_value(self):
        # Sahara purge flow: needle below 200 SCFM = inactive / zero purge
        spec = asset_table.parse_fields('Purge flow:SCFM:200:600:below=0')[0]
        self.assertEqual(spec['below'], 0.0)
        row = {'instrument': 'dial', 'status': 'needs_review', 'readings': [field('Pointer reading', 41.0, 'kPa', 'needs_review')]}
        check_expected(row, {'lo': 200.0, 'hi': 600.0, 'unit': 'SCFM', 'fields': [spec]})
        self.assertEqual(key_results.from_result(row)[0], {'name': 'Purge flow', 'value': 0.0, 'units': 'SCFM', 'roi': 'Gauge AI'})

    def test_flow_tube_takes_the_listed_name_and_unit(self):
        row = {'instrument': 'rotameter', 'status': 'needs_review', 'readings': [field('Flow', 4.8, 'LPH', 'needs_review')]}
        check_expected(row, {'unit': 'SCFH', 'fields': [{'name': 'Flow', 'unit': 'SCFH', 'lo': None, 'hi': None}]})
        self.assertEqual(key_results.from_result(row)[0]['units'], 'SCFH')


class V142(unittest.TestCase):
    """Fixes from the two Mission_inspection_each runs of 25 Nov 2026."""

    def test_screen_digits_with_listed_decimals_and_twin_reader_is_read(self):
        # Rosemount: OCR '1212', model '12.12' -> 121.2, both readers agree on the digits
        spec = asset_table.parse_fields('Pressure:psi:0:200:decimals=1')[0]
        row = {'instrument': 'display', 'status': 'needs_review',
               'readings': [field('Display value 1', 1212.0, None, 'needs_review', '1212'),
                            field('pressure', 12.12, 'PSI', 'needs_review', '12.12')]}
        check_expected(row, {'fields': [spec]})
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(key_results.from_result(row), [
            {'name': 'Pressure', 'value': 121.2, 'units': 'psi', 'roi': 'Gauge AI'}, STATUS(2)])

    def test_restored_sign_is_also_printed(self):
        row = {'instrument': 'display', 'status': 'ok', 'readings': [field('Dew Point', 69.8, '°C', 'ok', '69.8')]}
        check_expected(row, {'fields': [{'name': 'Dew Point', 'unit': '°C', 'lo': -110.0, 'hi': 20.0}]})
        self.assertEqual(row['readings'][0]['text'], '-69.8')

    def test_bar_ring_is_converted_to_the_listed_psi(self):
        row = {'instrument': 'dial', 'status': 'needs_review', 'readings': [field('Pointer reading', 3.0, 'bar', 'needs_review')]}
        check_expected(row, {'fields': [{'name': 'Pressure', 'unit': 'psi', 'lo': None, 'hi': None}]})
        self.assertEqual(key_results.from_result(row)[0], {'name': 'Pressure', 'value': 43.511, 'units': 'psi', 'roi': 'Gauge AI'})

    def test_value_on_the_other_tube_scale_is_converted(self):
        spec = asset_table.parse_fields('Flow:SCFH:0:20:other=0.0353147')[0]
        row = {'instrument': 'rotameter', 'status': 'needs_review', 'readings': [field('Flow', 300.0, 'CFM', 'needs_review')]}
        check_expected(row, {'fields': [spec]})
        out = key_results.from_result(row)[0]
        self.assertEqual((out['value'], out['units']), (10.594, 'SCFH'))

    def test_listed_units_are_kept_as_written(self):
        import tempfile as _t
        from mission_inspection.hybrid import Hybrid
        with _t.TemporaryDirectory() as tmp:
            table = Path(tmp) / 'assets.csv'
            table.write_text('asset_id_or_action,instrument,fields\nsahara*,dial,Purge flow:SCFM:200:600:below=0\n', encoding='utf-8')
            reader = Hybrid(Path(tmp), settings={'asset_table': str(table)}, vlm_client=None)
            hint = reader._hint({}, {'action_name': 'sahara_purge_flow01'})
            self.assertEqual(hint['fields'][0]['unit'], 'SCFM')


class Version(unittest.TestCase):
    def test_version_is_1_4_0(self):
        import mission_inspection
        from mission_inspection import hybrid
        self.assertEqual(hybrid.VERSION, '1.6.4')
        self.assertEqual(mission_inspection.__version__, '1.6.4')
        self.assertEqual((ROOT / 'VERSION').read_text().strip(), '1.6.4')


if __name__ == '__main__':
    unittest.main()
