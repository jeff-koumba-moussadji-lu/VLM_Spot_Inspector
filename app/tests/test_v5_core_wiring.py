"""Cross-component boot wiring and robot identity checks, without device claims."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import MagicMock, patch

from mission_inspection import collector, services
from mission_inspection.cli import parser
from mission_inspection.store import Store


class CoreWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name, disk_reserve=0)

    def test_enrolled_robot_mismatch_stops_before_cursor_or_capture_query(self):
        robot, client = MagicMock(), MagicMock()
        robot._time_sync_thread = None
        args = N(robot='robot', username='spotadmin', credential_fd=None,
                 service_id='collector-service', expected_robot_serial='ENROLLED')
        with patch.object(collector, 'connect', return_value=(robot, client, object, 'OTHER')), \
                patch.object(collector, 'Poller') as poller:
            with self.assertRaisesRegex(RuntimeError, 'enrolled robot'):
                collector.collect(self.store, args)
        poller.assert_not_called()
        client.query_stored_captures.assert_not_called()
        self.assertTrue(self.store.get('collector_status')['failed'])
        self.assertEqual(self.store.jobs(), [])

    def test_journal_child_has_no_growing_file_and_no_password_in_command(self):
        process = MagicMock(pid=1234)
        process.poll.return_value = None
        with patch.object(services.subprocess, 'Popen', return_value=process) as launch, \
                patch.object(services, 'start_ticks', return_value=55), \
                patch.object(services.os, 'write', side_effect=lambda fd, data: len(data)) as pipe_write:
            result = services.launch(self.store, 'collector', ['collect', '--epoch', 'one'],
                {'username': 'account', 'password': 'private-test-sentinel'}, journal=True)
        args, kwargs = launch.call_args
        self.assertNotIn('private-test-sentinel', repr(args))
        self.assertIsNone(kwargs['stdout'])
        self.assertEqual(len(kwargs['pass_fds']), 1)
        self.assertIn(b'private-test-sentinel', pipe_write.call_args.args[1])
        self.assertEqual(result['log'], 'journal:project-gauge-pipeline.service')
        self.assertEqual(list((Path(self.tmp.name) / 'logs').iterdir()), [])

    def test_cli_propagates_generation_and_enrolled_identity_arguments(self):
        worker = parser().parse_args(['worker', '--model-state-root', '/var/lib/project-gauge-ai',
                                      '--expected-model-run', 'run-id'])
        self.assertEqual(worker.expected_model_run, 'run-id')
        for command in ('collect', 'publish-daq'):
            args = [command, '--expected-robot-serial', 'ROBOT']
            if command == 'collect':
                args += ['--epoch', 'epoch']
            self.assertEqual(parser().parse_args(args).expected_robot_serial, 'ROBOT')


if __name__ == '__main__':
    unittest.main()
