"""Read-only diagnostic filtering tests. No Docker or sudo process is run."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mission_inspection.model_diagnostics import (
    FLOOR, NAME, OWNER_KEY, container_evidence, docker_read, filtered_args, filtered_env,
    filtered_logs, main, memory_sample, report, telemetry,
)

CID = 'a' * 64
RUN = 'e' * 32
JOB = 'b' * 32
SECRET = 'private-value-do-not-print'


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = self.root / 'installed'
        (self.app / 'mission_inspection').mkdir(parents=True)
        (self.app / 'mission_inspection/model_service.py').write_text('# fixture source\n')
        self.spool = self.root / 'spool'
        self.model = self.spool / 'model'
        self.run = self.model / RUN
        self.run.mkdir(parents=True)
        self.record = {'container_id': CID, 'run_id': RUN, 'state': 'stopped',
                       'actual_slot_count': 4, 'stop_confirmed': True,
                       'error': SECRET, 'model_command': ['llama-server', '--parallel', '1', '--api-key', SECRET],
                       'startup_slots': [{'id': i, 'n_ctx': 2048, 'is_processing': False} for i in range(4)]}
        (self.model / 'state.json').write_text(json.dumps(self.record))
        self.info = {'Id': CID, 'Name': '/' + NAME, 'Image': 'sha256:' + '9' * 64,
                     'Path': '/opt/llama.cpp/build/bin/llama-server',
                     'Args': ['--parallel', '1', '--api-key', SECRET, '--ctx-size=2048'],
                     'Config': {'Labels': {OWNER_KEY: RUN, 'private': SECRET},
                                'Cmd': ['--parallel', '1', '--secret-token', SECRET],
                                'Entrypoint': ['/opt/llama.cpp/build/bin/llama-server'],
                                'Env': ['LLAMA_ARG_N_PARALLEL=4', 'ORBIT_TOKEN=' + SECRET,
                                        'LLAMA_ARG_CTX_SIZE=' + SECRET]},
                     'State': {'ExitCode': 137, 'OOMKilled': False, 'Running': False,
                               'Error': SECRET, 'FinishedAt': '2026-11-05T17:50:20.0Z'}}
        self.commands = []

    def docker(self, args):
        self.commands.append(args)
        if args[0] == 'inspect':
            return {'ok': True, 'stdout': json.dumps([self.info])}
        if args[0] == 'logs':
            return {'ok': True, 'stdout': '\n'.join([
                'build: 12345 (abcdef12) with gcc',
                'llama_context: n_ctx = 2048',
                'llama_context: n_seq_max = 4',
                'llama_context: kv_unified = true',
                'llama_kv_cache: CUDA0 KV buffer size = 123.45 MiB',
                'ggml_cuda_init: password=' + SECRET,
                'llama_context: API_KEY=' + SECRET,
                'private-unrelated-line ' + SECRET,
                'srv processing user image and prompt contents omitted',
            ])}
        raise AssertionError('Unexpected command could mutate Docker')

    def sample(self, value, index=0, **extra):
        return dict({'at': '2026-11-05T17:50:%02d.000Z' % index,
                     'elapsed': float(index), 'memory': {'MemAvailable': value, 'MemTotal': 16 * 1024**3,
                                                        'SwapTotal': 8 * 1024**3, 'SwapFree': 5 * 1024**3,
                                                        'SECRET': SECRET}}, **extra)

    def test_report_preserves_effective_settings_oom_flag_and_worker_pressure(self):
        rows = [self.sample(FLOOR + 100, 0), self.sample(FLOOR - 200, 1)]
        attempt = self.spool / 'attempts' / JOB / '1'
        attempt.mkdir(parents=True)
        (attempt / 'failure.json').write_text(json.dumps({'error': SECRET}))
        (attempt / 'telemetry.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        # Old supervisor records omit the failed sample. The worker retained it.
        (self.run / 'memory_guard.jsonl').write_text(json.dumps(rows[0]) + '\n')
        (self.run / 'startup_model.log').write_text('llama_context: n_ctx = 2048\npassword=' + SECRET)
        before = sorted(str(p) for p in self.spool.rglob('*'))
        value = report(self.app, self.spool, runner=self.docker)
        self.assertEqual(value['docker']['environment']['LLAMA_ARG_N_PARALLEL'], '4')
        self.assertIn('--parallel', value['docker']['args']['items'])
        self.assertEqual(value['docker']['state']['ExitCode'], 137)
        self.assertIs(value['docker']['state']['OOMKilled'], False)
        self.assertEqual(value['model_record']['actual_slot_count'], 4)
        worker = value['worker_attempts'][0]
        self.assertTrue(worker['failure_file_present'])
        self.assertEqual(worker['telemetry']['samples_below_1_5_GiB'], 1)
        self.assertEqual(worker['telemetry']['minimum_observed']['memory']['MemAvailable'], FLOOR - 200)
        self.assertEqual(worker['telemetry']['last_five'][-1]['elapsed'], 1.0)
        self.assertEqual(value['model_telemetry']['samples_below_1_5_GiB'], 0)
        self.assertIn('exact_guard_failure_sample', value['missing_evidence'])
        self.assertNotIn(SECRET, json.dumps(value))
        self.assertEqual(before, sorted(str(p) for p in self.spool.rglob('*')))
        self.assertEqual([c[0] for c in self.commands], ['inspect', 'logs'])

    def test_exact_guard_record_retains_failure_and_omits_raw_exception(self):
        failed = self.sample(FLOOR - 1, passed=False, measurement_available=True,
                             minimum_available_bytes=FLOOR, phase='supervisor_check',
                             measurement_error=SECRET)
        (self.run / 'memory_failure.json').write_text(json.dumps(failed))
        value = report(self.app, self.spool, runner=self.docker)
        self.assertFalse(value['exact_guard_failure']['passed'])
        self.assertEqual(value['exact_guard_failure']['phase'], 'supervisor_check')
        self.assertEqual(value['exact_guard_failure']['memory']['MemAvailable'], FLOOR - 1)
        self.assertTrue(value['exact_guard_failure']['measurement_error_present'])
        self.assertNotIn(SECRET, json.dumps(value))

    def test_preflight_failure_without_run_directory_is_preserved(self):
        (self.model / 'state.json').unlink()
        failure = self.sample(FLOOR - 20, phase='startup_preflight', passed=False,
                              measurement_available=True, run_id=None)
        (self.model / 'memory_failure.json').write_text(json.dumps(failure))
        value = report(self.app, self.spool, runner=lambda _: self.fail('No container identity'))
        self.assertFalse(value['exact_guard_failure']['passed'])
        self.assertIsNone(value['exact_guard_failure']['run_id'])
        self.assertEqual(value['exact_guard_failure']['phase'], 'startup_preflight')
        self.assertEqual(value['preflight_guard_failure'], value['exact_guard_failure'])

    def test_unowned_container_logs_are_never_read(self):
        self.info['Config']['Labels'][OWNER_KEY] = 'f' * 32
        value = container_evidence(self.record, runner=self.docker)
        self.assertEqual(value['status'], 'ownership_mismatch')
        self.assertEqual(len(self.commands), 1)

    def test_argument_and_environment_values_have_strict_allowlists(self):
        values = ['--parallel', SECRET, '--ctx-size=2048', '--api-key=' + SECRET,
                  '--image-max-tokens', '768', '--model', '/private/' + SECRET, '--slots']
        filtered = filtered_args(values)
        self.assertNotIn(SECRET, json.dumps(filtered))
        self.assertIn('2048', filtered['items'])
        self.assertIn('768', filtered['items'])
        env = filtered_env(['LLAMA_ARG_THREADS=2', 'LLAMA_ARG_API_KEY=' + SECRET,
                            'PASSWORD=' + SECRET, 'LLAMA_ARG_BATCH=' + SECRET])
        self.assertEqual(env['LLAMA_ARG_THREADS'], '2')
        self.assertEqual(env['LLAMA_ARG_BATCH'], '<redacted-nonstandard-value>')
        self.assertNotIn(SECRET, json.dumps(env))

    def test_missing_files_do_not_create_spool_or_database(self):
        absent = self.root / 'does-not-exist'
        value = report(self.app, absent, runner=lambda _: self.fail('No identity allows Docker access'))
        self.assertFalse(absent.exists())
        self.assertIn('current_model_state', value['missing_evidence'])
        self.assertIn('worker_attempt_telemetry', value['missing_evidence'])

    def test_bounded_telemetry_reports_incomplete_scan_and_retains_tail(self):
        path = self.run / 'memory_guard.jsonl'
        rows = [self.sample(FLOOR + 20, 0), self.sample(FLOOR + 10, 1), self.sample(FLOOR - 3, 2)]
        path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n')
        with patch('mission_inspection.model_diagnostics.LIMIT', 32):
            value = telemetry(self.spool, path)
        self.assertFalse(value['complete_file_scanned'])
        self.assertEqual(value['last_five'][-1]['memory']['MemAvailable'], FLOOR - 3)

    def test_filter_logs_has_line_limit_and_removes_secret_bearing_lines(self):
        value = filtered_logs('\n'.join(['llama_context: n_ctx = 2048'] * 120 +
                                        ['CUDA0 token=' + SECRET, 'build: secret=' + SECRET]))
        self.assertEqual(len(value['lines']), 100)
        self.assertTrue(value['truncated'])
        self.assertNotIn(SECRET, json.dumps(value))
        self.assertIsNone(memory_sample({'memory': {'MemAvailable': float('nan')}}))

    def test_vision_attention_and_unsupported_graph_logs_are_retained(self):
        lines = [
            'clip_ctx: CLIP using CPU backend',
            'clip_ctx: CLIP using CUDA0 backend',
            'warmup: flash attention is enabled',
            'warmup: flash attention is disabled',
            'warmup: graph contains unsupported operators',
            'warmup: unsupported ops in vision graph',
        ]
        value = filtered_logs('\n'.join(lines + ['warmup: flash attention is enabled secret=' + SECRET]))
        self.assertEqual(value['lines'], lines)
        self.assertNotIn(SECRET, json.dumps(value))

    def test_attention_record_is_filtered_and_separate_from_llm_decision(self):
        attention = {'requested_mode': 'auto', 'vision_backend': 'CUDA0',
                     'vision_flash_attention': 'enabled', 'llm_flash_attention': 'disabled',
                     'vision_cuda_verified': True, 'vision_flash_attention_verified': True,
                     'verified': True, 'basis': 'current_container_startup_log',
                     'memory_reduction_measured': False, 'private': SECRET}
        self.record.update(attention_evidence=attention, runtime_profile_verified=True)
        (self.model / 'state.json').write_text(json.dumps(self.record))
        value = report(self.app, self.spool, runner=self.docker)
        recorded = value['model_record']['attention_evidence']
        self.assertEqual(recorded, {key: val for key, val in attention.items() if key != 'private'})
        self.assertTrue(value['model_record']['runtime_profile_verified'])
        self.assertNotIn(SECRET, json.dumps(value))

        attention.update(vision_backend=SECRET, vision_flash_attention=SECRET,
                         llm_flash_attention=SECRET, basis=SECRET, requested_mode=SECRET)
        (self.model / 'state.json').write_text(json.dumps(self.record))
        value = report(self.app, self.spool, runner=self.docker)
        self.assertEqual(value['model_record']['attention_evidence']['vision_backend'],
                         '<unapproved-backend-redacted>')
        self.assertNotIn(SECRET, json.dumps(value))

    def test_four_slot_shared_cache_evidence_is_reported_without_multiplication(self):
        self.record['runtime_profile_verified'] = False
        (self.model / 'state.json').write_text(json.dumps(self.record))
        lines = ['llama_context: n_seq_max = 4', 'llama_context: kv_unified = true',
                 'llama_kv_cache: CUDA0 KV buffer size = 288.00 MiB']
        (self.run / 'startup_model.log').write_text('\n'.join(lines))
        value = report(self.app, self.spool, runner=self.docker)
        self.assertEqual(value['model_record']['actual_slot_count'], 4)
        self.assertFalse(value['model_record']['runtime_profile_verified'])
        self.assertEqual(value['saved_startup_log']['lines'], lines)
        self.assertIn('Slot count alone does not establish total KV memory allocation.', value['interpretation'])

    def test_explicit_output_is_private_new_file_only(self):
        output = self.root / 'report.json'
        with patch('mission_inspection.model_diagnostics.report', return_value={'safe': True}), \
             patch('builtins.print'):
            main(['--root', str(self.app), '--spool', str(self.spool), '--output', str(output)])
            with self.assertRaises(FileExistsError):
                main(['--output', str(output)])
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(output.read_text()), {'safe': True})

    def read_with_fake_cli(self, script, timeout=2):
        """Exercise the real pipe/selector path, substituting Python for sudo/Docker."""
        original_popen = subprocess.Popen
        calls = []

        def launch(command, **kwargs):
            calls.append((command, kwargs))
            return original_popen([sys.executable, '-c', script], **kwargs)

        with patch('mission_inspection.model_diagnostics.subprocess.Popen', side_effect=launch), \
             patch('mission_inspection.model_diagnostics.os.killpg') as group_signal:
            result = docker_read(['inspect', '--type', 'container', CID], timeout=timeout)
        group_signal.assert_not_called()
        self.assertEqual(calls[0][0], ['sudo', '-n', 'docker', 'inspect', '--type', 'container', CID])
        self.assertIs(calls[0][1]['start_new_session'], False)
        self.assertEqual(calls[0][1]['stdin'], subprocess.DEVNULL)
        return result

    def test_docker_cli_preserves_caller_session_for_terminal_sudo_ticket(self):
        result = self.read_with_fake_cli('import os; print(os.getsid(0))')
        self.assertTrue(result['ok'])
        self.assertEqual(int(result['stdout']), os.getsid(0))

    def test_known_command_failures_are_distinguished_without_raw_output(self):
        cases = [
            ('sudo: a password is required', 'sudo_authentication_required'),
            ('sudo: a terminal is required to read the password; either use the -S option',
             'sudo_authentication_required'),
            ('sudo: no tty present and no askpass program specified', 'sudo_authentication_required'),
            (SECRET + ' is not in the sudoers file. This incident will be reported.',
             'sudo_authorization_denied'),
            ('Sorry, user ' + SECRET + ' is not allowed to execute /usr/bin/docker as root.',
             'sudo_authorization_denied'),
            ('Error: No such object: ' + SECRET, 'container_missing'),
            ('Error response from daemon: No such container: ' + SECRET, 'container_missing'),
            ('permission denied while trying to connect to the Docker daemon socket at ' + SECRET,
             'docker_access_denied'),
            ('Cannot connect to the Docker daemon at ' + SECRET + '. Is the docker daemon running?',
             'docker_daemon_unavailable'),
            ('sudo: docker: command not found', 'docker_command_unavailable'),
            ('unrecognized failure containing ' + SECRET, 'docker_read_failed'),
        ]
        for message, status in cases:
            with self.subTest(status=status, message=message.split(':', 1)[0]):
                script = 'import sys; sys.stderr.write(%r); sys.exit(1)' % (message + '\n' + SECRET)
                result = self.read_with_fake_cli(script)
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], status)
                self.assertEqual(result['exit_code'], 1)
                self.assertNotIn('stdout', result)
                self.assertNotIn(SECRET, json.dumps(result))

    def test_docker_error_is_preserved_by_container_report_without_reading_logs(self):
        result = self.read_with_fake_cli('import sys; sys.stderr.write("sudo: a password is required"); sys.exit(1)')
        calls = []

        def failure(args):
            calls.append(args)
            return result

        value = container_evidence(self.record, runner=failure)
        self.assertEqual(value['status'], 'sudo_authentication_required')
        self.assertEqual([call[0] for call in calls], ['inspect'])

    def test_timeout_signals_only_owned_cli_and_escalates_if_it_does_not_exit(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired('fixture', 2), 0]
        selector = Mock()
        selector.get_map.return_value = {1: object()}
        with patch('mission_inspection.model_diagnostics.subprocess.Popen', return_value=proc), \
             patch('mission_inspection.model_diagnostics.selectors.DefaultSelector') as selector_type, \
             patch('mission_inspection.model_diagnostics.time.monotonic', side_effect=[0, 2]), \
             patch('mission_inspection.model_diagnostics.os.killpg') as group_signal:
            selector_type.return_value.__enter__.return_value = selector
            result = docker_read(['inspect', '--type', 'container', CID], timeout=1)
        self.assertEqual(result['status'], 'command_timeout')
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 2)
        proc.stdout.close.assert_called_once_with()
        group_signal.assert_not_called()

    def test_normal_timeout_terminates_owned_cli_without_group_signal(self):
        result = self.read_with_fake_cli('import time; time.sleep(30)', timeout=.05)
        self.assertEqual(result['status'], 'command_timeout')


if __name__ == '__main__':
    unittest.main()
