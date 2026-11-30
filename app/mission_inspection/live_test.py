"""LIVE_TEST: ask Spot for one inspection capture through the live reading service, no tablet needed.

It sends the robot the same data-acquisition request a saved inspection would send:
one Spot CAM PTZ photo (JPEG, 50 %, as your current inspections) plus the Network
Compute Bridge capture of spot-cam-ptz -> spot-gauge-ai-reader / gauge-reading. Then it
watches Spot's own status of that capture and reports:

* when Spot considered the photo ACQUIRED (an inspection set to complete after
  acquisition would let the robot walk on from this moment),
* when our service answered and what it answered (status, key results),
* when Spot had SAVED everything.

The robot account is asked for at the prompt and is not stored. Nothing is changed on
the robot except the captured data, which is stored like any inspection's. It does not
move the robot or the camera: point the PTZ at a display first.
"""
import getpass
import json
import time
from pathlib import Path

from .live_service import MODEL_NAME, SERVICE_NAME
from .util import atomic_json, clean_error, utcnow

DONE = ('STATUS_COMPLETE',)
FAILED = ('STATUS_DATA_ERROR', 'STATUS_TIMEDOUT', 'STATUS_INTERNAL_ERROR', 'STATUS_ACQUISITION_CANCELLED',
          'STATUS_CANCEL_ACQUISITION_FAILED', 'STATUS_REQUEST_ID_DOES_NOT_EXIST')


def build_request(image_service='spot-cam-image', source='ptz', quality=50):
    from bosdyn.api import data_acquisition_pb2 as daq, image_pb2
    request = daq.AcquisitionRequestList()
    photo = request.image_captures.add()
    photo.image_service = image_service
    photo.image_request.image_source_name = source
    photo.image_request.quality_percent = quality
    photo.image_request.image_format = image_pb2.Image.FORMAT_JPEG
    photo.image_request.pixel_format = image_pb2.Image.PIXEL_FORMAT_RGB_U8
    compute = request.network_compute_captures.add()
    inputs = compute.input_data_bridge.image_sources_and_services.add()
    inputs.image_service = image_service
    inputs.image_request.image_source_name = source
    inputs.image_request.quality_percent = quality
    inputs.image_request.image_format = image_pb2.Image.FORMAT_JPEG
    inputs.image_request.pixel_format = image_pb2.Image.PIXEL_FORMAT_RGB_U8
    compute.input_data_bridge.parameters.model_name = MODEL_NAME
    compute.server_config.service_name = SERVICE_NAME
    return request


def capabilities(info, image_service='spot-cam-image', source='ptz'):
    """What Spot's data acquisition offers: our photo source and our worker model."""
    caps = info.capabilities if hasattr(info, 'capabilities') else info
    photo = any(c.service_name == image_service and (source in c.image_source_names or
                                                     any(s.name == source for s in c.image_sources))
                for c in caps.image_sources)
    worker = any(c.server_config.service_name == SERVICE_NAME and
                 (MODEL_NAME in c.available_models or any(m.model_name == MODEL_NAME for m in c.models.data))
                 for c in caps.network_compute_sources)
    return {'photo_source': photo, 'live_service_model': worker}


def watch(client, request_id, clock=time.monotonic, sleep=time.sleep, timeout=660, poll=0.5):
    """Spot's status of one capture over time: when it left ACQUIRING, when it finished."""
    from bosdyn.api import data_acquisition_pb2 as daq
    names = daq.GetStatusResponse.Status.Name
    started = clock()
    acquired = finished = None
    last = None
    errors = []
    while clock() - started < timeout:
        response = client.get_status(request_id, timeout=10)
        status = names(response.status)
        if status != 'STATUS_ACQUIRING' and acquired is None:
            acquired = clock() - started
        if status != last:
            print('  %6.1f s  %s' % (clock() - started, status), flush=True)
            last = status
        if status in DONE or status in FAILED:
            finished = clock() - started
            errors = ([e.error_message for e in response.data_errors] +
                      ['%s: %s' % (e.service_name, e.error) for e in response.service_errors] +
                      ['%s: %s %s' % (e.service_name, daq.NetworkComputeError.ErrorCode.Name(e.error), e.message)
                       for e in response.network_compute_errors])
            return {'final_status': status, 'acquired_after_s': acquired, 'finished_after_s': finished,
                    'errors': errors}
        sleep(poll)
    return {'final_status': 'NO FINAL STATUS within %d s' % timeout, 'acquired_after_s': acquired,
            'finished_after_s': None, 'errors': errors}


def our_answer(store, since):
    """The live service's own record of the request that arrived after `since` (epoch seconds)."""
    live = store.get('live_status') or {}
    if not isinstance(live.get('last_request_at'), (int, float)) or live['last_request_at'] < since - 2:
        return None
    answer = {'status': live.get('last_status'), 'service_seconds': live.get('last_seconds'),
              'arrived_after_s': round(live['last_request_at'] - since, 1), 'error': live.get('last_error'),
              'key_results': []}
    job = store.job(live['last_job']) if live.get('last_job') else None
    if job and isinstance((job.get('result') or {}).get('result'), dict):
        from .key_results import from_result
        answer['key_results'] = from_result(job['result']['result'])
        answer['job'] = job['id']
    return answer


def verdict(timeline, answer):
    acquired, finished = timeline.get('acquired_after_s'), timeline.get('finished_after_s')
    if answer is None:
        return ('Our service received no request. Spot did not call it: check the Live line in STATUS.sh '
                'and the errors above.')
    answered = (answer['arrived_after_s'] or 0) + (answer['service_seconds'] or 0)
    if acquired is None:
        return 'Spot never reported the photo as acquired; see the final status and errors.'
    if acquired + 3 < answered:
        return ('Spot marked the photo ACQUIRED after %.0f s, before our reading finished (%.0f s). An inspection '
                'that completes after acquisition can let the robot walk on while the reading is made.'
                % (acquired, answered))
    return ('Spot marked the photo ACQUIRED only after our reading finished (%.0f s vs %.0f s): the reading is '
            'part of acquisition, so a mission inspection with it would make the robot wait for it.'
            % (acquired, answered))


def run(store, args, input_fn=input, password_fn=getpass.getpass):
    import bosdyn.client
    from bosdyn.client.data_acquisition import DataAcquisitionClient
    username = args.username or input_fn('Spot robot username (e.g. spotadmin): ').strip()
    password = password_fn('Spot robot password for %s (not stored): ' % username)
    sdk = bosdyn.client.create_standard_sdk('spot-gauge-ai-live-test')
    robot = sdk.create_robot(args.robot)
    robot.authenticate(username, password, timeout=15)
    del password
    robot.time_sync.wait_for_sync(timeout_sec=15)
    client = robot.ensure_client(DataAcquisitionClient.default_service_name)
    offered = capabilities(client.get_service_info(timeout=15))
    print('Spot offers the PTZ photo: %s | Spot offers our live service model: %s'
          % ('yes' if offered['photo_source'] else 'NO', 'yes' if offered['live_service_model'] else 'NO'), flush=True)
    if not offered['live_service_model']:
        print('Spot does not list spot-gauge-ai-reader/gauge-reading. Run STATUS.sh: the Live line must say registered.')
    request = build_request(quality=int(args.quality))
    stamp = time.strftime('%Y-%m-%dT%H%M%SZ', time.gmtime())
    group = 'Gauge AI live test %s' % stamp
    full = client.make_acquire_data_request(request, 'Gauge AI live test', group, min_timeout=float(args.timeout))
    sent_at = time.time()
    print('Capture sent at %s (group "%s"). Spot status:' % (utcnow(), group), flush=True)
    sent = client.acquire_data_from_request(full, timeout=30)
    # This SDK call returns the whole AcquireDataResponse (acquire_data returns only the id).
    request_id = sent.request_id if hasattr(sent, 'request_id') else int(sent)
    timeline = watch(client, request_id, timeout=float(args.timeout) + 60)
    deadline = time.time() + 30
    answer = our_answer(store, sent_at)
    while answer is not None and answer.get('status') is None and time.time() < deadline:
        time.sleep(1)
        answer = our_answer(store, sent_at)
    report = {'schema': 'project-gauge-ai/live-test/1', 'at': utcnow(), 'robot': args.robot, 'group_name': group,
              'offered': offered, 'spot': timeline, 'our_service': answer, 'verdict': verdict(timeline, answer)}
    print('')
    print('Spot: photo acquired after %s s, everything %s after %s s'
          % (_s(timeline['acquired_after_s']), timeline['final_status'], _s(timeline['finished_after_s'])))
    for error in timeline['errors']:
        print('  error: %s' % str(error)[:200])
    if answer:
        print('Our service: request arrived after %s s, answered %s in %s s'
              % (_s(answer['arrived_after_s']), answer['status'], _s(answer['service_seconds'])))
        for item in answer['key_results']:
            print('  key result: %s = %s %s' % (item['name'], item['value'], item['units']))
        if answer.get('error'):
            print('  service note: %s' % answer['error'])
    print('')
    print('VERDICT: ' + report['verdict'])
    folder = Path(store.root) / 'live-tests'
    folder.mkdir(exist_ok=True)
    atomic_json(folder / (stamp + '.json'), report)
    print('Report saved on the Core I/O: %s' % (folder / (stamp + '.json')))
    return report


def _s(value):
    return '%.1f' % value if isinstance(value, (int, float)) else '?'


def main(store, args):
    try:
        run(store, args)
    except KeyboardInterrupt:
        print('\nStopped.')
        return 1
    except Exception as error:
        print('LIVE TEST could not run: %s' % clean_error(error))
        return 2
    return 0
