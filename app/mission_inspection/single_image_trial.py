"""Run one already-queued inspection after the guarded model proves readiness.

This command never imports captures or retries a failed image. The normal
worker keeps ownership of inference, memory checks, deadlines, and results.
"""
import argparse
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from .model_background import readiness
from .store import Store
from .util import clean_error, lock, read_json, utcnow
from .worker import model_idle, work


class TrialStore:
    """Observe this worker's processing status while delegating queue ownership."""
    def __init__(self, store, service_id):
        self.store, self.service_id = store, service_id
        self.processing = []

    def __getattr__(self, name):
        return getattr(self.store, name)

    def set(self, key, value):
        if (key == 'worker_status' and isinstance(value, dict) and
                value.get('service_id') == self.service_id and value.get('state') == 'processing'):
            job = self.store.job(value.get('job'))
            if job is not None:
                self.processing.append((job['id'], job['attempts']))
        return self.store.set(key, value)


def require_ready(store, url):
    parsed = urlparse(url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or
            parsed.port != 8080 or parsed.path.rstrip('/') not in ('', '/v1') or
            parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('Trial requires the owned local model on HTTP port 8080')
    model_root = store.root / 'model'
    background = read_json(model_root / 'background.json')
    if not readiness(store.root, background):
        raise RuntimeError('Current owned background model readiness is not confirmed')
    model = read_json(model_root / 'state.json')
    attention = model.get('attention_evidence') or {}
    if (model.get('runtime_profile_verified') is not True or
            model.get('gpu_layer_offload_verified') is not True or
            attention.get('verified') is not True or attention.get('requested_mode') != 'auto'):
        raise RuntimeError('Current model lacks verified single-slot and CUDA vision-attention evidence')
    observed = model_idle(url)
    slots = observed['slots']
    if (len(slots) != 1 or type(slots[0].get('n_ctx')) is not int or slots[0]['n_ctx'] != 2048 or
            slots[0].get('is_processing') is not False):
        raise RuntimeError('Fresh model check must show one idle slot with n_ctx=2048')
    # Guard shutdown or a replaced keeper during the HTTP check invalidates it.
    if not readiness(store.root, background):
        raise RuntimeError('Background model readiness changed during the fresh slot check')
    return model['run_id']


def run_trial(store, config_path):
    cfg = read_json(config_path)
    source = Path(cfg['legacy_root']).expanduser().resolve()
    runtime = read_json(source / 'config/runtime.json')
    url = runtime.get('existing_vlm', {}).get('url', 'http://127.0.0.1:8080/v1')
    strategy, reader = cfg.get('strategy', 'hybrid'), cfg.get('reader', 'auto')
    if strategy not in ('fast', 'hybrid') or reader not in ('auto', 'general', 'legacy'):
        raise ValueError('Invalid configured reader or strategy')
    timeout = cfg.get('timeout', 240)
    if type(timeout) not in (int, float) or not 0 < timeout <= 240:
        raise ValueError('Configured inference timeout must be positive and at most 240 seconds')
    bindings = cfg.get('bindings')
    if bindings:
        # Validate before resetting a previous worker halt.
        binding_document = read_json(bindings)
        if not isinstance(binding_document, dict) or not isinstance(binding_document.get('bindings'), list):
            raise ValueError('Configured bindings must contain a bindings list')
    args = SimpleNamespace(enable_inference=True, allow_live=True, legacy_root=str(source),
                           strategy=strategy, reader=reader, bindings=bindings, limit=1,
                           timeout=timeout, watch=False, service_id='trial-' + uuid.uuid4().hex,
                           resume_configuration=False)
    with lock(store.root / 'worker.lock'):
        run_id = require_ready(store, url)
        eligible = [j for j in store.jobs(100000) if j['state'] == 'queued' and
                    j['mode'] in ('live', 'replay') and j['created'] <= time.time() - 5]
        if not eligible:
            raise RuntimeError('No eligible saved image is queued. Existing blocked/error jobs were not retried.')
        previous = store.get('worker_halt')
        interrupted = store.recover_interrupted()
        store.event('single_image_trial_reset', {'at': utcnow(), 'model_run_id': run_id,
                    'previous_halt': previous, 'interrupted_jobs_preserved_as_blocked': interrupted,
                    'failed_images_retried': False})
        store.set('worker_halt', None)
    print('ONE IMAGE TRIAL: processing at most one queued inspection. Failed images remain blocked.', flush=True)
    observed_store = TrialStore(store, args.service_id)
    work(observed_store, args)
    status = store.get('worker_status') or {}
    completed = None
    if len(observed_store.processing) == 1:
        job_id, attempt = observed_store.processing[0]
        candidate = store.job(job_id)
        response = candidate.get('result') if candidate else None
        if (candidate is not None and candidate.get('state') == 'done' and candidate.get('attempts') == attempt and
                isinstance(response, dict) and response.get('ok') is True and isinstance(response.get('result'), dict)):
            completed = candidate
    if (status.get('service_id') != args.service_id or status.get('state') != 'idle' or
            status.get('returned_this_session') != 1 or completed is None or
            store.get('worker_halt')):
        raise RuntimeError('Trial did not complete one result; inspect RESULTS.sh and DIAGNOSE_MODEL.sh')
    print('ONE IMAGE RETURNED. Check the value and marks; accuracy and Orbit delivery still need verification.', flush=True)
    print('The model remains available. Use RESULTS.sh for the stored result and publication status.', flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(Path(__file__).resolve().parents[1] / 'config/local.json'))
    parser.add_argument('--spool', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    args = parser.parse_args(argv)
    try:
        return run_trial(Store(args.spool), Path(args.config))
    except Exception as error:
        print('ONE IMAGE TRIAL STOPPED: ' + clean_error(error), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
