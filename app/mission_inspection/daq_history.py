"""Preview and recover selected native Spot DAQ captures, independently of live cursors."""
import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path

from .collector import connect, decode_record, scalar_max
from .operations import DEFAULT_CONFIG
from .store import Store
from .util import clean_error, encode, image_extension, lock, read_json, sha

MIB = 1024 ** 2
MAX_IMAGE = 24 * MIB
MAX_IDS = 4000
DERIVED = 'project-gauge-ai/'


class UnrecoverableCapture(RuntimeError):
    """One shortlisted ID has expired or cannot be decoded; other IDs can be recovered safely."""


def stamp(ts):
    return (ts.seconds, ts.nanos)


def instant(value):
    try:
        t = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if t.utcoffset() is None:
            raise ValueError()
        return t.timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError('Use ISO date and time with offset, e.g. 2026-11-04T20:00:00Z')


def utc(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat()


class BoundedDAQ:
    """Use the SDK's authenticated channel. Its ordinary helper joins all chunks before parsing."""
    def __init__(self, client):
        from bosdyn.api.data_acquisition_store_service_pb2_grpc import DataAcquisitionStoreServiceStub
        self.stub = DataAcquisitionStoreServiceStub(client.channel)
        self.client = client
        self.remaining = 256 * MIB
        self.calls = 0
        self.records = 0

    def page(self, query):
        from bosdyn.api import data_acquisition_store_pb2 as pb
        from bosdyn.client.common import common_header_errors
        self.calls += 1
        if self.calls > 512 or self.remaining <= 0:
            raise RuntimeError('DAQ query budget exhausted; no unprocessed capture was acknowledged.')
        req = pb.QueryStoredCapturesRequest(query=query)
        for p in self.client.request_processors:
            p.mutate(req)
        stream = self.stub.QueryStoredCaptures(req, timeout=30)
        parts, n, expected = [], 0, None
        allowance = min(self.remaining, 48 * MIB)
        try:
            for chunk in stream:
                if expected is None:
                    expected = chunk.total_size
                elif expected != chunk.total_size:
                    raise RuntimeError('DAQ returned inconsistent chunk sizes; response discarded.')
                n += len(chunk.data)
                if max(n, chunk.total_size) > allowance or len(parts) >= 65536:
                    raise RuntimeError('DAQ response exceeds the byte limit; no offending capture was acknowledged. '
                                       'Narrow the query or retrieve this image from Orbit.')
                parts.append(chunk.data)
        finally:
            stream.cancel()
        if expected and n != expected:
            raise RuntimeError('DAQ response was truncated; response discarded.')
        self.remaining -= n
        response = pb.QueryStoredCapturesResponse.FromString(b''.join(parts))
        self.records += len(response.results)
        if self.records > MAX_IDS * 4:
            raise RuntimeError('DAQ record budget exceeded. Narrow the query.')
        for p in self.client.response_processors:
            p.mutate(response)
        error = common_header_errors(response)
        if error:
            raise error
        return response


class History:
    def __init__(self, page, factory, conv, lower, upper, maximum):
        self.page, self.factory, self.conv = page, factory, conv
        self.lo = conv.robot_timestamp_from_local_secs(lower)
        self.hi = conv.robot_timestamp_from_local_secs(upper)
        self.maximum, self.inclusive = maximum, None

    def query(self, begin=0, ids_only=True):
        q = self.factory(captures_from_id=begin, only_include_identifiers=ids_only,
                         include_images=True, include_data=True, include_large=True,
                         order_descending=False)
        q.time_range.from_timestamp.CopyFrom(self.lo)
        q.time_range.to_timestamp.CopyFrom(self.hi)
        return q

    def inventory(self):
        found, after, seen_count = [], 0, 0
        while after < self.maximum:
            q = self.query(after + int(self.inclusive is True))
            rows = self.page(q).results
            ids = [int(r.data_id.id) for r in rows]
            if not ids:
                break
            if ids != sorted(ids) or ids[0] <= 0 or (after and ids[0] < q.captures_from_id):
                raise RuntimeError('DAQ returned unordered IDs or ignored the capture-ID filter.')
            if after and self.inclusive is None:
                # Test a known, previously returned ID rather than guessing >= versus >.
                self.inclusive = ids[0] == after
            advanced = False
            for r in rows:
                i = int(r.data_id.id)
                if i > self.maximum:
                    return found
                if i <= after:
                    if i == after and self.inclusive is not False:
                        continue
                    raise RuntimeError('DAQ returned a duplicate or an unrequested ID.')
                after, advanced = i, True
                seen_count += 1
                if seen_count > MAX_IDS:
                    raise RuntimeError('More than %s candidate records. Narrow --since/--until.' % MAX_IDS)
                a = r.data_id.action_id
                if not a.HasField('timestamp') or not stamp(self.lo) <= stamp(a.timestamp) <= stamp(self.hi):
                    raise RuntimeError('DAQ returned an ID outside the requested timestamp range.')
                if not r.data_id.channel.startswith(DERIVED):
                    found.append(r.data_id)
            if not advanced and self.inclusive is not True:
                raise RuntimeError('DAQ history pagination stopped making progress.')
        return found

    def fetch(self, ident):
        # Anchor at target-1 when semantics are not known, so either convention finds the target.
        i = int(ident.id)
        for begin in ([i] if self.inclusive is True else [i - 1, i]):
            q = self.query(begin, ids_only=False)
            q.action_ids.add().CopyFrom(ident.action_id)
            q.channels.append(ident.channel)
            # The action filter includes the exact timestamp; keep window endpoints unchanged.
            rows = self.page(q).results
            candidates = [r for r in rows if r.data_id.id == i]
            if any(r.data_id != ident for r in candidates):
                raise RuntimeError('DAQ identity changed during recovery; verify the robot and epoch.')
            if candidates:
                return payload(candidates, self.conv)
            if not any(r.data_id.id == i-1 for r in rows):
                break
        raise UnrecoverableCapture('Capture %d is no longer returned (expired, changed or unavailable).' % i)


def payload(rows, conv):
    r, ident = rows[0], rows[0].data_id
    kind = r.WhichOneof('result')
    if kind == 'image' and len(rows) == 1:
        _, _, data, meta = decode_record(r, conv)
    elif kind in ('data', 'large_data') and all(x.WhichOneof('result') == kind for x in rows):
        ext = getattr(r, kind).file_extension.lstrip('.').lower()
        if ext and ext not in ('jpg', 'jpeg', 'png'):
            return None, 'non-image DAQ file'
        if kind == 'data' and len(rows) == 1:
            data = bytes(r.data.data)
        elif kind == 'large_data':
            parts, offset = [], 0
            chunks = sorted((x.large_data for x in rows), key=lambda x: x.offset)
            total = chunks[0].chunk.total_size
            for x in chunks:
                if x.offset != offset or x.chunk.total_size != total or total > MAX_IMAGE:
                    raise UnrecoverableCapture('Unexpected large-image chunk offsets or size.')
                parts.append(x.chunk.data)
                offset += len(parts[-1])
            if total != offset or offset > MAX_IMAGE:
                raise UnrecoverableCapture('Incomplete or oversized native large image.')
            data = b''.join(parts)
        else:
            raise UnrecoverableCapture('Duplicate payloads for a DAQ image file.')
        from google.protobuf.json_format import MessageToDict
        a = ident.action_id
        meta = dict(data_id=MessageToDict(ident, preserving_proto_field_name=True),
                    action_name=a.action_name, group_name=a.group_name, channel=ident.channel,
                    data_name=ident.data_name, robot_capture_id=int(ident.id), provenance='live_daq_store',
                    mission_id=None, alignment_status='NOT_REPORTED',
                    timestamp_clock='local_utc' if conv else 'robot_unsynchronized',
                    robot_timestamp=a.timestamp.ToJsonString(), file_extension=ext, daq_payload_type=kind,
                    timestamp=utc(conv.local_seconds_from_robot_timestamp(a.timestamp)) if conv else a.timestamp.ToJsonString())
        if ext and image_extension(data) != ('.png' if ext == 'png' else '.jpg'):
            raise UnrecoverableCapture('DAQ file extension disagrees with the image bytes.')
    elif kind in ('image', 'data', 'large_data'):
        raise UnrecoverableCapture('Unexpected duplicate/mixed capture payloads.')
    else:
        return None, 'non-image DAQ record'
    if image_extension(data) == '.bin':
        return None, 'image is not a JPEG or PNG'
    return data, meta


def actions(items):
    groups = {}
    for ident in items:
        a = ident.action_id
        groups.setdefault(a.group_name, {}).setdefault((stamp(a.timestamp), a.action_name), []).append(ident)
    return {g: sorted(rows.items()) for g, rows in groups.items()}


def select_rows(rows, selection):
    selection = selection.strip()
    if selection.lower() == 'all':
        return [x for _, ids in rows for x in ids]
    m = re.fullmatch(r'([1-9]\d*)(?:-([1-9]\d*))?', selection)
    if not m:
        raise ValueError('Select a single number, inclusive range like 2-4, or all.')
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    if not 1 <= lo <= hi <= len(rows):
        raise ValueError('Action selection is outside the preview.')
    return [x for _, ids in rows[lo-1:hi] for x in ids]


def import_rows(history, store, serial, epoch, items):
    # START.sh collects with no group filter; use exactly that namespace, not the selected group.
    ns = 'spot:' + serial + ':' + epoch + ':' + sha(encode({'group': None}).encode())[:12]
    counts = {'new': 0, 'already_present': 0, 'non_image': 0, 'missing_or_invalid': 0, 'unattempted': 0}
    with lock(store.root / 'worker.lock'), lock(store.root / 'publisher.lock'):
        for n, ident in enumerate(items):
            try:
                data, meta = history.fetch(ident)
                if data is None:
                    counts['non_image'] += 1
                    print('Skipped #%d: %s' % (ident.id, meta))
                else:
                    _, new = store.enqueue(ns + ':' + str(ident.id), data, meta, mode='live')
                    if meta.get('daq_payload_type') in ('data', 'large_data'):
                        from .daq_files import remember_channel
                        remember_channel(store, serial, epoch, ident.channel, history.maximum)
                    counts['new' if new else 'already_present'] += 1
                    print('%s #%d %s' % ('Saved' if new else 'Already present', ident.id, repr(ident.channel)))
            except UnrecoverableCapture as exc:
                counts['missing_or_invalid'] += 1
                print('Could not recover #%d: %s' % (ident.id, clean_error(exc)), file=sys.stderr)
            except Exception as exc:
                counts['missing_or_invalid'] += 1
                counts['unattempted'] = len(items) - n - 1
                print('Could not recover #%d: %s' % (ident.id, clean_error(exc)), file=sys.stderr)
                # Stop on the first fault to avoid additional load or retrying failed credentials.
                print('Stopped; remaining selected IDs unattempted: %s' %
                      [x.id for x in items[n+1:]], file=sys.stderr)
                break
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--list', action='store_true', help='list candidate DAQ action IDs; never download')
    parser.add_argument('--hours', type=float, default=24, help='look back this many hours from end (default 24)')
    parser.add_argument('--since', type=instant, help='explicit inclusive start, ISO time with offset')
    parser.add_argument('--until', type=instant, help='explicit end, ISO time with offset (default now)')
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    os.umask(0o077)
    robot = None
    try:
        upper = time.time() if args.until is None else args.until
        lower = upper - 3600 * args.hours if args.since is None else args.since
        if not 0 < upper - lower <= 7 * 86400:
            raise ValueError('Choose a nonempty window of up to seven days.')
        print('Searching DAQ window (UTC): %s to %s' % (utc(lower), utc(upper)))
        if not args.config.is_file():
            raise ValueError('No %s. Run SETUP.sh or pass --config with your existing DAQ configuration.' % args.config)
        cfg = read_json(args.config)
        if cfg.get('source') != 'daq' or not cfg.get('robot') or not cfg.get('epoch'):
            raise ValueError('Use the live collector DAQ configuration containing robot and epoch.')
        robot, client, factory, serial = connect(cfg['robot'], cfg.get('username'))
        if not serial:
            raise RuntimeError('Robot serial missing; cannot safely identify captures.')
        try:
            robot.time_sync.wait_for_sync(timeout_sec=12)
            conv = robot.time_sync.endpoint.get_robot_time_converter()
        except Exception as exc:
            raise RuntimeError('Cannot map UTC to the Spot clock. Check robot time sync and retry.') from exc
        maximum = scalar_max(client.query_max_capture_id(timeout=15))
        h = History(BoundedDAQ(client).page, factory, conv, lower, upper, maximum)
        groups = actions(h.inventory())
        if not groups:
            print('No retained image/data candidates in this window. Verify times and robot; a copy may '
                  'still exist in Orbit even if Spot has expired it.')
            return 1
        names = sorted(groups)
        print('Robot %s. DAQ groups and candidate records (includes non-image files). Compare action names '
              'and UTC times to Orbit; a DAQ group is not an Orbit run ID. Identical group/action/timestamp '
              'records cannot be separated into runs automatically.' % serial)
        for n, group in enumerate(names, 1):
            print('Group %d: %r' % (n, group))
            for a, ((_, name), ids) in enumerate(groups[group], 1):
                print('  %d. %s  %r  %s' % (a, utc(conv.local_seconds_from_robot_timestamp(ids[0].action_id.timestamp)),
                                            name, ', '.join('#%s channel=%r name=%r' % (x.id, x.channel, x.data_name) for x in ids)))
        if args.list:
            return 0
        number = int(input('Group number (Ctrl-C to cancel): '))
        if number < 1 or number > len(names):
            raise ValueError('Group number is outside the preview.')
        group = names[number-1]
        items = select_rows(groups[group], input('Action rows from this run (e.g. 2-4, 2, or all): '))
        print('Selected group %r, record IDs: %s' % (group, ', '.join(str(x.id) for x in items)))
        if input('Type IMPORT to queue these originals locally: ').strip() != 'IMPORT':
            print('Cancelled. No records imported.')
            return 1
        store = Store(os.environ.get('MISSION_SPOOL', str(Path.home() / 'autowalk-ai-data')))
        counts = import_rows(h, store, serial, cfg['epoch'], items)
        print('Recovery: %s; no live cursor change, inference or upload.' % encode(counts))
        return 0 if not counts['missing_or_invalid'] and counts['new'] + counts['already_present'] else 2
    except (KeyboardInterrupt, EOFError):
        print('Stopped by operator; any previously saved images are retained.', file=sys.stderr)
        return 1
    except Exception as exc:
        print('DAQ recovery failed (%s): %s' % (type(exc).__name__, clean_error(exc)), file=sys.stderr)
        return 2
    finally:
        if getattr(robot, '_time_sync_thread', None):
            robot.time_sync.stop()


if __name__ == '__main__':
    sys.exit(main())
