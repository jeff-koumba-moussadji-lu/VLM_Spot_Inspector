"""Read existing Orbit captures using HTTPS; no mission or result mutations.

The instance's OpenAPI specification is checked before collection. The legacy
v0 capture API is experimental, so unknown pagination is a visible blocker.
Initial lower bound is never moved: complete bounded rescans and UUID dedup
also find late-visible records. This favors correctness over large-history speed.
"""
import datetime
import json
import os
import stat
import time
import urllib.error
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import ssl

from .util import atomic_json, clean_error, encode, image_extension, lock, read_json, sha, utcnow

API = '/api/v0/'
JSON_LIMIT = 12 * 1024 ** 2
IMAGE_LIMIT = 24 * 1024 ** 2


class OrbitContractError(RuntimeError):
    pass


class OrbitHTTPError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__('Orbit HTTP %s; verify access, certificate and instance API' % status)


def _origin(url):
    p = urlsplit(url)
    return p.scheme.lower(), (p.hostname or '').lower(), p.port or (443 if p.scheme == 'https' else 80)


def _safe_url(base, value):
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value) or '\\' in value:
        raise OrbitContractError('Invalid Orbit resource URL')
    target = urljoin(base + '/', value)
    p = urlsplit(target)
    if _origin(target) != _origin(base) or p.username or p.password or p.fragment:
        raise OrbitContractError('Cross-origin or credential-bearing Orbit URL refused')
    return target


class SameOriginRedirect(HTTPRedirectHandler):
    def __init__(self, base):
        self.base = base

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        checked = _safe_url(self.base, newurl)
        return super().redirect_request(req, fp, code, msg, headers, checked)


def _token_file(path):
    path = Path(path).expanduser()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Orbit token must be a regular file')
    if os.name == 'posix' and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
        raise ValueError('Orbit token must be owned by this user and readable only by this user (chmod 600)')
    if info.st_size > 16384:
        raise ValueError('Orbit token file is too large')
    token = path.read_text().strip()
    if not token or any(c.isspace() for c in token):
        raise ValueError('Orbit token file must contain one nonempty token')
    return token


def _millis(value):
    if not isinstance(value, str):
        raise OrbitContractError('Missing ISO capture timestamp')
    try:
        d = datetime.datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        if d.tzinfo is None:
            raise ValueError('Timezone required')
        delta = d.astimezone(datetime.timezone.utc) - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
        return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000
    except (ValueError, OverflowError):
        raise OrbitContractError('Capture timestamp must be an ISO time with timezone')


def _iso(ms):
    value = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(milliseconds=ms)
    return value.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _resolve(spec, value):
    seen = set()
    while isinstance(value, dict) and '$ref' in value:
        ref = value['$ref']
        if not ref.startswith('#/') or ref in seen:
            raise OrbitContractError('Only noncyclic local OpenAPI references are supported')
        seen.add(ref)
        node = spec
        for key in ref[2:].split('/'):
            node = node[key.replace('~1', '/').replace('~0', '~')]
        value = node
    return value


def _properties(spec, schema, depth=0):
    if depth > 10:
        raise OrbitContractError('OpenAPI schema nesting is too deep')
    schema = _resolve(spec, schema)
    properties = dict(schema.get('properties', {}))
    for parent in schema.get('allOf', []):
        properties.update(_properties(spec, parent, depth + 1))
    return properties


def check_contract(spec):
    paths = spec.get('paths', {})
    capture = None
    event = None
    for path, item in paths.items():
        normalized = path.rstrip('/')
        if normalized in ('/run_captures', '/api/v0/run_captures'):
            capture = _resolve(spec, item)
        if normalized.startswith(('/run_events/{', '/api/v0/run_events/{')):
            event = _resolve(spec, item)
    if not capture or 'get' not in capture or not event or 'get' not in event:
        raise OrbitContractError('Instance spec does not expose expected read-only capture/event APIs')
    operation = _resolve(spec, capture['get'])
    params = [_resolve(spec, p) for p in capture.get('parameters', []) + operation.get('parameters', [])]
    names = {p.get('name') for p in params if p.get('in') == 'query'}
    required = {'startCreatedAt', 'endCreatedAt', 'limit', 'orderBy'}
    if not required <= names:
        raise OrbitContractError('Capture spec lacks supported time-window query fields: ' + ', '.join(sorted(required - names)))
    response = _resolve(spec, operation.get('responses', {}).get('200', {}))
    schema = response.get('content', {}).get('application/json', {}).get('schema', response.get('schema', {}))
    schema = _resolve(spec, schema)
    properties = _properties(spec, schema)
    if not {'resources', 'total'} <= set(properties):
        raise OrbitContractError('Capture spec lacks resources/total pagination envelope')
    return {'read_supported': True, 'pagination': 'offset' if 'offset' in names else 'time_partition',
            'query_parameters': sorted(names), 'native_orbit_write_supported': False,
            'note': 'Read contract only; this collector does not append native Orbit results.'}


class OrbitClient:
    def __init__(self, config, opener=None):
        self.config = dict(config)
        url = config.get('url', '').rstrip('/')
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
            raise ValueError('orbit.url must be an HTTPS origin, for example https://orbit.example.org')
        self.url = url
        self.token = _token_file(config['token_file'])
        self.timeout = max(2, min(60, float(config.get('timeout', 20))))
        self.page_size = max(1, min(1000, int(config.get('page_size', 100))))
        self.max_pages = max(1, min(10000, int(config.get('max_pages', 1000))))
        self.contract = None
        context = ssl.create_default_context(cafile=config.get('ca_file') or None)
        # Explicit no-proxy mode avoids sending local Orbit traffic via unrelated corporate proxies.
        self.http = opener or build_opener(ProxyHandler({}), HTTPSHandler(context=context), SameOriginRedirect(url))

    def get_bytes(self, path, params=None, limit=JSON_LIMIT):
        url = _safe_url(self.url, path)
        if params:
            if urlsplit(url).query:
                raise ValueError('Query parameters supplied twice')
            url += '?' + urlencode(params)
        request = Request(url, headers={'Authorization': 'Bearer ' + self.token,
                                       'Accept': '*/*', 'User-Agent': 'Spot-Autowalk-AI/0.2'})
        try:
            with self.http.open(request, timeout=self.timeout) as response:
                data = response.read(limit + 1)
        except urllib.error.HTTPError as error:
            # Response bodies may echo authentication/request URLs; never put them in logs.
            raise OrbitHTTPError(error.code) from None
        except urllib.error.URLError:
            raise RuntimeError('Orbit connection or TLS verification failed; no credentials logged') from None
        if len(data) > limit:
            raise OrbitContractError('Orbit response exceeds configured size bound')
        return data

    def get_json(self, path, params=None):
        try:
            result = json.loads(self.get_bytes(path, params))
        except (ValueError, UnicodeDecodeError):
            raise OrbitContractError('Orbit endpoint did not return valid JSON') from None
        if not isinstance(result, dict):
            raise OrbitContractError('Orbit endpoint did not return a JSON object')
        return result

    def system_ms(self):
        value = self.get_json(API + 'settings/system-time').get('msSinceEpoch')
        if isinstance(value, bool):
            raise OrbitContractError('Invalid Orbit system clock')
        try:
            number = int(value)
        except (ValueError, TypeError):
            raise OrbitContractError('Orbit system clock lacks msSinceEpoch')
        if number <= 0:
            raise OrbitContractError('Invalid Orbit system clock')
        return number

    def preflight(self, store):
        self.contract = None
        destination = store.root / 'orbit_preflight'
        destination.mkdir(exist_ok=True)
        try:
            self.get_bytes(API + 'api_token/authenticate')
            version = self.get_json(API + 'version')
            atomic_json(destination / 'version.json', version)
            if self.config.get('spec_file'):
                spec = read_json(Path(self.config['spec_file']).expanduser())
            else:
                spec = self.get_json(API + 'docs/spec')
            atomic_json(destination / 'openapi.json', spec)
            contract = check_contract(spec)
            expected = self.config.get('expected_version')
            if expected is not None:
                values = []
                def walk(value):
                    if isinstance(value, dict):
                        for item in value.values(): walk(item)
                    elif isinstance(value, list):
                        for item in value: walk(item)
                    else: values.append(value)
                walk(version)
                if expected not in values:
                    raise OrbitContractError('Orbit version differs from configured expected_version')
            self.contract = contract
            report = dict(contract, checked_at=utcnow(), origin=self.url,
                          version=version, specification_sha256=sha(encode(spec).encode()))
        except Exception as error:
            report = {'read_supported': False, 'checked_at': utcnow(), 'origin': self.url,
                      'error': clean_error(error), 'native_orbit_write_supported': False}
            atomic_json(destination / 'report.json', report)
            store.set('orbit_preflight', report)
            raise
        atomic_json(destination / 'report.json', report)
        store.set('orbit_preflight', report)
        return report

    def _page(self, lower, upper, offset=None):
        params = {'startCreatedAt': _iso(lower), 'endCreatedAt': _iso(upper),
                  'limit': self.page_size, 'orderBy': 'created_at'}
        if offset is not None:
            params['offset'] = offset
        for key, value in self.config.get('filters', {}).items():
            if key not in {'robotSerial', 'robotHostname', 'runEventUuid', 'actionUuid', 'missionName'}:
                raise ValueError('Unsupported Orbit filter: ' + key)
            if key not in self.contract['query_parameters']:
                raise OrbitContractError('Configured filter is not documented in instance spec: ' + key)
            params[key] = value
        page = self.get_json(API + 'run_captures/', params)
        resources, total = page.get('resources'), page.get('total')
        if not isinstance(resources, list) or not isinstance(total, int) or isinstance(total, bool) or total < len(resources):
            raise OrbitContractError('Invalid run_captures resources/total response')
        times = []
        for row in resources:
            if not isinstance(row, dict) or not isinstance(row.get('uuid'), str) or not row['uuid']:
                raise OrbitContractError('Capture lacks stable uuid')
            timestamp = _millis(row.get('createdAt'))
            if not lower <= timestamp < upper:
                raise OrbitContractError('Orbit did not respect capture time-window filter')
            times.append(timestamp)
        if times != sorted(times):
            raise OrbitContractError('Orbit did not respect capture ordering')
        return page

    def captures(self, lower, upper):
        if self.contract is None:
            raise OrbitContractError('Run Orbit preflight before collecting')
        requests = 0
        seen = set()
        windows = [(lower, upper)]
        while windows:
            lo, hi = windows.pop()
            if hi <= lo:
                continue
            offset = 0
            previous_page = None
            while True:
                requests += 1
                if requests > self.max_pages:
                    raise OrbitContractError('Capture page limit reached; lower bound unchanged, increase max_pages or narrow source')
                has_offset = self.contract['pagination'] == 'offset'
                page = self._page(lo, hi, offset if has_offset else None)
                rows, total = page['resources'], page['total']
                if has_offset:
                    if page.get('offset') != offset:
                        raise OrbitContractError('Orbit did not acknowledge requested pagination offset')
                    signature = tuple(row['uuid'] for row in rows)
                    if (not rows and total > offset) or (offset and signature == previous_page):
                        raise OrbitContractError('Orbit pagination stalled; lower bound unchanged')
                    previous_page = signature
                elif total > len(rows):
                    if hi - lo <= 1:
                        raise OrbitContractError('Timestamp bucket exceeds page_size; raise page_size or use an instance with documented offset paging')
                    middle = lo + (hi - lo) // 2
                    windows.extend([(middle, hi), (lo, middle)])
                    break
                for row in rows:
                    if row['uuid'] in seen:
                        continue
                    seen.add(row['uuid'])
                    yield row
                if not has_offset or offset + len(rows) >= total:
                    break
                offset += len(rows)


class OrbitPoller:
    def __init__(self, store, client):
        self.store, self.client = store, client
        identity = {'origin': client.url, 'filters': client.config.get('filters', {}),
                    'channels': client.config.get('channels', [])}
        self.namespace = 'orbit:' + sha(encode(identity).encode())[:24]
        self.key = self.namespace + ':since'
        self.event_cache = {}

    def initialise(self, start_now=False, since=None):
        old = self.store.get(self.key)
        if old is not None:
            return old
        if bool(start_now) == bool(since):
            raise ValueError('First Orbit connection requires exactly --start-now or --since ISO_TIME')
        floor = self.client.system_ms() if start_now else _millis(since)
        self.store.set(self.key, floor)
        self.store.event('orbit_collection_initialised', {'origin': self.client.url,
                          'since': _iso(floor), 'filters': self.client.config.get('filters', {})})
        return floor

    def once(self):
        lower = self.store.get(self.key)
        if lower is None:
            raise RuntimeError('Orbit collector has no initial lower bound')
        # A fixed upper bound excludes writes arriving during this pass. Every pass rescans
        # from the original lower bound, so eventual visibility/backdated inserts are caught.
        upper = self.client.system_ms()
        if upper < lower:
            raise OrbitContractError('Orbit clock precedes the saved start boundary')
        self.event_cache = {}
        added = 0
        for capture in self.client.captures(lower, upper):
            key = self.namespace + ':' + capture['uuid']
            ident = sha(key.encode())[:32]
            if self.store.job(ident) is not None or self.store.get('orbit_seen:' + key):
                continue
            channel = capture.get('channelName')
            if isinstance(channel, str) and channel.startswith('project-gauge-ai/'):
                continue
            channels = self.client.config.get('channels', [])
            if channels and channel not in channels:
                continue
            event_id = capture.get('runEventUuid')
            if not isinstance(event_id, str) or not event_id:
                raise OrbitContractError('Capture lacks runEventUuid; cannot safely associate action')
            if event_id not in self.event_cache:
                event = self.client.get_json(API + 'run_events/' + quote(event_id, safe=''))
                if event.get('uuid') != event_id:
                    raise OrbitContractError('RunEvent identity mismatch')
                if not isinstance(event.get('actionName'), str) or not event.get('runUuid'):
                    raise OrbitContractError('RunEvent lacks actionName/runUuid')
                self.event_cache[event_id] = event
            event = self.event_cache[event_id]
            data_url = capture.get('dataUrl')
            if not data_url:
                # Metadata-only results are recorded but never interpreted as instrument photos.
                self.store.record(key, 'orbit_metadata', {'capture': capture, 'event': event})
                # A data URL can become visible later; absence is never a permanent skip.
                continue
            data = self.client.get_bytes(data_url, limit=IMAGE_LIMIT)
            metadata = {'provenance': 'live_orbit', 'action_name': event['actionName'],
                        'channel': channel, 'timestamp': capture.get('time'), 'timestamp_clock': 'orbit_api_utc',
                        'orbit_created_at': capture.get('createdAt'), 'orbit_origin': self.client.url,
                        'orbit_capture_uuid': capture['uuid'], 'orbit_run_event_uuid': event_id,
                        'orbit_run_uuid': event['runUuid'], 'orbit_action_uuid': event.get('actionUuid'),
                        'orbit_site_element_uuid': event.get('siteElementUuid', capture.get('siteElementUuid')),
                        'mission_id': event.get('siteWalkUuid'), 'mission_name': event.get('missionName'),
                        'alignment_status': 'NOT_REPORTED', 'capture': capture, 'run_event': event}
            if image_extension(data) == '.bin':
                self.store.record(key, 'orbit_non_image', {'metadata': metadata, 'content_sha256': sha(data),
                                                         'bytes': len(data), 'note': 'Non-JPEG/PNG payload; not inferred'})
                self.store.set('orbit_seen:' + key, True)
                continue
            _, created = self.store.enqueue(key, data, metadata, mode='live')
            added += int(created)
        self.store.set('orbit_last_complete_scan', {'origin': self.client.url, 'since': _iso(lower),
                                                   'until': _iso(upper), 'at': time.time(), 'new_images': added})
        return added


def collect(store, args):
    config = read_json(args.orbit_config)
    sid = getattr(args, 'service_id', None)
    try:
        client = OrbitClient(config)
        client.preflight(store)
    except Exception as error:
        store.set('collector_status', {'source': 'orbit', 'service_id': sid, 'phase': 'orbit_preflight',
                  'connected': False, 'failed': True, 'error': clean_error(error)})
        raise
    first = None
    poller = OrbitPoller(store, client)
    failures = 0
    with lock(store.root / ('collector-' + sha(poller.namespace.encode())[:12] + '.lock')):
        poller.initialise(getattr(args, 'start_now', False), getattr(args, 'since', None))
        while True:
            try:
                count = poller.once()
                failures = 0
                first = first if first is not None else time.time()
                store.set('collector_status', {'connected': True, 'source': 'orbit', 'service_id': sid,
                          'first_poll': first, 'phase': 'polling',
                          'last_poll': time.time(), 'new_images': count})
                if count:
                    print('Orbit: queued %s new inspection image(s)' % count, flush=True)
            except Exception as error:
                failures += 1
                detail = {'connected': False, 'source': 'orbit', 'service_id': sid, 'phase': 'orbit_poll', 'at': time.time(), 'error': clean_error(error)}
                store.set('collector_status', detail)
                print('ORBIT CAPTURE PAUSED:', detail['error'], flush=True)
                if isinstance(error, (OrbitContractError, ValueError, OSError)) or isinstance(error, OrbitHTTPError) and error.status in (401, 403, 404) or failures >= 5 or getattr(args, 'once', False):
                    raise
            if getattr(args, 'once', False):
                break
            time.sleep(max(2, float(getattr(args, 'interval', 10))) * min(6, max(1, failures)))
