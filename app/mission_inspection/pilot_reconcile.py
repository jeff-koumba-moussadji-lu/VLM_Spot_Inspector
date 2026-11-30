"""Reconcile a saved halt against the current owned, idle model; never retry errors."""
import argparse
import os
import tempfile
from pathlib import Path

from .pilot import configuration
from .single_image_trial import require_ready, run_trial
from .store import Store
from .util import atomic_json, clean_error, lock, utcnow


def reconcile(store, config_path):
    if not store.get('worker_halt'):
        print('No saved worker halt. Live mission inference remains unqualified.', flush=True)
        return
    cfg = configuration(config_path)
    with lock(store.root / 'worker.lock'):
        previous = store.get('worker_halt')
        if not previous:
            return
        with store.connection() as db:
            queued = db.execute("SELECT id FROM jobs WHERE state='queued' AND mode IN ('live','replay') LIMIT 1").fetchone()
        if queued is None:
            # No sample is available to qualify inference. Current identity and
            # fresh idle HTTP checks still prove that another request is not in
            # progress before arming collection for the next unchanged mission.
            run_id = require_ready(store, cfg['model_url'])
            interrupted = store.recover_interrupted()
            store.event('pilot_empty_queue_reconciled', {
                'at': utcnow(), 'model_run_id': run_id, 'previous_halt': previous,
                'interrupted_jobs_preserved_as_blocked': interrupted,
                'failed_images_retried': False, 'image_inference_qualified': False})
            store.set('worker_halt', None)
            print('Saved halt reconciled against the current owned, idle model. Failed images remain blocked.', flush=True)
            print('No queued image was available: image inference, accuracy and latency remain unqualified.', flush=True)
            return
    # Use the pilot's actual reader settings without overwriting the user's config.
    with tempfile.TemporaryDirectory(prefix='pilot-trial-', dir=str(store.root)) as directory:
        path = Path(directory) / 'local.json'
        atomic_json(path, cfg)
        run_trial(store, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(Path(__file__).resolve().parents[1] / 'config/local.json'))
    parser.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
    args = parser.parse_args(argv)
    try:
        reconcile(Store(args.data), args.config)
        return 0
    except Exception as error:
        print('RECONCILIATION STOPPED: ' + clean_error(error), flush=True)
        print('Failed images were not retried. Inspect RESULTS.sh and DIAGNOSE_MODEL.sh.', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
