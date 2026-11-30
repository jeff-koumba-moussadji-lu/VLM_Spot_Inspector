"""The product is called VLM_Spot_Inspector; what the robot, Orbit and the data team key on keeps its identifier."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class ProductName(unittest.TestCase):
    def test_status_report_is_headed_with_the_product_name_and_version(self):
        from mission_inspection import service_report
        version = (ROOT / 'VERSION').read_text().strip()
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'local.json'
            config.write_text('{"robot": "192.168.50.3"}')
            text = service_report.status(Path(tmp) / 'no-data-yet', config)
        self.assertEqual(text.splitlines()[0], 'VLM_Spot_Inspector %s' % version)

    def test_sources_show_the_new_name_to_people(self):
        package = ROOT / 'mission_inspection'
        for name in ('hybrid.py', 'service_report.py', 'legacy_bridge.py'):
            source = (package / name).read_text(encoding='utf-8')
            self.assertIn('VLM_Spot_Inspector', source, name)
            self.assertNotIn('Spot Gauge AI', source, name)

    def test_identifiers_used_by_orbit_and_the_robot_are_unchanged(self):
        from mission_inspection import key_results
        self.assertEqual(key_results.ROI, 'Gauge AI')                    # the heading of the Key Results in Orbit
        service = (ROOT / 'service' / 'coreio.sh').read_text(encoding='utf-8')
        self.assertIn('NAME=spot-gauge-ai', service)                      # boot container: upgrades and rollback find it by name
        self.assertIn('/data/home/spot/gauge-ai', service)                # install folder on the Core I/O
        publisher = (ROOT / 'mission_inspection' / 'daq_publish.py').read_text(encoding='utf-8')
        self.assertIn('project-gauge-ai', publisher)                      # data channels already stored in Orbit


if __name__ == '__main__':
    unittest.main()
