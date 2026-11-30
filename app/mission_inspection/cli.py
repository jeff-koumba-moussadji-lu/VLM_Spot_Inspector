import argparse
import json
import math
import os
import signal
import statistics
import sys
import time
import zipfile
from pathlib import Path
from .store import Store
from .util import atomic_json, clean_error, confined, lock, memory, read_json, utcnow


def summary(store):
    out = store.summary()
    times, statuses = [], {}
    jobs = store.jobs(100000)
    for j in jobs:
        answer = j['result'] or {}
        result = answer.get('result') or {}
        if j['state'] == 'done' and j['mode'] != 'fixture' and answer.get('worker_wall_seconds') is not None:
            times.append(answer['worker_wall_seconds'])
        if result.get('status'):
            statuses[result['status']] = statuses.get(result['status'], 0) + 1
    out['returned_result_statuses'] = statuses
    out['worker_timings_returned_only'] = {'n': len(times), 'mean_seconds': statistics.mean(times) if times else None,
        'median_seconds': statistics.median(times) if times else None,
        'p95_nearest_rank_seconds': sorted(times)[math.ceil(.95 * len(times))-1] if times else None,
        'definition': 'Worker wall time includes per-image subprocess/OCR setup; excludes queue wait and failed attempts'}
    out['halt'] = store.get('worker_halt')
    return out


def export(store, destination, include_images=False):
    destination = Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError('Export already exists; choose a new path')
    with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('summary.json', json.dumps(summary(store), indent=2, allow_nan=False))
        jobs = store.jobs(100000)
        z.writestr('jobs.json', json.dumps(jobs, indent=2, allow_nan=False))
        z.writestr('README.txt', 'Diagnostic export at %s. Contains private inspection data.\n'
                   'Credentials, environment, installed config and model files are not collected.\n'
                   'May be partial if exported during active capture/processing.\n' % utcnow())
        for j in jobs:
            if include_images:
                p = confined(store.root, j['image_path'])
                z.write(p, j['image_path'])
                marked = ((j.get('result') or {}).get('result') or {}).get('marked_image_path')
                if marked:
                    marked_path = confined(store.root, marked)
                    if marked_path.is_file():
                        z.write(marked_path, marked)
            attempt_root = store.root / 'attempts' / j['id']
            for attempt in sorted(attempt_root.glob('*')):
                for name in ('failure.json', 'response.json', 'worker_response.json', 'provenance.json', 'telemetry.jsonl', 'child.log'):
                    p = attempt / name
                    if p.is_file() and not p.is_symlink():
                        z.write(p, str(p.relative_to(store.root)))
    print('Export:', destination)


def parser():
    p = argparse.ArgumentParser(description='Autowalk AI sidecar: existing captures, local inference, associated results')
    p.add_argument('--data', default=os.environ.get('MISSION_SPOOL', str(Path.home()/'autowalk-ai-data')))
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('status')
    sub.add_parser('check-sdk')
    a = sub.add_parser('serve'); a.add_argument('--port', type=int, default=18783)
    a.add_argument('--bind', default='127.0.0.1')
    for name in ('tls-cert', 'tls-key', 'auth-file', 'public-hostname', 'orbit-origin'):
        a.add_argument('--' + name)
    from .operations import DEFAULT_CONFIG
    for name in ('configure', 'check', 'start', 'draft-live-bindings'):
        a = sub.add_parser(name); a.add_argument('--config', default=str(DEFAULT_CONFIG))
        if name in ('check', 'start'):
            a.add_argument('--reader', choices=['legacy', 'general', 'auto', 'gauge'],
                           help='gauge reads analog gauges on the CPU without a model; auto uses commissioned '
                                'bindings where present, otherwise reads visible fields with the model')
        if name == 'start':
            a.add_argument('--capture-only', action='store_true')
            a.add_argument('--robot-user', help='Spot robot account for this invocation')
            a.add_argument('--publish-results', action='store_true',
                           help='Publish associated results to the original robot DAQ action')
        if name == 'draft-live-bindings': a.add_argument('--output', required=True)
    a = sub.add_parser('orbit-collect')
    a.add_argument('--orbit-config', required=True)
    a.add_argument('--start-now', action='store_true'); a.add_argument('--since')
    a.add_argument('--interval', type=float, default=5); a.add_argument('--once', action='store_true')
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    a = sub.add_parser('orbit-monitor')
    a.add_argument('--orbit-config', required=True)
    a.add_argument('--config-fingerprint', help=argparse.SUPPRESS)
    a.add_argument('--watch', action='store_true')
    a.add_argument('--interval', type=float, default=30)
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    a = sub.add_parser('publish-daq')
    a.add_argument('--expected-robot-serial', help=argparse.SUPPRESS)
    a.add_argument('--robot', default='192.168.50.3'); a.add_argument('--username')
    a.add_argument('--watch', action='store_true'); a.add_argument('--credential-fd', type=int, help=argparse.SUPPRESS)
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    a = sub.add_parser('live-test')
    a.add_argument('--robot', default='192.168.50.3'); a.add_argument('--username')
    a.add_argument('--quality', type=int, default=50); a.add_argument('--timeout', type=float, default=600)
    a = sub.add_parser('live-service')
    a.add_argument('--robot', default='192.168.50.3'); a.add_argument('--port', type=int, default=21600)
    a.add_argument('--credential-fd', type=int, help=argparse.SUPPRESS)
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    sub.add_parser('stop')
    a = sub.add_parser('import-manifest')
    a.add_argument('--legacy-root', default='/data/home/spot/coreio-standalone-v2')
    a.add_argument('--manifest', default='data/demo/manifest.json')
    a.add_argument('--limit', type=int, default=36)
    a.add_argument('--interval', type=float, default=0)
    a = sub.add_parser('collect')
    a.add_argument('--expected-robot-serial', help=argparse.SUPPRESS)
    a.add_argument('--discover-daq-files', action='store_true',
                   help='Discover bounded original image files stored as DAQ data/large-data')
    a.add_argument('--robot', default='192.168.50.3')
    a.add_argument('--username')
    a.add_argument('--epoch', required=True, help='Operator-selected stable store epoch; change after confirmed ID reset')
    a.add_argument('--group', help='Optional exact DAQ group name; not an Orbit mission UUID')
    g = a.add_mutually_exclusive_group(); g.add_argument('--start-now', action='store_true'); g.add_argument('--after-id', type=int)
    a.add_argument('--interval', type=float, default=5)
    a.add_argument('--once', action='store_true')
    a.add_argument('--credential-fd', type=int, help=argparse.SUPPRESS)
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    a = sub.add_parser('worker')
    a.add_argument('--model-state-root', help=argparse.SUPPRESS)
    a.add_argument('--expected-model-run', help=argparse.SUPPRESS)
    a.add_argument('--enable-inference', action='store_true')
    a.add_argument('--allow-live', action='store_true', help='Supervised test only; no robot safety certification')
    a.add_argument('--legacy-root', default='/data/home/spot/coreio-standalone-v2')
    a.add_argument('--strategy', choices=['fast', 'hybrid'], default='fast')
    a.add_argument('--reader', choices=['legacy', 'general', 'auto', 'gauge'], default='legacy')
    a.add_argument('--gauges', help='Commissioned gauge registry (gauge reader)')
    a.add_argument('--vlm-assist', action='store_true',
                   help='Gauge reader: consult the local model, only when it is already up and idle, '
                        'for images the geometry reader did not accept')
    a.add_argument('--resume-configuration', action='store_true',
                   help='Requeue only new-format blocks proven to precede any inference request')
    a.add_argument('--bindings')
    a.add_argument('--limit', type=int, default=36)
    a.add_argument('--timeout', type=float, default=240)
    a.add_argument('--watch', action='store_true')
    a.add_argument('--service-id', help=argparse.SUPPRESS)
    a = sub.add_parser('draft-bindings')
    a.add_argument('--legacy-root', default='/data/home/spot/coreio-standalone-v2')
    a.add_argument('--manifest', default='data/demo/manifest.json')
    a.add_argument('--output', required=True)
    a = sub.add_parser('recover')
    a.add_argument('--ack-server-idle', action='store_true', required=True)
    a.add_argument('--url', default='http://127.0.0.1:8080/v1')
    a.add_argument('--fast-only', action='store_true', help='Use only when the interrupted worker never used a VLM')
    a.add_argument('--retry-job', help='One specific error/blocked job ID. Other jobs are not resubmitted.')
    a = sub.add_parser('export'); a.add_argument('--output', required=True); a.add_argument('--include-images', action='store_true')
    a = sub.add_parser('demo'); a.add_argument('--count', type=int, default=6); a.add_argument('--interval', type=float, default=.25)
    a = sub.add_parser('start-capture')
    a.add_argument('--robot', default='192.168.50.3')
    a.add_argument('--username')
    a.add_argument('--epoch', required=True)
    a.add_argument('--group')
    a.add_argument('--interval', type=float, default=5)
    g = a.add_mutually_exclusive_group()
    g.add_argument('--start-now', action='store_true')
    g.add_argument('--after-id', type=int)
    a = sub.add_parser('start-worker')
    a.add_argument('--enable-inference', action='store_true', required=True)
    a.add_argument('--allow-live', action='store_true')
    a.add_argument('--strategy', choices=['fast','hybrid'], default='fast')
    a.add_argument('--reader', choices=['legacy', 'general', 'auto'], default='legacy')
    a.add_argument('--legacy-root', default='/data/home/spot/coreio-standalone-v2')
    a.add_argument('--bindings')
    a.add_argument('--limit', type=int, default=36)
    a = sub.add_parser('stop-service'); a.add_argument('name',choices=['collector','worker','publisher','orbit-monitor','live'])
    sub.add_parser('service-status')
    a = sub.add_parser('service-session')
    a.add_argument('--config', default=str(DEFAULT_CONFIG)); a.add_argument('--credential-fd', type=int, required=True)
    return p


def run(args):
    os.umask(0o077)
    if hasattr(args, 'limit') and not 1 <= args.limit <= 10000:
        raise ValueError('limit must be 1..10000')
    if hasattr(args, 'timeout') and not 10 <= args.timeout <= 600:
        raise ValueError('timeout must be 10..600 seconds')
    if args.command == 'check-sdk':
        import importlib.metadata
        try:
            from bosdyn.api import data_acquisition_store_pb2 as pb
            from bosdyn.client.data_acquisition_store import DataAcquisitionStoreClient as C
        except ImportError as error:
            raise RuntimeError('Spot SDK unavailable in %s. Offline tests/replay/dashboard do not need it. '
                               'Run INSTALL_BUNDLED_SDK.sh for the included Core I/O Python 3.8 ARM64 dependencies.' % sys.executable) from error
        print('Python:', sys.executable)
        print('bosdyn-client:', importlib.metadata.version('bosdyn-client'))
        print('Query fields:', ', '.join(pb.QueryParameters.DESCRIPTOR.fields_by_name))
        for method in ('query_stored_captures', 'query_max_capture_id'):
            print(method, hasattr(C, method))
        return
    store = Store(args.data)
    if args.command == 'configure':
        from .operations import configure
        configure(args.config)
    elif args.command in ('check', 'start', 'draft-live-bindings'):
        from .operations import doctor, start, draft_live_bindings
        cfg = read_json(args.config)
        if getattr(args, 'reader', None):
            cfg['reader'] = args.reader
        if getattr(args, 'publish_results', False):
            if cfg['source'] != 'daq':
                raise ValueError('Associated robot publication requires the original DAQ capture source')
            cfg['publish_daq'] = True
        if args.command == 'check': doctor(store, cfg)
        elif args.command == 'start': start(store, cfg, args.capture_only, args.robot_user)
        else: draft_live_bindings(store, cfg, args.output)
    elif args.command == 'orbit-collect':
        from .orbit import collect
        collect(store, args)
    elif args.command == 'publish-daq':
        from .operations import publish_watch
        publish_watch(store, args)
    elif args.command == 'live-test':
        from .live_test import main as live_test
        return live_test(store, args)
    elif args.command == 'live-service':
        from .live_service import serve
        serve(store, args)
    elif args.command == 'orbit-monitor':
        from .orbit_monitor import watch
        watch(store, args)
    elif args.command == 'stop':
        from .services import stop
        for name in ('live', 'worker', 'publisher', 'collector', 'orbit-monitor'): stop(store, name)
    elif args.command == 'start-capture':
        from .services import start_capture
        start_capture(store, args)
    elif args.command == 'start-worker':
        from .services import launch
        command=['worker','--enable-inference','--watch','--strategy',args.strategy,
                 '--reader',args.reader,'--legacy-root',args.legacy_root,'--limit',str(args.limit)]
        if args.allow_live:
            if not args.bindings and args.reader == 'legacy':
                raise ValueError('A reviewed bindings file is required for live worker mode')
            command += ['--allow-live']
            if args.bindings:
                command += ['--bindings',str(Path(args.bindings).resolve())]
        launch(store,'worker',command)
    elif args.command == 'stop-service':
        from .services import stop
        stop(store,args.name)
    elif args.command == 'service-session':
        from .service import session
        reason = session(store, read_json(args.config), args.credential_fd)
        if reason != 'stopped':
            raise SystemExit(3)
    elif args.command == 'service-status':
        from .services import status
        print(json.dumps(status(store),indent=2))
    elif args.command == 'status':
        print(json.dumps(summary(store), indent=2))
    elif args.command == 'serve':
        from .dashboard import serve
        serve(store, args.port, bind=args.bind, tls_cert=args.tls_cert, tls_key=args.tls_key,
              auth_file=args.auth_file, public_hostname=args.public_hostname, orbit_origin=args.orbit_origin)
    elif args.command == 'import-manifest':
        from .replay import import_manifest
        import_manifest(store, args.legacy_root, args.manifest, args.limit, args.interval)
    elif args.command == 'collect':
        from .collector import collect
        collect(store, args)
    elif args.command == 'worker':
        from .worker import work
        work(store, args)
    elif args.command == 'draft-bindings':
        from .replay import draft_bindings
        if Path(args.output).exists():
            raise FileExistsError('Bindings output already exists; refusing to overwrite')
        atomic_json(args.output, draft_bindings(store, args.legacy_root, args.manifest))
        print('Draft only:', args.output)
    elif args.command == 'recover':
        from .worker import model_idle
        with lock(store.root / 'worker.lock'):
            if not args.fast_only:
                model_idle(args.url)
            store.recover_interrupted()
            store.event('manual_circuit_reset', {'at': utcnow(), 'previous_halt': store.get('worker_halt'),
                                                'fast_only': args.fast_only})
            if args.retry_job:
                store.retry(args.retry_job)
            store.set('worker_halt', None)
        print('Circuit reset. No worker started; no other failed images requeued.')
    elif args.command == 'export':
        export(store, args.output, args.include_images)
    elif args.command == 'demo':
        if not 1 <= args.count <= 36:
            raise ValueError('Demo count must be 1..36')
        fixture = (Path(__file__).parents[1] / 'examples/transport_fixture.png').read_bytes()
        for i in range(args.count):
            job, _ = store.enqueue('fixture-%d' % i, fixture,
                {'action_name': 'TRANSPORT TEST %02d — not a gauge reading' % (i+1),
                 'timestamp': utcnow(), 'provenance': 'synthetic_transport_fixture'}, 'fixture')
            print('Fixture queued:', job, flush=True)
            time.sleep(max(0, args.interval))
        print('Fixture mode makes no measurement or timing claim; these jobs are never sent to the real reader.')


def main(argv=None):
    def terminate(signum, frame):
        raise KeyboardInterrupt('Requested process shutdown')
    if __import__('threading').current_thread() is __import__('threading').main_thread():
        signal.signal(signal.SIGTERM, terminate)
    try:
        run(parser().parse_args(argv))
        return 0
    except KeyboardInterrupt:
        print('\nStopped this test process. No robot or model service was stopped.', file=sys.stderr)
        return 130
    except Exception as error:
        print('STOP:', clean_error(error), file=sys.stderr)
        return 1
