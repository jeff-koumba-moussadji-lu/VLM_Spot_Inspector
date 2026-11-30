import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import numpy as np
    from PIL import Image
except ImportError:
    np = None

from mission_inspection.reader_v2 import (checked_evidence, numeric, roi_pixels,
                                         source_marks, target_pixels, write_annotation)


class MeasurementTests(unittest.TestCase):
    def test_rejects_bool_nan_infinity_and_wrong_unit(self):
        for value in (True, float('nan'), float('inf'), '12'):
            with self.subTest(value=value):
                self.assertIsNone(checked_evidence({'value': value, 'unit': 'psi'}, 'psi')['value'])
        self.assertIsNone(checked_evidence({'value': 12, 'unit': 'bar'}, 'psi')['value'])

    def test_physical_range_rejects_without_clamping(self):
        result = checked_evidence({'value': 101, 'unit': 'psi', 'marks': {'tip': [0, 0]}}, 'psi', [0, 100])
        self.assertIsNone(result['value'])
        self.assertEqual(result['rejected_value'], 101)
        self.assertNotIn('marks', result)

    def test_unit_whitespace_is_not_a_conversion(self):
        self.assertEqual(checked_evidence({'value': 1, 'unit': 'in H2O'}, 'inh2o')['value'], 1)
        self.assertIsNone(checked_evidence({'value': 1, 'unit': 'kPa'}, 'psi')['value'])

    def test_invalid_nested_model_diagnostics_can_be_persisted(self):
        from mission_inspection.legacy_bridge import safe_diagnostics
        value = {'candidate_value': None, 'raw_response': {'value': float('nan'), 'logprobs': [float('-inf')]}}
        safe = safe_diagnostics(value)
        self.assertIsNone(safe['candidate_value'])
        self.assertEqual(safe['raw_response']['value'], '<nonfinite:nan>')
        json.dumps(safe, allow_nan=False)

    def test_bad_roi_rejected(self):
        for roi in ([0, 0, 2, 1], [1, 0, 0, 1], [0, float('nan'), 1, 1]):
            with self.assertRaises(ValueError):
                roi_pixels(roi, 100, 100)


@unittest.skipIf(np is None, 'numpy/Pillow not available')
class GeometryTests(unittest.TestCase):
    def setUp(self):
        self.source = np.arange(12 * 20 * 3, dtype=np.uint8).reshape(12, 20, 3)

    def test_same_reference_crops_target(self):
        asset = {'reference_image': 'ref.jpg', 'roi': [.25, .25, .75, .75]}
        target, info = target_pixels(self.source, asset, {'alignment': {'method': 'same reference pixels'}})
        np.testing.assert_array_equal(target, self.source[3:9, 5:15])
        self.assertEqual(info['roi_pixels'], [5, 3, 15, 9])

    def test_registered_new_view_uses_warped_target_not_full_original(self):
        aligned = np.full((20, 40, 3), 77, dtype=np.uint8)
        aligned[5:15, 10:30] = 123
        matrix = [[1, 0, 5], [0, 1, 6], [0, 0, 1]]
        calls = []
        def warp(source, transform, size, **kwargs):
            calls.append((source, transform.tolist(), size))
            return aligned
        target, info = target_pixels(self.source, {'reference_image': 'ref.jpg', 'roi': [.25, .25, .75, .75]},
                                      {'alignment': {'method': 'ORB/RANSAC', 'matrix': matrix}}, [40, 20], warp)
        self.assertEqual(target.shape, (10, 20, 3))
        self.assertTrue((target == 123).all())
        self.assertEqual(calls[0][1:], (matrix, (40, 20)))
        self.assertEqual(info['coordinate_frame'], 'registered_reference_pixels')

    def test_full_frame_dial_uses_anchor_location_without_reading_value(self):
        source = np.zeros((200, 400, 3), dtype=np.uint8)
        asset = {'roi': [0, 0, 1, 1], 'calibration': {'center': [.25, .5],
                 'scale_points': [{'point': [.375, .5], 'value': 0}, {'point': [.25, .75], 'value': 100}]}}
        selected, info = target_pixels(source, asset, {})
        self.assertEqual(selected.shape, (120, 120, 3))
        self.assertEqual(info['roi_pixels'], [40, 40, 160, 160])
        self.assertEqual(info['selection_method'], 'commissioned_dial_pivot_and_scale_anchors')
        # Changing scale numbers cannot change the selected pixels.
        asset['calibration']['scale_points'][1]['value'] = 900
        selected2, info2 = target_pixels(source, asset, {})
        self.assertEqual(info['roi_pixels'], info2['roi_pixels'])

    def test_dial_crop_rejects_invalid_anchors_and_incomplete_frame(self):
        source = np.zeros((200, 400, 3), dtype=np.uint8)
        for center, points in [([.5, .5], [[.5, .5], [.6, .5]]),
                               ([.5, .5], [[float('nan'), .5], [.6, .5]]),
                               ([.05, .5], [[.3, .5], [.05, .75]]),
                               ([.5, .5], [[1.1, .5], [.6, .5]])]:
            asset = {'calibration': {'center': center, 'scale_points': [{'point': p} for p in points]}}
            with self.subTest(center=center, points=points), self.assertRaises(ValueError):
                target_pixels(source, asset, {})

    def test_failed_registration_cannot_fall_back_to_wrong_scene(self):
        with self.assertRaises(ValueError):
            target_pixels(self.source, {'reference_image': 'ref.jpg'}, {})

    def test_ocr_marks_include_crop_origin_and_inverse_registration(self):
        primary = {'value': 12, 'box': [[0, 0], [10, 0], [10, 4], [0, 4]]}
        asset = {'reference_image': 'ref.jpg', 'roi': [.25, .25, .75, .75]}
        row = {'alignment': {'matrix': [[1, 0, 5], [0, 1, 2], [0, 0, 1]]}}
        marks = source_marks(primary, asset, row, [100, 100], [40, 20], True)
        self.assertEqual(marks[0]['points'], [[5, 3], [15, 3], [15, 7], [5, 7]])

    def test_dial_marks_are_mapped_to_original_pixels(self):
        primary = {'value': 45, 'marks': {'center': [30, 20], 'tip': [40, 20], 'scale_points': [[50, 20], [30, 40]]}}
        row = {'alignment': {'matrix': [[2, 0, 0], [0, 2, 0], [0, 0, 1]]}}
        marks = source_marks(primary, {'reference_image': 'ref.jpg'}, row, [100, 100], [200, 200], True)
        self.assertEqual(marks[0]['points'], [[15, 10], [20, 10]])
        self.assertEqual(marks[1]['origin'], 'commissioned_scale_anchors')

    def test_perspective_inverse_preserves_ocr_source_polygon(self):
        original = np.array([[10., 10.], [20., 10.], [20., 16.], [10., 16.]])
        matrix = np.array([[1.1, .1, 4], [.05, .9, 3], [.002, .001, 1]])
        registered = np.c_[original, np.ones(4)] @ matrix.T
        registered = registered[:, :2] / registered[:, 2, None]
        primary = {'value': 12, 'box': registered.tolist()}
        marks = source_marks(primary, {'reference_image': 'ref.jpg'},
                             {'alignment': {'matrix': matrix.tolist()}}, [100, 100], [100, 100], True)
        np.testing.assert_allclose(marks[0]['points'], original, rtol=1e-12, atol=1e-12)

    def test_conflict_and_vlm_only_suppress_classical_marks(self):
        primary = {'value': 45, 'marks': {'center': [10, 10], 'tip': [20, 20]}}
        self.assertEqual(source_marks(primary, {}, {}, [100, 100], [100, 100], False), [])

    def test_singular_or_outside_geometry_is_not_drawn(self):
        primary = {'value': 45, 'marks': {'center': [10, 10], 'tip': [20, 20]}}
        row = {'alignment': {'matrix': [[0, 0, 0], [0, 0, 0], [0, 0, 0]]}}
        self.assertEqual(source_marks(primary, {'reference_image': 'ref.jpg'}, row, [100, 100], [100, 100], True), [])
        self.assertEqual(source_marks(primary, {}, {}, [15, 15], [100, 100], True), [])

    def test_empty_marks_overwrites_stale_annotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'marked.jpg'
            Image.new('RGB', (100, 100), 'green').save(target)
            original = np.zeros((100, 100, 3), dtype=np.uint8)
            row = {'reading_marks': [], 'status': 'conflict', 'candidate_value': None, 'unit': 'psi'}
            write_annotation(original, row, target)
            with Image.open(target) as actual:
                self.assertEqual(actual.getpixel((50, 80)), (0, 0, 0))
            self.assertEqual(row['source_dimensions'], [100, 100])

@unittest.skipIf(np is None, 'numpy/Pillow not available')
class AdapterFlowTests(unittest.TestCase):
    def inspect(self, primary, secondary, fused, strategy='hybrid'):
        import copy
        import sys
        import types
        from types import SimpleNamespace
        from mission_inspection.reader_v2 import ReaderV2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'output').mkdir()
            source = np.zeros((100, 100, 3), dtype=np.uint8)
            Image.new('RGB', (100, 100), 'green').save(root / 'output' / 'job.jpg')
            row = {'status': 'needs_review', 'profile_id': 'p', 'candidate_value': primary.get('value'),
                   'evidence': primary, 'quality': {'passed': True}, 'roi_quality': {'passed': True},
                   'timings': {}, 'marked_image': 'output/job.jpg', 'unit': 'psi'}
            reader = ReaderV2.__new__(ReaderV2)
            reader.root, reader.strategy, reader.identity = root, strategy, {'test_fixture': True}
            reader.pipe = SimpleNamespace(assets={'e': {'roi': [.1, .1, .9, .9]}},
                                          profiles={'p': {'reader': 'ocr', 'unit': 'psi'}},
                                          inspect=lambda *args: copy.deepcopy(row))
            seen = []
            def read(selected, profile):
                seen.append(selected.shape)
                return secondary
            reader.vlm = SimpleNamespace(read=read)
            edge = types.ModuleType('edge')
            edge.__path__ = []
            modules = {'edge': edge, 'edge.common': SimpleNamespace(safe_path=lambda root, name: root / name),
                       'edge.hybrid': SimpleNamespace(fuse=lambda *args: copy.deepcopy(fused)),
                       'edge.vision': SimpleNamespace(load_image=lambda path: source.copy()),
                       'cv2': SimpleNamespace(warpPerspective=None)}
            with patch.dict(sys.modules, modules):
                result = reader.inspect({'element_id': 'e', 'image': 'original.png'}, root / 'output')
            self.assertEqual(seen, [(80, 80, 3)])
            with Image.open(root / 'output/job.jpg') as rendered:
                self.assertEqual(rendered.getpixel((50, 80)), (0, 0, 0))
            return result

    def test_conflicting_candidate_cannot_keep_old_ocr_marks(self):
        primary = {'value': 5, 'unit': 'psi', 'box': [[2, 2], [20, 2], [20, 10], [2, 10]], 'always_review': True}
        result = self.inspect(primary, {'value': 8, 'unit': 'psi', 'wall_seconds': .1},
                              {'value': None, 'conflict': True, 'reason': 'disagree'})
        self.assertEqual(result['marks_status'], 'suppressed_conflict')
        self.assertEqual(result['reading_marks'], [])
        self.assertIsNone(result['candidate_value'])

    def test_vlm_only_value_has_no_manufactured_ocr_polygon(self):
        result = self.inspect({'value': None, 'reason': 'OCR failed'},
                              {'value': 8, 'unit': 'psi', 'wall_seconds': .1},
                              {'value': 8, 'reason': 'VLM only'})
        self.assertEqual(result['candidate_value'], 8)
        self.assertEqual(result['marks_status'], 'unavailable')
        self.assertEqual(result['status'], 'needs_review')
        self.assertIsNone(result['value'])

    def test_agreement_keeps_only_measured_primary_geometry(self):
        primary = {'value': 5, 'unit': 'psi', 'box': [[2, 2], [20, 2], [20, 10], [2, 10]], 'always_review': True}
        result = self.inspect(primary, {'value': 5, 'unit': 'psi', 'wall_seconds': .1},
                              {'value': 5, 'agreement': True, 'reason': 'agree'})
        self.assertEqual(result['marks_status'], 'available')
        self.assertEqual(result['reading_marks'][0]['points'], [[12, 12], [30, 12], [30, 20], [12, 20]])
        self.assertEqual(result['status'], 'needs_review')


if __name__ == '__main__':
    unittest.main()
