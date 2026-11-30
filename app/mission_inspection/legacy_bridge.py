"""One-image child process. Reuses the installed reader without editing it.

This executable is called by the queue worker, not directly by the operator.
"""
import hashlib
import json
import math
import os
import sys
import time
import traceback
import urllib.error
from pathlib import Path


def safe_diagnostics(value):
    """Keep invalid model diagnostics JSON-safe without accepting their values."""
    if isinstance(value, float) and not math.isfinite(value):
        return '<nonfinite:%s>' % value
    if isinstance(value, dict):
        return {key: safe_diagnostics(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_diagnostics(item) for item in value]
    return value


def main():
    request_path, response_path = map(Path, sys.argv[1:3])
    request = json.loads(request_path.read_text())
    source = Path(request['legacy_root']).resolve()
    for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[name] = '2'
    if hasattr(os, 'sched_getaffinity'):
        allowed = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, allowed[:2])
    os.nice(10)
    # Adapters belong to this installed sidecar, even if the legacy engine lives
    # beside an older mission_inspection package. Keep only its edge/dependency
    # imports available after the current package root.
    kit = Path(__file__).resolve().parents[1]
    if request.get('reader') == 'gauge':
        # The CPU gauge reader uses only this kit and its bundled vision libraries.
        sys.path[:0] = [str(kit), str(kit / '.vision')]
    else:
        sys.path[:0] = [str(Path(__file__).parents[1]), str(source / '.deps'), str(source)]
    from mission_inspection.util import clean_error
    pipe = None
    started = time.monotonic()
    try:
        selected = request.get('reader', 'legacy')
        if selected == 'general':
            from mission_inspection.general_reader import GeneralReader
            pipe = GeneralReader(root=Path(request['workspace']), strategy=request['strategy'])
            adapter_file = 'general_reader.py'
        elif selected == 'legacy':
            from mission_inspection.reader_v2 import ReaderV2
            pipe = ReaderV2(root=Path(request['workspace']), strategy=request['strategy'],
                          ocr_backend='cpu', threads=2, gpu_evidence={})
            adapter_file = 'reader_v2.py'
        elif selected == 'gauge':
            from mission_inspection.hybrid import Hybrid
            pipe = Hybrid(root=Path(request['workspace']))
            pipe.budget = request.get('budget_seconds')
            adapter_file = 'hybrid.py'
        else:
            raise ValueError('Child request must select general, legacy or gauge reader')
        row = pipe.inspect(request['capture'], Path(request['workspace']) / 'output')
        row['deployment'] = 'VLM_Spot_Inspector; see capture provenance'
        row['reader_mode'] = selected
        row['testkit_note'] = ('Read on the Core I/O CPU; the local model was not used for this photo'
                               if selected == 'gauge' and not row.get('vlm_called') else
                               'Reader outputs preserve candidate status and localization evidence; '
                               'GPU attribution not independently reverified by this adapter')
        response = {'ok': row.get('status') != 'error', 'result': row,
                    'adapter_wall_seconds': time.monotonic() - started,
                    'reader_identity': pipe.identity,
                    'adapter_sha256': hashlib.sha256(Path(__file__).with_name(adapter_file).read_bytes()).hexdigest(),
                    'bridge_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    except urllib.error.HTTPError as error:
        body = clean_error(error.read(8192).decode('utf-8', 'replace'))
        response = {'ok': False, 'error_kind': 'http', 'http_status': error.code,
                    'error': clean_error(error), 'server_error_body': body,
                    'server_cancellation_confirmed': False}
    except Exception as error:
        response = {'ok': False, 'error_kind': type(error).__name__, 'error': clean_error(error),
                    'traceback': clean_error(traceback.format_exc(limit=8)),
                    'server_cancellation_confirmed': False}
    finally:
        if pipe is not None:
            try:
                pipe.close()
            except Exception as error:
                response['ok'] = False
                response['cleanup_error'] = clean_error(error)
    # A raw model diagnostic can contain NaN even when the measurement was
    # correctly rejected. Retain it as text so error/result persistence succeeds.
    response = safe_diagnostics(response)
    temporary = response_path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(response, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, response_path)
    return 0 if response['ok'] else 2


if __name__ == '__main__':
    sys.exit(main())
