"""Read-only image/results viewer, with optional authenticated HTTPS for an Orbit WebView.

Local default: an SSH tunnel to 127.0.0.1:18783. Remote binds require a trusted
TLS certificate, private key, exact public hostname and a mode-0600 JSON auth file
containing username/password. The optional orbit_origin is an exact HTTPS origin
allowed to frame this page. Browser cross-origin Basic-auth policy can still
prevent an embedded session; first open the viewer directly and validate the
installed Orbit/browser combination. No Orbit-native inspection-card update is
implied by this viewer.
"""
import base64
import hmac
import ipaddress
import json
import math
import re
import ssl
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from .util import confined, image_extension

HTML = b'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Autowalk AI | Inspection results</title><link rel="stylesheet" href="/style.css"></head><body><header><div class="brand">AUTOWALK AI <span>Inspection results</span></div><h1>Readings from your mission.</h1><p class="intro">Original images, measured timings, and reading evidence.</p><div id="summary">Waiting for captures...</div><p id="status" role="status"></p><label class="toggle"><input type="checkbox" id="marks"> Show annotated image</label></header><main id="cards"></main><script src="/app.js"></script></body></html>'''
CSS = b'''*{box-sizing:border-box}body{font:16px system-ui,sans-serif;margin:0;background:#f3f6f8;color:#173246}header{padding:26px 4vw 20px;background:#fff;border-bottom:1px solid #dce5ea}.brand{font-weight:800;letter-spacing:.12em;font-size:12px;color:#086c82}.brand span{font-weight:500;letter-spacing:0;margin-left:14px;color:#536c7b}h1{font-size:clamp(25px,4vw,36px);margin:14px 0 8px;font-weight:650}.intro,#status{color:#536c7b;line-height:1.5;margin:8px 0}.toggle{display:inline-flex;align-items:center;gap:8px;margin-top:8px;font-size:14px}#marks{accent-color:#087c92;width:17px;height:17px}#cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:20px;padding:24px 4vw}.card{background:white;border-radius:14px;overflow:hidden;border:1px solid #dce5ea}.card img{display:block;width:100%;height:245px;object-fit:contain;background:#e9eff2}.body{padding:18px}.card h2{font-size:17px;margin:0 0 12px;overflow-wrap:anywhere}.reading{font-size:30px;font-weight:750;margin:10px 0 5px}.value-label{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:#536c7b;margin:0}.meta{font-size:13px;line-height:1.55;color:#536c7b;white-space:pre-wrap;overflow-wrap:anywhere}.tag{display:inline-block;font-size:12px;padding:5px 9px;margin:0 0 14px;border-radius:5px;background:#e9f0f4;color:#244b60}.tag.review{background:#fff1d5;color:#7b5106}.tag.good{background:#ddf2e9;color:#1a674a}.tag.error{background:#fbe5e5;color:#942929}.error{color:#a22}#summary{font-weight:600;font-size:14px}details{border-top:1px solid #e4ebef;margin-top:15px;padding-top:12px}summary{cursor:pointer;font-size:13px;font-weight:600}.empty{color:#536c7b}.timings{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:17px 0}.metric{font-size:12px;color:#536c7b}.metric strong{display:block;font-size:16px;color:#173246;font-weight:650;margin-top:3px}.field{padding:12px 0;border-top:1px solid #e4ebef}.field h3{font-size:15px;margin:0 0 5px}.field .reading{font-size:24px}.field .tag{margin-bottom:4px}.marks-note{font-size:12px;color:#536c7b;margin:0;padding:8px 18px;background:#f7f9fa;min-height:32px}'''
JS = rb'''let signature=''; let current=[];
function element(t,txt,c){const e=document.createElement(t);e.textContent=txt;if(c)e.className=c;return e}
function seconds(v){return typeof v==='number'&&Number.isFinite(v)?v.toFixed(2)+' s':'--'}
function finite(v){return typeof v==='number'&&Number.isFinite(v)}
function evidenceNote(v){
  if(v.marks_evidence==='mixed')return 'OCR geometry and model-proposed regions. See each field\'s evidence.';
  if(v.marks_evidence==='model_localized_unverified'||v.marks_status==='available_model_regions')return 'Model-proposed reading regions. Locations and readings require review.';
  if(v.marks_status==='available')return 'Image-derived geometry. Reading status is shown separately.';
  return 'Annotated result. No supported reading-location marks are available.';
}
function addReading(parent,v,multi){
  const field=element('div','',multi?'field':'');
  if(multi)field.append(element('h3',v.label||v.field_id||'Unlabelled field'));
  const accepted=v.status==='ok'&&finite(v.value);
  const val=accepted?v.value:v.candidate_value;
  const text=finite(val)?String(val)+' '+(v.unit||''):(v.candidate_text||'No reading');
  field.append(element('p',accepted?'Accepted reading':'Candidate reading','value-label'));
  field.append(element('p',text,'reading'));
  const status=v.status||'Awaiting inspection';
  field.append(element('span',status,'tag '+(['error','conflict','unreadable'].includes(status)?'error':accepted?'good':'review')));
  if(multi){
    const info=[];
    if(v.role)info.push('Role: '+v.role);
    if(v.field_id)info.push('Field: '+v.field_id);
    if(v.marks_evidence)info.push('Evidence: '+v.marks_evidence.replaceAll('_',' '));
    if(v.raw_text)info.push('Visible text: '+v.raw_text);
    if(info.length)field.append(element('p',info.join('\n'),'meta'));
    if(v.reasons&&v.reasons.length)field.append(element('p',v.reasons.join('\n'),'meta'));
  }
  parent.append(field);
}
function render(){
  const main=document.querySelector('#cards');main.replaceChildren();
  if(!current.length){main.append(element('p','New inspection images will appear here automatically.','empty'));return}
  for(const j of current){
    const c=element('section','','card'),b=element('div','','body');
    const m=j.metadata,a=j.result||{},v=a.result||{},t=v.timings||{};
    const requested=document.querySelector('#marks').checked;
    const showAnnotation=requested&&j.annotation_available;
    const im=document.createElement('img');im.loading='lazy';
    im.alt=showAnnotation?evidenceNote(v):'Original inspection image';
    im.src=(showAnnotation?'/annotation/':'/image/')+j.id;c.append(im);
    c.append(element('p',showAnnotation?evidenceNote(v):(requested?'Annotation unavailable; showing original.':'Original inspection image'),'marks-note'));
    b.append(element('p',j.mode.toUpperCase()+' / '+j.state,'tag'));
    b.append(element('h2',m.action_name||j.id));
    if(Array.isArray(v.readings)){
      b.append(element('p',v.readings.length+' fields returned'+(v.readings_complete===false?' - extraction incomplete':''),'meta'));
      for(const field of v.readings)addReading(b,field,true);
      if(!v.readings.length)b.append(element('p','No readable fields returned.','meta'));
    }else addReading(b,v,false);
    const metrics=element('div','','timings');
    for(const [label,value] of [['Inference',a.worker_wall_seconds],['Model',t.vlm_seconds],['Capture to result',a.capture_to_result_seconds]]){
      const metric=element('div',label,'metric');metric.append(element('strong',seconds(value)));metrics.append(metric)
    }
    b.append(metrics);
    if(j.error)b.append(element('p',j.error,'meta error'));
    const d=document.createElement('details');d.append(element('summary','Capture details'));
    d.append(element('p','Captured: '+(m.timestamp||'not supplied')+'\nChannel: '+(m.channel||'not supplied')+'\nQueue wait: '+seconds(a.queue_wait_seconds)+'\nRun: '+(m.orbit_run_uuid||m.group_name||'not supplied')+'\nAction: '+(m.orbit_run_event_uuid||'not supplied')+'\nCapture: '+(m.orbit_capture_uuid||j.id)+'\nPhysical asset: '+(v.element_id||'unassigned'),'meta'));
    if(v.reasons&&v.reasons.length)d.append(element('p',v.reasons.join('\n'),'meta'));
    const pub=j.publication||{};
    d.append(element('p','Robot storage: '+(pub.state||'no receipt')+'\nOrbit API artifacts: '+(pub.orbit_api_delivery_verified===true?'verified':'unverified')+'\nNative Orbit display: '+(pub.native_orbit_verified===true?'verified':'unverified'),'meta'));
    d.append(element('p','Inference is measured once per image and includes reader startup. Model time is request/response elapsed time. Candidate readings and model-proposed regions require review. Field IDs describe this capture and do not establish physical asset identity.','meta'));
    b.append(d);c.append(b);main.append(c)
  }
}
async function update(){try{
  const r=await fetch('/api/state',{cache:'no-store'});if(!r.ok)throw Error('HTTP '+r.status);
  const d=await r.json();document.querySelector('#summary').textContent=Object.entries(d.summary.states).map(([k,v])=>k+': '+v).join(' | ')||'No captures yet';
  document.querySelector('#status').textContent='Oldest queued image: '+Math.round(d.summary.oldest_queued_age_seconds)+' s. '+(d.halt?'Processing paused: '+(d.halt.reason||d.halt.stage||'check service status'):'Monitoring for inspection images.');
  const sig=JSON.stringify(d.jobs);if(sig!==signature){signature=sig;current=d.jobs;render()}
}catch(e){document.querySelector('#status').textContent='Viewer connection unavailable: '+e.message}}
document.querySelector('#marks').addEventListener('change',render);update();setInterval(update,2000);
'''


def _text(value, limit=1000):
    return value[:limit] if isinstance(value, str) else None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _output_path(store, job):
    """Resolve only a current-attempt output image, never a source or other file."""
    row = ((job or {}).get('result') or {}).get('result') or {}
    if not isinstance(row.get('marked_image_path'), str):
        return None
    try:
        path = confined(store.root, row['marked_image_path'])
        root = (store.root / 'attempts' / job['id'] / str(job['attempts']) / 'workspace' / 'output').resolve()
        if root not in path.parents or path.suffix.lower() not in ('.png', '.jpg', '.jpeg') or not path.is_file():
            return None
        with path.open('rb') as stream:
            if image_extension(stream.read(16)) == '.bin':
                return None
        return path
    except (OSError, ValueError, KeyError):
        return None


def marked_path(store, job):
    """Serve explicit measured or honestly labelled model-proposed regions."""
    row = ((job or {}).get('result') or {}).get('result') or {}
    if row.get('marks_status') not in ('available', 'available_model_regions'):
        return None
    return _output_path(store, job)


def annotated_path(store, job):
    """A caption-only general-reader result is useful even when geometry is absent."""
    row = ((job or {}).get('result') or {}).get('result') or {}
    if row.get('annotation_status') == 'available':
        return _output_path(store, job)
    return marked_path(store, job)


def _public_field(field):
    if not isinstance(field, dict):
        return None
    out = {key: _text(field.get(key), 500) for key in (
        'field_id', 'label', 'unit', 'raw_text', 'role', 'status', 'marks_evidence', 'candidate_text')}
    out.update(value=_number(field.get('value')), candidate_value=_number(field.get('candidate_value')))
    out['reasons'] = [_text(x) for x in field.get('reasons', []) if isinstance(x, str)][:8]
    return out


def public_job(store, job):
    """Return display data only, never raw model replies, local paths or full metadata."""
    a = job.get('result') or {}
    row = a.get('result') or {}
    result = {'status': _text(row.get('status')), 'unit': _text(row.get('unit'), 100),
              'value': _number(row.get('value')), 'candidate_value': _number(row.get('candidate_value')),
              'marks_status': _text(row.get('marks_status')),
              'marks_evidence': _text(row.get('marks_evidence')),
              'annotation_status': _text(row.get('annotation_status')),
              'element_id': _text(row.get('element_id')),
              'candidate_text': _text(row.get('candidate_text')),
              'timings': {k: _number(row.get('timings', {}).get(k)) for k in ('total_seconds', 'vlm_seconds')}}
    if isinstance(row.get('readings'), list):
        result['readings'] = [x for x in (_public_field(f) for f in row['readings']) if x is not None]
        result['readings_complete'] = row.get('readings_complete') if isinstance(row.get('readings_complete'), bool) else None
    result['reasons'] = [_text(x) for x in row.get('reasons', []) if isinstance(x, str)][:8]
    metadata = {k: _text(job['metadata'].get(k)) for k in (
        'action_name', 'group_name', 'timestamp', 'channel',
        'orbit_capture_uuid', 'orbit_run_event_uuid', 'orbit_run_uuid')}
    publication = store.get('daq_publish:' + job['id']) or {}
    delivery = store.get('orbit_delivery:' + job['id']) or {}
    return {'id': job['id'], 'mode': job['mode'], 'state': job['state'], 'updated': job['updated'],
            'metadata': metadata, 'marks_available': marked_path(store, job) is not None,
            'annotation_available': annotated_path(store, job) is not None,
            'publication': {'state': _text(publication.get('state')),
                            'native_orbit_verified': delivery.get('native_ui_rendering') == 'verified',
                            'orbit_api_delivery_verified': delivery.get('orbit_api_delivery_verified') is True},
            'error': _text(job.get('error')), 'result': dict(
                {k: _number(a.get(k)) for k in ('worker_wall_seconds', 'capture_to_result_seconds', 'queue_wait_seconds')},
                result=result)}


def _origin(value):
    parsed = urlparse(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or
            parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('orbit_origin must be an exact HTTPS origin, without a path or credentials')
    # Validate port and exclude characters meaningful in a CSP directive.
    parsed.port
    if not re.fullmatch(r'https://[A-Za-z0-9.\-\[\]:]+/?', value):
        raise ValueError('Invalid Orbit origin')
    return value.rstrip('/')


def _auth(path):
    p = Path(path)
    info = p.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError('Viewer auth file must be a regular file accessible only by its owner (chmod 600)')
    obj = json.loads(p.read_text())
    user, password = obj.get('username'), obj.get('password')
    if not isinstance(user, str) or not user or ':' in user or not isinstance(password, str) or len(password) < 12:
        raise ValueError('Viewer credentials require a username and password of at least 12 characters')
    return base64.b64encode((user + ':' + password).encode('utf-8'))


def make_server(store, port=18783, bind='127.0.0.1', tls_cert=None, tls_key=None,
                auth_file=None, public_hostname=None, orbit_origin=None):
    """Build a local viewer or explicit authenticated HTTPS viewer; no write routes."""
    try:
        loopback = ipaddress.ip_address(bind).is_loopback
    except ValueError:
        loopback = bind == 'localhost'
    if bool(tls_cert) != bool(tls_key):
        raise ValueError('Both TLS certificate and private key are required')
    if not loopback and not all((tls_cert, tls_key, auth_file, public_hostname)):
        raise ValueError('Remote viewer requires TLS certificate/key, auth_file and public_hostname')
    if orbit_origin and not tls_cert:
        raise ValueError('An Orbit WebView requires HTTPS')
    if auth_file and not tls_cert:
        raise ValueError('Basic authentication requires HTTPS')
    if public_hostname and (not re.fullmatch(r'[A-Za-z0-9.\-]+', public_hostname) or ':' in public_hostname):
        raise ValueError('public_hostname must be one hostname or IPv4 address without a port')
    allowed_hosts = {public_hostname.lower()} if public_hostname else {'127.0.0.1', 'localhost'}
    ancestor = _origin(orbit_origin) if orbit_origin else "'none'"
    expected_auth = _auth(auth_file) if auth_file else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, data, content_type, authenticate=False):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors %s; base-uri 'none'; object-src 'none'" % ancestor)
            if authenticate:
                self.send_header('WWW-Authenticate', 'Basic realm="Autowalk inspection", charset="UTF-8"')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            try:
                host = urlparse('//' + self.headers.get('Host', '')).hostname
            except ValueError:
                host = None
            if host not in allowed_hosts:
                self.send(403, b'Configured Host header required', 'text/plain'); return
            if expected_auth is not None:
                provided = self.headers.get('Authorization', '')
                token = provided[6:].encode('utf-8') if provided.startswith('Basic ') else b''
                if not hmac.compare_digest(token, expected_auth):
                    self.send(401, b'Authentication required', 'text/plain', authenticate=True); return
            path = urlparse(self.path).path
            if path == '/':
                self.send(200, HTML, 'text/html; charset=utf-8')
            elif path == '/style.css':
                self.send(200, CSS, 'text/css')
            elif path == '/app.js':
                self.send(200, JS, 'application/javascript')
            elif path == '/api/state':
                halt = store.get('worker_halt')
                halt = {k: _text(halt.get(k)) for k in ('reason', 'stage')} if isinstance(halt, dict) else None
                body = {'summary': store.summary(), 'jobs': [public_job(store, j) for j in store.jobs(200)],
                        'halt': halt}
                self.send(200, json.dumps(body, allow_nan=False).encode(), 'application/json')
            elif re.fullmatch('/(?:image|marked|annotation)/[a-f0-9]{32}', path):
                job = store.job(path.rsplit('/', 1)[1])
                file = None
                if job:
                    if path.startswith('/annotation/'):
                        file = annotated_path(store, job)
                    elif path.startswith('/marked/'):
                        file = marked_path(store, job)
                    elif Path(job['image_path']).suffix in ('.jpg', '.png'):
                        file = confined(store.root, job['image_path'])
                if file is None or not file.is_file():
                    self.send(404, b'No viewable image', 'text/plain'); return
                try:
                    data = file.read_bytes()
                except OSError:
                    self.send(404, b'Image unavailable', 'text/plain'); return
                self.send(200, data, 'image/png' if image_extension(data) == '.png' else 'image/jpeg')
            else:
                self.send(404, b'Not found', 'text/plain')

    server = ThreadingHTTPServer((bind, port), Handler)
    if tls_cert:
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(tls_cert, tls_key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        except BaseException:
            server.server_close()
            raise
    return server


def serve(store, port, **kwargs):
    server = make_server(store, port, **kwargs)
    hostname = kwargs.get('public_hostname') or kwargs.get('bind', '127.0.0.1')
    scheme = 'https' if kwargs.get('tls_cert') else 'http'
    print('Inspection viewer: %s://%s:%s/' % (scheme, hostname, server.server_port), flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
