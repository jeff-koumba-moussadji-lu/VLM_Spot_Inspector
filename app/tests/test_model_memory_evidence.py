"""Regression for the real missed guard sample and four-slot false readiness.

All Docker calls are fake. These tests establish control/evidence behavior,
not a cause or solution for the device's actual memory pressure.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mission_inspection.model_service import MIN_AVAILABLE, MODEL_ARGS, Supervisor, slot_profile, attention_evidence
from mission_inspection.util import read_json
from test_model_service import FakeDocker, CID


class ModelMemoryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.docker = FakeDocker()
        self.available = 4 * 1024 ** 3

    def supervisor(self, **kwargs):
        return Supervisor(self.root, docker=self.docker,
                          sampler=kwargs.pop('sampler', lambda: {'MemAvailable': self.available}),
                          getter=kwargs.pop('getter', lambda path: {'status': 'ok'} if path == '/health'
                                            else [{'id': 0, 'n_ctx': 2048, 'is_processing': False}]),
                          check_port=lambda: None, **kwargs)

    def lines(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_requested_profile_avoids_installed_servers_auto_four_slot_rule(self):
        # Model the relevant external behavior verified in official commit
        # 1f5accb8d0056e6099cd5b772b1cb787dd590a13, server.cpp:4448 and
        # common/arg.cpp:1946. This is a parser-contract regression, not a live
        # model or memory benchmark.
        def observed_parallel(arguments):
            parallel = int(arguments[arguments.index('--parallel') + 1])
            unified = '--kv-unified' in arguments or '-kvu' in arguments
            if parallel == 1 and not unified:
                parallel, unified = 4, True
            return parallel, unified
        old_arguments = [value for value in MODEL_ARGS if value != '--kv-unified']
        self.assertEqual(observed_parallel(old_arguments), (4, True))
        self.assertEqual(observed_parallel(MODEL_ARGS), (1, True))
        self.assertEqual(MODEL_ARGS[MODEL_ARGS.index('--ctx-size') + 1], '2048')
        self.assertEqual(MODEL_ARGS[MODEL_ARGS.index('--image-max-tokens') + 1], '1024')
        self.assertEqual(MODEL_ARGS[MODEL_ARGS.index('--flash-attn') + 1], 'auto')

    def test_llm_flash_attention_cannot_substitute_for_vision_evidence(self):
        log = ('offloaded 37/37 layers to GPU\nclip_ctx: CLIP using CUDA0 backend\n'
               'llama_context: flash_attn = enabled\nwarmup: flash attention is disabled')
        result = attention_evidence(log)
        self.assertEqual(result['llm_flash_attention'], 'enabled')
        self.assertEqual(result['vision_flash_attention'], 'disabled')
        self.assertFalse(result['verified'])

    def test_vision_last_disabled_decision_overrides_earlier_enabled_line(self):
        log = ('clip_ctx: CLIP using CUDA0 backend\nwarmup: flash attention is enabled\n'
               'warmup: flash attention is disabled')
        self.assertFalse(attention_evidence(log)['verified'])

    def test_vision_flash_attention_on_cpu_does_not_pass_cuda_requirement(self):
        log = 'clip_ctx: CLIP using CPU backend\nwarmup: flash attention is enabled'
        result = attention_evidence(log)
        self.assertTrue(result['vision_flash_attention_verified'])
        self.assertFalse(result['vision_cuda_verified'])
        self.assertFalse(result['verified'])

    def test_disabled_or_missing_vision_evidence_stops_before_ready(self):
        for vision_line in ('warmup: flash attention is disabled', ''):
            with self.subTest(vision_line=vision_line):
                self.docker = FakeDocker(logs=('offloaded 37/37 layers to GPU\n'
                                              'clip_ctx: CLIP using CUDA0 backend\n' + vision_line))
                sup = self.supervisor()
                ready = []
                with self.assertRaisesRegex(RuntimeError, 'Vision acceleration profile unavailable'):
                    sup.start(ready_callback=lambda _: ready.append(True))
                self.assertEqual(ready, [])
                state = read_json(sup.path)
                self.assertFalse(state['attention_evidence']['verified'])
                self.assertNotIn('ready_at', state)
                self.assertTrue(state['stop_confirmed'])

    def test_verified_cuda_vision_mode_is_recorded_without_claiming_memory_savings(self):
        sup = self.supervisor()
        result = sup.start(ready_callback=lambda instance: instance.stop_threads.set())
        evidence = result['attention_evidence']
        self.assertTrue(evidence['verified'])
        self.assertEqual(evidence['vision_backend'], 'CUDA0')
        self.assertEqual(evidence['vision_flash_attention'], 'enabled')
        self.assertEqual(evidence['basis'], 'current_container_startup_log')
        self.assertFalse(evidence['memory_reduction_measured'])

    def test_preflight_low_sample_is_saved_before_rejection_without_container_creation(self):
        self.available = MIN_AVAILABLE - 17
        sup = self.supervisor()
        with self.assertRaisesRegex(RuntimeError, str(self.available)):
            sup.start()
        failure = read_json(sup.root / 'memory_failure.json')
        self.assertEqual(failure['available_bytes'], MIN_AVAILABLE - 17)
        self.assertEqual(failure['minimum_available_bytes'], MIN_AVAILABLE)
        self.assertEqual(failure['phase'], 'startup_preflight')
        self.assertTrue(failure['measurement_available'])
        self.assertFalse(failure['passed'])
        self.assertEqual(self.lines(sup.root / 'memory_preflight.jsonl')[-1], failure)
        self.assertEqual(self.docker.calls, [])

    def test_floor_unchanged_and_exact_boundary_is_accepted(self):
        self.available = MIN_AVAILABLE
        sup = self.supervisor()
        self.assertEqual(sup.require_memory('boundary')['MemAvailable'], MIN_AVAILABLE)
        evidence = self.lines(sup.root / 'memory_preflight.jsonl')[-1]
        self.assertTrue(evidence['passed'])
        self.assertEqual(evidence['minimum_available_bytes'], 1610612736)

    def test_missing_invalid_or_throwing_measurement_is_distinct_from_low_memory(self):
        def broken():
            raise OSError('fixture sampler failure')
        cases = [lambda: {}, lambda: {'MemAvailable': float('nan')}, broken]
        for sampler in cases:
            with self.subTest(sampler=sampler):
                sup = self.supervisor(sampler=sampler)
                with self.assertRaisesRegex(RuntimeError, 'measurement unavailable'):
                    sup.require_memory('fixture_missing')
                failure = read_json(sup.root / 'memory_failure.json')
                self.assertFalse(failure['measurement_available'])
                self.assertIsNone(failure['available_bytes'])
                self.assertFalse(failure['passed'])

    def test_main_check_failure_sample_is_in_telemetry_and_final_state(self):
        sup = self.supervisor()
        def lower(instance):
            self.available = MIN_AVAILABLE - 12345
            instance.check()
        with self.assertRaisesRegex(RuntimeError, 'below the 1.5 GiB floor'):
            sup.start(ready_callback=lower)
        failures = [x for x in self.lines(sup.out / 'memory_guard.jsonl') if not x['passed']]
        self.assertTrue(any(x['phase'] == 'supervisor_check' for x in failures))
        self.assertTrue(all(x['available_bytes'] == self.available for x in failures))
        final = read_json(sup.path)
        self.assertEqual(final['memory_failure']['available_bytes'], self.available)
        self.assertTrue(final['stop_confirmed'])

    def test_background_guard_saves_failed_sample_before_stopping_owned_model(self):
        sup = self.supervisor()
        observed_before_stop = []
        real_call = self.docker.call
        def call(*args, **kwargs):
            if args[0] == 'stop':
                observed_before_stop.append(read_json(sup.out / 'memory_failure.json'))
            return real_call(*args, **kwargs)
        self.docker.call = call
        def lower(instance):
            self.available = MIN_AVAILABLE - 64
            instance.guard_once()
            instance.stop_threads.set()
        sup.start(ready_callback=lower)
        self.assertTrue(observed_before_stop)
        self.assertEqual(observed_before_stop[0]['available_bytes'], MIN_AVAILABLE - 64)
        self.assertEqual(observed_before_stop[0]['phase'], 'background_guard')
        self.assertFalse(self.docker.current['State']['Running'])

    def test_before_model_start_rejection_records_sample_and_never_starts_container(self):
        calls = [0]
        def sampler():
            calls[0] += 1
            return {'MemAvailable': 4 * 1024 ** 3 if calls[0] == 1 else MIN_AVAILABLE - 8}
        sup = self.supervisor(sampler=sampler)
        # Suppress only the competing fixture thread so this test deterministically
        # exercises the main loop's before-start sample.
        with patch.object(sup, '_watch_memory', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'below the 1.5 GiB floor'):
                sup.start()
        failure = read_json(sup.out / 'memory_failure.json')
        self.assertEqual(failure['phase'], 'before_model_start')
        self.assertEqual(failure['available_bytes'], MIN_AVAILABLE - 8)
        self.assertFalse(any(c[0] == 'start' for c in self.docker.calls))
        self.assertTrue(read_json(sup.path)['stop_confirmed'])

    def test_four_idle_slots_are_rejected_without_ready_callback(self):
        slots = [{'id': i, 'n_ctx': 2048, 'is_processing': False} for i in range(4)]
        sup = self.supervisor(getter=lambda path: {'status': 'ok'} if path == '/health' else slots)
        ready = []
        with self.assertRaisesRegex(RuntimeError, 'runtime profile mismatch'):
            sup.start(ready_callback=lambda _: ready.append(True))
        self.assertEqual(ready, [])
        record = read_json(sup.path)
        self.assertEqual(record['startup_slots'], slots)
        self.assertEqual(record['actual_slot_count'], 4)
        self.assertFalse(record['runtime_profile_verified'])
        self.assertNotIn('ready_at', record)
        self.assertTrue(record['stop_confirmed'])
        self.assertEqual([c for c in self.docker.calls if c[0] == 'stop'], [('stop', '-t', '5', CID)])

    def test_missing_wrong_or_noninteger_context_cannot_verify(self):
        for slots in ([{'is_processing': False}], [{'n_ctx': 4096}], [{'n_ctx': '2048'}], [{'n_ctx': True}], None):
            with self.subTest(slots=slots):
                self.assertFalse(slot_profile(slots)['verified'])
        self.assertTrue(slot_profile([{'n_ctx': 2048}])['verified'])

    def test_correct_observed_profile_still_requires_idle_before_readiness(self):
        requested = [0]
        def getter(path):
            if path == '/health':
                return {'status': 'ok'}
            requested[0] += 1
            return [{'id': 0, 'n_ctx': 2048, 'is_processing': requested[0] == 1}]
        sup = self.supervisor(getter=getter, waiter=lambda _: None)
        record = sup.start(ready_callback=lambda instance: instance.stop_threads.set())
        self.assertEqual(requested[0], 2)
        self.assertTrue(record['runtime_profile_verified'])
        self.assertEqual(record['actual_slot_count'], 1)


if __name__ == '__main__':
    unittest.main()
