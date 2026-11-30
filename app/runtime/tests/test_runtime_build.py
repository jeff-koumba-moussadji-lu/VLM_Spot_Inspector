import contextlib
import hashlib
import io
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import tarfile
import unittest
from unittest.mock import Mock, patch
import zipfile

SPEC = importlib.util.spec_from_file_location('runtime_builder', Path(__file__).parents[1] / 'build_runtime.py')
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def compiled_fixture(root, fa='ON', machine=183):
    build = root / 'build'
    binpath = build / 'bin'
    binpath.mkdir(parents=True)
    cache = {'GGML_CUDA:BOOL': 'ON', 'GGML_CUDA_FA:BOOL': fa,
             'CMAKE_CUDA_ARCHITECTURES:STRING': '72',
             'GGML_CUDA_GRAPHS:BOOL': 'OFF', 'GGML_CUDA_NO_VMM:BOOL': 'ON'}
    (build / 'CMakeCache.txt').write_text('\n'.join(k + '=' + v for k, v in cache.items()) + '\n')
    flags = build / 'ggml/src/ggml-cuda/CMakeFiles/ggml-cuda.dir/flags.make'
    flags.parent.mkdir(parents=True)
    flags.write_text('CUDA_DEFINES = -DGGML_CUDA_NO_VMM\n')
    header = bytearray(64)
    header[:6] = b'\x7fELF\x02\x01'
    header[18:20] = machine.to_bytes(2, 'little')
    (binpath / 'llama-server').write_bytes(header)
    (binpath / 'llama-server').chmod(0o700)
    (binpath / 'libggml-cuda.so').write_bytes(header)
    return cache


def receipt_fixture(root):
    settings = compiled_fixture(root)
    image = {'Id': 'sha256:' + 'a' * 64, 'Architecture': 'arm64', 'Os': 'linux',
             'Config': {'Labels': dict(builder.LABELS)}}
    record = {'schema': 'project-gauge-ai/runtime-build/1', 'image_id': image['Id'],
              'base_image_id': builder.BASE_IMAGE, 'source_commit': builder.COMMIT,
              'bundle_sha256': builder.BUNDLES, 'source_sha256': builder.BUNDLES['llama.cpp-source.tar.gz'],
              'cmake_sha256': next(v for k, v in builder.BUNDLES.items() if k.endswith('.whl')),
              'labels': dict(builder.LABELS),
              'build_evidence': {'confirmed_cache_settings': settings, 'cuda_no_fa_define_absent': True}}
    builder.atomic_receipt(root / 'build-results/runtime_receipt.json', record)
    return image, record


def resume_fixture(kit, work):
    (kit / 'bundles').mkdir(parents=True, exist_ok=True)
    source_bytes = b'project(test_resume)\n'
    source_archive = kit / 'bundles/llama.cpp-source.tar.gz'
    with tarfile.open(source_archive, 'w:gz') as archive:
        member = tarfile.TarInfo('llama.cpp-' + builder.COMMIT + '/CMakeLists.txt')
        member.size = len(source_bytes)
        archive.addfile(member, io.BytesIO(source_bytes))
    wheel_name = next(name for name in builder.BUNDLES if name.endswith('.whl'))
    with zipfile.ZipFile(kit / 'bundles' / wheel_name, 'w') as archive:
        archive.writestr('cmake/data/bin/cmake', b'cmake fixture')
    bundles = {name: builder.sha256(kit / 'bundles' / name) for name in builder.BUNDLES}
    work.mkdir(parents=True)
    with patch.object(builder, 'BUNDLES', bundles):
        builder.extract_sources(kit, work)
    compiled_fixture(work)
    settings = dict(builder.RESUME_SETTINGS, CMAKE_MAKE_PROGRAM='/usr/bin/make')
    (work / 'build/CMakeCache.txt').write_text('\n'.join(k + ':STRING=' + v for k, v in settings.items()) + '\n')
    (work / 'build/partial-object.o').write_bytes(b'previous compilation object')
    return bundles


class RuntimeBuildTests(unittest.TestCase):
    def test_resume_discovers_previous_pilot_work_without_discarding_objects(self):
        with tempfile.TemporaryDirectory() as td:
            kit, old = Path(td) / 'new', Path(td) / 'old-pilot-runtime'
            work = old / 'work' / ('a' * 32)
            bundles = resume_fixture(kit, work)
            with patch.object(builder, 'BUNDLES', bundles), \
                    patch.object(builder, 'PREVIOUS_PILOT_KIT', old), \
                    patch.object(builder, 'LEGACY_KIT', Path(td) / 'absent'), \
                    patch.object(builder, 'assert_work_inactive'):
                selected, _ = builder.choose_resume_work(kit)
            self.assertEqual(selected, work)
            self.assertEqual((work / 'build/partial-object.o').read_bytes(), b'previous compilation object')

    def test_reuses_verified_previous_pilot_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            kit, old = Path(td) / 'new', Path(td) / 'old-pilot-runtime'
            kit.mkdir(); old.mkdir()
            image, receipt = receipt_fixture(old)
            with patch.object(builder, 'PREVIOUS_PILOT_KIT', old), \
                    patch.object(builder, 'LEGACY_KIT', Path(td) / 'absent'):
                self.assertEqual(builder.reuse_receipt(kit, image), receipt)
            self.assertTrue((kit / 'build-results/runtime_receipt.json').is_file())

    def test_compiler_has_no_gpu_network_or_unbounded_resource_access(self):
        args = builder.compiler_args(Path('/kit'), Path('/work'), 'abc')
        for key, value in (('--runtime', 'runc'), ('--network', 'none'), ('--memory', '4g'),
                           ('--memory-swap', '4g'), ('--cpus', '1'), ('--entrypoint', '/bin/sh')):
            self.assertEqual(args[args.index(key) + 1], value)
        self.assertIn('--pull=never', args)
        self.assertIn('--read-only', args)
        self.assertNotIn('--gpus', args)
        self.assertNotIn('--privileged', args)
        self.assertNotIn('/models', ' '.join(args))
        self.assertIn(builder.BASE_IMAGE, args)

    def test_valid_compiled_candidate_still_not_gpu_verified(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compiled_fixture(root)
            evidence = builder.validate_build(root)
            self.assertTrue(evidence['cuda_no_fa_define_absent'])
            self.assertEqual(evidence['runtime_gpu_validation'], 'NOT_PERFORMED')

    def test_disabled_flash_attention_does_not_receive_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compiled_fixture(root, fa='OFF')
            with self.assertRaisesRegex(RuntimeError, 'GGML_CUDA_FA'):
                builder.validate_build(root)

    def test_compiler_define_cannot_contradict_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compiled_fixture(root)
            (root / 'build/ggml/src/ggml-cuda/CMakeFiles/ggml-cuda.dir/flags.make').write_text(
                'CUDA_DEFINES = -DGGML_CUDA_NO_FA\n')
            with self.assertRaisesRegex(RuntimeError, 'disable Flash'):
                builder.validate_build(root)

    def test_wrong_machine_binary_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compiled_fixture(root, machine=62)
            with self.assertRaisesRegex(RuntimeError, 'ARM64'):
                builder.validate_build(root)

    def test_valid_receipt_reused_without_compile(self):
        with tempfile.TemporaryDirectory() as td:
            image, record = receipt_fixture(Path(td))
            self.assertEqual(builder.reuse_receipt(Path(td), image)['image_id'], record['image_id'])
            self.assertEqual((Path(td) / 'build-results/runtime_receipt.json').stat().st_mode & 0o777, 0o600)

    def test_retagged_image_is_not_trusted(self):
        with tempfile.TemporaryDirectory() as td:
            image, _ = receipt_fixture(Path(td))
            image['Id'] = 'sha256:' + 'b' * 64
            with self.assertRaisesRegex(RuntimeError, 'not overwritten'):
                builder.reuse_receipt(Path(td), image)

    def test_missing_receipt_cannot_trust_tag(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(builder, 'LEGACY_KIT', Path(td) / 'missing'), \
                    self.assertRaisesRegex(RuntimeError, 'not overwritten'):
                builder.reuse_receipt(Path(td), {'Id': 'sha256:' + 'a' * 64})

    def test_verified_legacy_receipt_imports_without_rebuilding(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy, pilot = root / 'legacy', root / 'pilot'
            image, record = receipt_fixture(legacy)
            with patch.object(builder, 'LEGACY_KIT', legacy):
                result = builder.reuse_receipt(pilot, image)
            self.assertEqual(result, record)
            self.assertEqual(json.loads((pilot / 'build-results/runtime_receipt.json').read_text()), record)
            self.assertTrue((legacy / 'build-results/runtime_receipt.json').is_file())

    def test_invalid_current_receipt_does_not_silently_import_legacy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy, pilot = root / 'legacy', root / 'pilot'
            image, record = receipt_fixture(legacy)
            (pilot / 'build-results').mkdir(parents=True)
            current = pilot / 'build-results/runtime_receipt.json'
            current.write_text('{}')
            with patch.object(builder, 'LEGACY_KIT', legacy), self.assertRaisesRegex(RuntimeError, 'not overwritten'):
                builder.reuse_receipt(pilot, image)
            self.assertEqual(current.read_text(), '{}')

    def test_compile_failure_does_not_package_or_issue_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            image = {'Id': builder.BASE_IMAGE, 'Architecture': 'arm64', 'Os': 'linux'}
            with contextlib.ExitStack() as stack:
                for target, value in (
                    ('__file__', str(root / 'build_runtime.py')),
                    ('sys.platform', 'linux')):
                    stack.enter_context(patch.object(builder, target, value) if '.' not in target else
                                        patch.object(builder.sys, 'platform', value))
                stack.enter_context(patch.object(builder.platform, 'machine', return_value='aarch64'))
                stack.enter_context(patch.object(builder.os, 'geteuid', return_value=1000))
                stack.enter_context(patch.object(builder.shutil, 'which', return_value='/usr/bin/tool'))
                stack.enter_context(patch.object(builder.shutil, 'disk_usage', return_value=Mock(free=20 * builder.GIB)))
                stack.enter_context(patch.object(builder.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)))
                stack.enter_context(patch.object(builder, 'inspect_image', side_effect=[image, None]))
                stack.enter_context(patch.object(builder, 'lifecycle_locks', return_value=contextlib.nullcontext()))
                stack.enter_context(patch.object(builder, 'assert_no_model'))
                stack.enter_context(patch.object(builder, 'memory_available', return_value=8 * builder.GIB))
                stack.enter_context(patch.object(builder, 'extract_sources'))
                stack.enter_context(patch.object(builder, 'compile_runtime', side_effect=RuntimeError('required tool missing')))
                package = stack.enter_context(patch.object(builder, 'package_image'))
                with self.assertRaisesRegex(RuntimeError, 'required tool missing'):
                    builder.main([])
                package.assert_not_called()
                self.assertFalse((root / 'build-results/runtime_receipt.json').exists())

    def test_verified_legacy_work_resumes_without_touching_objects(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit, legacy = root / 'pilot', root / 'legacy'
            work = legacy / 'work' / ('8' * 32)
            bundles = resume_fixture(kit, work)
            before = (work / 'build/partial-object.o').read_bytes()
            with patch.object(builder, 'BUNDLES', bundles), patch.object(builder, 'LEGACY_KIT', legacy), \
                    patch.object(builder, 'assert_work_inactive'):
                selected, evidence = builder.choose_resume_work(kit)
            self.assertEqual(selected, work)
            self.assertTrue(evidence['archive_contents_verified'])
            self.assertFalse(evidence['prior_base_record_present'])
            self.assertEqual((work / 'build/partial-object.o').read_bytes(), before)

    def test_modified_source_refuses_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit, work = root / 'pilot', root / 'legacy'
            bundles = resume_fixture(kit, work)
            (work / 'source/CMakeLists.txt').write_text('modified source')
            with patch.object(builder, 'BUNDLES', bundles), self.assertRaisesRegex(RuntimeError, 'differs'):
                builder.validate_resume_inputs(kit, work)

    def test_modified_portable_cmake_refuses_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit, work = root / 'pilot', root / 'legacy'
            bundles = resume_fixture(kit, work)
            (work / 'cmake/cmake/data/bin/cmake').write_bytes(b'different tool')
            with patch.object(builder, 'BUNDLES', bundles), self.assertRaisesRegex(RuntimeError, 'differs'):
                builder.validate_resume_inputs(kit, work)

    def test_incomplete_cache_is_preserved_and_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit, work = root / 'pilot', root / 'legacy'
            bundles = resume_fixture(kit, work)
            cache = work / 'build/CMakeCache.txt'
            cache.write_text('GGML_CUDA_FA:BOOL=ON\n')
            with patch.object(builder, 'BUNDLES', bundles), self.assertRaisesRegex(RuntimeError, 'incomplete'):
                builder.validate_resume_inputs(kit, work)
            self.assertEqual(cache.read_text(), 'GGML_CUDA_FA:BOOL=ON\n')
            self.assertTrue((work / 'build/partial-object.o').exists())

    def test_wrong_source_path_refuses_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kit, work = root / 'pilot', root / 'legacy'
            bundles = resume_fixture(kit, work)
            cache = work / 'build/CMakeCache.txt'
            cache.write_text(cache.read_text().replace('/work/source', '/another/source'))
            with patch.object(builder, 'BUNDLES', bundles), self.assertRaisesRegex(RuntimeError, 'CMAKE_HOME_DIRECTORY'):
                builder.validate_resume_inputs(kit, work)

    def test_ambiguous_resume_requires_explicit_path(self):
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td)
            for name in ('a' * 32, 'b' * 32):
                (kit / 'work' / name).mkdir(parents=True)
            with patch.object(builder, 'LEGACY_KIT', kit / 'missing'), \
                    patch.object(builder, 'validate_resume_inputs', return_value={}), \
                    patch.object(builder, 'assert_work_inactive'), \
                    self.assertRaisesRegex(RuntimeError, 'Multiple verified'):
                builder.choose_resume_work(kit)

    def test_active_prior_compiler_blocks_other_resume_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td)
            for name in ('a' * 32, 'b' * 32):
                (kit / 'work' / name).mkdir(parents=True)
            with patch.object(builder, 'LEGACY_KIT', kit / 'missing'), \
                    patch.object(builder, 'validate_resume_inputs', return_value={}), \
                    patch.object(builder, 'assert_work_inactive', side_effect=RuntimeError('still active')), \
                    self.assertRaisesRegex(RuntimeError, 'still active'):
                builder.choose_resume_work(kit)

    def test_new_log_output_is_incremental_and_preserves_partial_line(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'compile.log'
            log.write_text('old output\n')
            offset = log.stat().st_size
            with log.open('a') as stream:
                stream.write('[ 21%] Building CUDA object\npartial')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                offset, pending, last = builder.emit_new_log(log, offset)
                with log.open('a') as stream:
                    stream.write(' line\n')
                offset, pending, last = builder.emit_new_log(log, offset, pending)
                builder.emit_new_log(log, offset, pending)
            self.assertEqual(output.getvalue(), '[ 21%] Building CUDA object\npartial line\n')
            self.assertEqual(last, 'partial line')

    def test_build_status_preserves_interrupted_state_and_log_activity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / 'work'
            work.mkdir()
            (work / 'compile.log').write_text('last compiler line\n')
            builder.update_build_state(root, work, 'a' * 32, 'interrupted', compiler_cleanup_confirmed=True)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                builder.show_build_status(root)
            state = json.loads(output.getvalue())
            self.assertEqual(state['stage'], 'interrupted')
            self.assertEqual(state['last_log_line'], 'last compiler line')
            self.assertFalse(state['live_process_checked'])


if __name__ == '__main__':
    unittest.main()
