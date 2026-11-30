import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('pipeline_upgrade', Path(__file__).parents[1] / 'UPGRADE_ON_COREIO.py')
upgrade = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(upgrade)


class UpgradeTests(unittest.TestCase):
    def test_verified_upgrade_preserves_configuration_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); target=root/'installed'; source=root/'release'
            (target/'config').mkdir(parents=True)
            (target/'mission_inspection').mkdir()
            (target/'.sdk').mkdir()
            (target/'config/local.json').write_text('{"username":"spotadmin"}')
            (target/'.sdk/keep').write_bytes(b'installed dependencies')
            (target/'mission_inspection/cli.py').write_bytes(b'old release')
            (source/'mission_inspection').mkdir(parents=True)
            (source/'mission_inspection/cli.py').write_bytes(b'new release')
            manifest={'files':[{'path':'mission_inspection/cli.py','before':upgrade.digest(b'old release'),
                               'after':upgrade.digest(b'new release'),'mode':0o644}]}
            (source/'UPGRADE_MANIFEST.json').write_text(json.dumps(manifest))
            stopped=[]
            with patch.object(upgrade,'ROOT',source):
                upgrade.install(target,quiesce=lambda:stopped.append(True))
                upgrade.install(target,quiesce=lambda:stopped.append(True))
            self.assertEqual(stopped,[True])
            self.assertEqual((target/'mission_inspection/cli.py').read_bytes(),b'new release')
            self.assertEqual((target/'config/local.json').read_text(),'{"username":"spotadmin"}')
            self.assertEqual((target/'.sdk/keep').read_bytes(),b'installed dependencies')
            backups=list(target.glob('pre-pipeline-0.3.0-*'))
            self.assertEqual(len(backups),1)
            self.assertEqual((backups[0]/'mission_inspection/cli.py').read_bytes(),b'old release')
            (target/'mission_inspection/cli.py').write_bytes(b'operator change')
            with patch.object(upgrade,'ROOT',source):
                with self.assertRaisesRegex(ValueError,'Locally changed file preserved'):
                    upgrade.install(target,quiesce=lambda:stopped.append(True))
            self.assertEqual(stopped,[True])
            self.assertEqual((target/'mission_inspection/cli.py').read_bytes(),b'operator change')
