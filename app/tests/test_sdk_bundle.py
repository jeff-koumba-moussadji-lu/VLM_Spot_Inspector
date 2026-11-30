"""Validate actual offline wheel contents without importing ARM binaries on x86."""
import ast
import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path, PurePosixPath

class BundleTests(unittest.TestCase):
    def test_all_pinned_wheels_extract_together_without_namespace_conflict(self):
        root = Path(__file__).parents[1]
        manifest = json.loads((root/'sdk_wheels/manifest.json').read_text())
        self.assertEqual(manifest['sdk_client_version'], '5.1.1')
        self.assertEqual(len([x for x in manifest['wheels'] if x['distribution'].lower()=='grpcio']), 1)
        tree = ast.parse((root/'INSTALL_BUNDLED_SDK.py').read_text())
        loop = next(n for n in ast.walk(tree) if isinstance(n, ast.For) and
                    isinstance(n.target, ast.Name) and n.target.id == 'item')
        code = compile(ast.fix_missing_locations(ast.Module(body=[loop],type_ignores=[])), 'installer-extraction', 'exec')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            namespace = dict(globals(), root=root, manifest=manifest, work=work)
            exec(code, namespace)
            self.assertTrue((work/'bosdyn/api/data_acquisition_store_pb2.py').is_file())
            self.assertTrue((work/'bosdyn/client/data_acquisition_store.py').is_file())
            self.assertTrue(list(work.glob('grpc/_cython/*.so')))
            self.assertTrue((work/'PIL/Image.py').is_file())
