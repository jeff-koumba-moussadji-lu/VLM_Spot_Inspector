"""Replay existing images through the same durable queue; never import reference answers."""
import json
import time
from pathlib import Path
from .util import confined, read_json, sha

CAPTURE_FIELDS = ('element_id', 'action_name', 'timestamp', 'mission_id', 'alignment_status', 'channel')


def import_manifest(store, legacy_root, manifest, limit=36, interval=0):
    root = Path(legacy_root).resolve()
    captures = read_json(confined(root, manifest))['captures'][:limit]
    count = 0
    for capture in captures:
        path = confined(root, capture['image'])
        data = path.read_bytes()
        meta = {k: capture[k] for k in CAPTURE_FIELDS if k in capture}
        meta.update(provenance='saved_image_replay', original_capture_id=capture['capture_id'])
        # Include original timestamp and content hash: repeated imports deduplicate,
        # but two genuinely separate captures of equal pixels remain separate jobs.
        source_key = 'replay:' + str(root) + ':' + str(capture['capture_id']) + ':' + sha(data)
        ident, fresh = store.enqueue(source_key, data, meta, mode='replay')
        count += int(fresh)
        print(('QUEUED' if fresh else 'ALREADY SAVED'), meta.get('action_name', ident), flush=True)
        if interval:
            time.sleep(interval)
    print('Replay imported:', count, 'new images. No inference was triggered.', flush=True)
    return count


def draft_bindings(store, legacy_root, manifest):
    captures = read_json(confined(legacy_root, manifest))['captures']
    out = []
    observed = {(j['metadata'].get('action_name'), j['metadata'].get('channel'))
                for j in store.jobs(10000) if j['mode'] == 'live'}
    for action, channel in sorted(observed):
        elements = {c.get('element_id') for c in captures if c.get('action_name') == action}
        out.append({'action_name': action, 'channel': channel,
                    'element_id': next(iter(elements)) if len(elements) == 1 else '',
                    'approved': False, 'approved_by': '',
                    'review_note': 'Confirm instrument identity, camera view, ROI, scale and units before approval'})
    return {'bindings': out, 'note': 'Draft only. No expected readings are included.'}
