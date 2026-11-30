"""START_GAUGE_PIPELINE path: commands, configuration and checks, with launches stubbed."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mission_inspection import gauge_setup, operations, services, worker  # noqa: F401 (patched by name below)
from mission_inspection.cli import parser

try:
    import bosdyn.client  # noqa: F401
    SDK = True
except ImportError:
    SDK = False
from mission_inspection.store import Store
from mission_inspection.util import atomic_json, read_json


class GaugeOperations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / 'spool', disk_reserve=0)
        (self.root / 'kit/config').mkdir(parents=True)

    def configuration(self, **extra):
        cfg = gauge_setup.build('192.168.50.3', 'operator', self.root / 'kit')
        cfg.update(extra)
        return cfg

    def test_setup_writes_a_gauge_configuration_without_a_password(self):
        path = self.root / 'kit/config/local.json'
        self.assertEqual(gauge_setup.main(['--username', 'operator', '--config', str(path)]), 0)
        cfg = read_json(path)
        self.assertEqual((cfg['reader'], cfg['source'], cfg['publish_daq'], cfg['vlm_assist']), ('gauge', 'daq', True, True))
        quiet = self.root / 'kit2/config/local.json'
        self.assertEqual(gauge_setup.main(['--no-model', '--config', str(quiet)]), 0)
        self.assertEqual((read_json(quiet)['vlm_assist'], read_json(quiet)['username']), (False, 'payload'))
        self.assertNotIn('password', json.dumps(cfg).lower())
        self.assertEqual(read_json(cfg['gauges'])['gauges'], [])
        with self.assertRaises(FileExistsError):
            gauge_setup.main(['--username', 'operator', '--config', str(path)])
        self.assertEqual(gauge_setup.main(['--username', 'other', '--config', str(path), '--replace']), 0)
        self.assertEqual(read_json(str(path) + '.previous')['username'], 'operator')
        newer = self.root / 'newer/config/local.json'
        newer.parent.mkdir(parents=True)
        atomic_json(cfg['gauges'], {'schema': 'project-gauge-ai/gauge-registry/1', 'gauges': [
            {'action_name': 'A', 'instrument': 'display', 'approved': True, 'approved_by': 'Jeff', 'approved_at': 't'}]})
        self.assertEqual(gauge_setup.main(['--import-from', str(self.root / 'kit'), '--config', str(newer)]), 0)
        imported = read_json(newer)
        self.assertEqual((imported['username'], imported['robot']), ('other', '192.168.50.3'))
        self.assertEqual(read_json(imported['gauges'])['gauges'][0]['action_name'], 'A')
        self.assertTrue(imported['gauges'].startswith(str(self.root / 'newer')))
        for bad in (('not-an-address', 'operator'), ('192.168.50.3', ''), ('192.168.50.3', 'two words')):
            with self.assertRaises(ValueError):
                gauge_setup.build(bad[0], bad[1], self.root / 'kit')
        # the local model is started on demand by its broker: no model address is needed any more
        self.assertTrue(gauge_setup.build('192.168.50.3', 'operator', self.root / 'kit', vlm_assist=True,
                                          legacy_root=self.root / 'kit')['vlm_assist'])

    def start(self, cfg):
        launched = []

        def launch(store, name, command, credentials=None, journal=False):
            launched.append((name, list(command), credentials is not None))
            return {'service_id': name}
        if not SDK:
            self.skipTest('Spot SDK is not installed; run INSTALL_BUNDLED_SDK.sh')
        with patch('mission_inspection.services.launch_or_reuse', side_effect=launch), \
                patch('mission_inspection.services.await_readiness', return_value={'first_poll': 1, 'last_poll': 2}), \
                patch('mission_inspection.services.await_worker_readiness', return_value={}), \
                patch('mission_inspection.worker.model_idle', side_effect=AssertionError('model must not be contacted')):
            operations.start(self.store, cfg, credentials={'username': 'operator', 'password': 'secret'})
        return dict((name, (command, secret)) for name, command, secret in launched)

    def test_start_launches_capture_publication_and_a_model_free_worker(self):
        cfg = self.configuration(vlm_assist=False)
        atomic_json(cfg['gauges'], {'schema': 'project-gauge-ai/gauge-registry/1', 'gauges': []})
        self.assertEqual(sorted(self.start(cfg)), ['collector', 'publisher', 'worker'])   # 1.3.0: live off by default
        services = self.start(cfg)
        live, live_secret = self.start(dict(cfg, live_service=True))['live']
        self.assertEqual(live[:1], ['live-service'])
        self.assertTrue(live_secret, 'the live service logs in to the robot to register itself')
        worker, secret = services['worker']
        self.assertFalse(secret, 'the reading worker never receives robot credentials')
        self.assertEqual(worker[worker.index('--reader') + 1], 'gauge')
        self.assertEqual(worker[worker.index('--strategy') + 1], 'fast')
        self.assertEqual(worker[worker.index('--gauges') + 1], cfg['gauges'])
        self.assertNotIn('--vlm-assist', worker)
        self.assertNotIn('--bindings', worker)
        self.assertNotIn('--expected-model-run', worker)
        self.assertIn('--discover-daq-files', services['collector'][0])
        self.assertTrue(services['collector'][1] and services['publisher'][1])
        # every launched command is accepted by the real command-line parser
        for command, _ in services.values():
            parser().parse_args(['--data', str(self.store.root)] + command)

    def test_the_configured_deadline_is_one_the_worker_accepts(self):
        from types import SimpleNamespace as N
        from mission_inspection.worker import work
        cfg = self.configuration()
        from mission_inspection.worker import MAX_TIMEOUT
        self.assertEqual(cfg['timeout'], 420)
        self.assertLessEqual(cfg['timeout'], MAX_TIMEOUT)
        args = N(enable_inference=True, strategy='fast', reader='gauge', legacy_root=cfg['legacy_root'], bindings=None,
                 gauges=cfg['gauges'], allow_live=True, limit=1, watch=False, timeout=cfg['timeout'], service_id='t')
        with patch('mission_inspection.worker.memory', return_value={'MemAvailable': 8 * 1024 ** 3}):
            work(self.store, args)                      # empty queue: must start and return, not reject its settings
        with self.assertRaises(ValueError):
            work(self.store, N(**dict(vars(args), timeout=MAX_TIMEOUT + 1)))

    def test_assistant_flag_is_passed_only_when_configured(self):
        worker, _ = self.start(self.configuration(vlm_assist=True))['worker']
        self.assertIn('--vlm-assist', worker)

    def test_an_open_circuit_is_never_restarted_silently(self):
        self.store.set('worker_halt', {'reason': 'previous failure'})
        with self.assertRaises(RuntimeError):
            self.start(self.configuration())


if __name__ == '__main__':
    unittest.main()
