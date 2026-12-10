"""The on-robot vision-language model: started only when a photo needs it.

Two halves share this file.

* The *broker* runs with Docker rights inside the boot service. It starts and
  stops ONE fixed llama.cpp container (the image and settings proven on this
  Core I/O in the 2026-11-18 trial) and never accepts anything but the name of
  an installed model. It stops the model at once when free memory falls.
* The *client* is used by the reader. It asks for a model through a small
  request file, waits until the server answers, sends one photo and reads JSON.

Nothing here raises into the reading: if the model cannot run, the classical
result is published with a note.
"""
import base64
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

GIB = 1024 ** 3
NAME = 'gauge-ai-vlm'
PORT = 8080
SERVER = '/opt/llama.cpp/build/bin/llama-server'
IMAGE = 'inspection-qwen:xavier-r35.4.1-coreio2'
# (folder, weights, projector, resident GiB measured on this Core I/O on 2026-11-18)
MODELS = {
    '4b': ('4b', 'Qwen3VL-4B-Instruct-Q4_K_M.gguf', 'mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf', 3.0),
    '2b': ('2b', 'Qwen3VL-2B-Instruct-Q4_K_M.gguf', 'mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf', 2.1),
}
MODEL_ROOT = '/data/home/spot/vlm-trial/models'
KEEP_FREE = 2.0 * GIB       # memory that must remain once the model is loaded
STOP_BELOW = 1.7 * GIB      # the model is stopped before the pipeline's own 1.5 GiB guard is reached
MARGIN = 0.3 * GIB
HEARTBEAT = 20              # a request older than this many seconds is no longer a request
IDLE_STOP = 45              # seconds the model stays loaded after the last request
MEMORY_WAIT = 45            # seconds a photo waits for free memory before it goes on without the model
NO_ROOM_RECHECK = 1800      # after two photos in a row gave up waiting, later ones skip the wait this long, unless memory is free
MAX_TOKENS = 512
LARGE_EXTRA = 2.0 * GIB    # 4B only with this much more headroom: Spot's own feature service grows during missions
LOG_DIR_NAME = 'model-logs'
IMAGE_SIDE = 1600
_HTTP = build_opener(ProxyHandler({}))


def mem_available():
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def installed(model_root=MODEL_ROOT):
    """Models whose two files are present, best first."""
    found = []
    for key in ('4b', '2b'):
        folder, weights, projector, _ = MODELS[key]
        base = Path(model_root) / folder
        if (base / weights).is_file() and (base / projector).is_file():
            found.append(key)
    return found


def choose(available_bytes, models, prefer=None):
    """Largest installed model that leaves KEEP_FREE once loaded, or None."""
    order = [m for m in ([prefer] if prefer else []) + ['4b', '2b'] if m in models]
    for key in dict.fromkeys(order):
        extra = LARGE_EXTRA if key == '4b' and key != prefer else 0
        if available_bytes >= MODELS[key][3] * GIB + KEEP_FREE + MARGIN + extra:
            return key
    return None


def _write(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + '.%d.tmp' % os.getpid())
    try:
        os.unlink(str(tmp))
    except OSError:
        pass
    # never follow a link someone left under this name
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o644)
    with os.fdopen(fd, 'w') as stream:
        stream.write(json.dumps(value, sort_keys=True))
    os.chmod(str(tmp), 0o644)
    os.replace(str(tmp), str(path))


def _read(path, limit=4096):
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    try:
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        return None
    try:
        value = json.loads(data.decode('utf-8'))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def http_json(path, payload=None, timeout=5):
    body = None if payload is None else json.dumps(payload).encode('utf-8')
    request = Request('http://127.0.0.1:%d%s' % (PORT, path), data=body,
                      headers={'Content-Type': 'application/json'} if body else {})
    with _HTTP.open(request, timeout=timeout) as response:
        return response.status, json.loads(response.read().decode('utf-8', 'replace') or '{}')


def healthy():
    try:
        status, body = http_json('/health', timeout=3)
        return status == 200 and body.get('status', 'ok') == 'ok'
    except (URLError, OSError, ValueError):
        return False


# ---------------------------------------------------------------- broker (Docker rights)

def server_args(key):
    _, weights, projector, _ = MODELS[key]
    return ['--model', '/models/' + weights, '--mmproj', '/models/' + projector,
            '--alias', 'gauge-ai-' + key, '--host', '127.0.0.1', '--port', str(PORT),
            '--parallel', '1', '--kv-unified', '--no-cont-batching', '--ctx-size', '2048',
            '--n-gpu-layers', '99', '--batch-size', '128', '--ubatch-size', '64',
            '--image-max-tokens', '1024', '--threads', '2', '--flash-attn', 'auto', '--slots', '--jinja']


def run_args(key, model_root, image, uid, gid, groups=()):
    folder = MODELS[key][0]
    extra = []
    for group in groups:        # the GPU device nodes belong to a group of the service user (as in the trial)
        extra += ['--group-add', str(int(group))]
    return ['run', '-d', '--name', NAME, '--pull', 'never', '--network', 'host', '--runtime', 'nvidia',
            '--init', '--user', '%d:%d' % (uid, gid)] + extra + [
            '--mount', 'type=bind,src=%s,dst=/models,readonly' % (Path(model_root) / folder),
            '--env', 'NVIDIA_VISIBLE_DEVICES=all', '--env', 'NVIDIA_DRIVER_CAPABILITIES=compute,utility',
            '--entrypoint', SERVER, image] + server_args(key)


class Broker(object):
    def __init__(self, directory, model_root=MODEL_ROOT, image=IMAGE, docker=None, uid=None, gid=None,
                 memory=mem_available, health=healthy, clock=time.time, groups=None):
        self.dir = Path(directory)
        self.model_root, self.image = model_root, image
        self.docker = docker or self._docker
        self.uid = os.getuid() if uid is None else uid
        self.gid = os.getgid() if gid is None else gid
        self.groups = list(os.getgroups() if groups is None else groups)
        self.memory, self.health, self.clock = memory, health, clock
        self.running, self.started_at, self.ready, self.last_wanted = None, None, False, 0.0
        self.blocked_until, self.detail = 0.0, None

    @staticmethod
    def _docker(*args, timeout=60):
        result = subprocess.run(['docker'] + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, errors='replace', timeout=timeout)
        return result.returncode, result.stdout.strip()[-400:]

    def _state(self, state, **more):
        more.update(state=state, model=self.running, port=PORT, at=self.clock(), detail=self.detail,
                    available_gib=round(self.memory() / float(GIB), 2), installed=installed(self.model_root))
        try:
            _write(self.dir / 'state.json', more)
        except OSError:
            pass

    def container_running(self):
        try:
            code, text = self.docker('inspect', '-f', '{{.State.Running}}', NAME, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return True        # cannot tell: do not stop a model that may be working
        return code == 0 and text.strip() == 'true'

    def save_log(self, why):
        """Keep the model server's own output on /data so a crash can be diagnosed later."""
        try:
            if self.docker == self._docker:     # the real call: keep the whole tail, not the short summary
                result = subprocess.run(['docker', 'logs', '--tail', '200', NAME], stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, universal_newlines=True, errors='replace', timeout=20)
                code, text = result.returncode, result.stdout[-60000:]
            else:
                code, text = self.docker('logs', '--tail', '200', NAME, timeout=20)
            if code or not text.strip():
                return
            folder = self.dir / LOG_DIR_NAME
            folder.mkdir(exist_ok=True)
            stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
            (folder / ('%s-%s.log' % (stamp, self.running or 'model'))).write_text('# %s\n%s' % (why, text))
            for old in sorted(folder.glob('*.log'))[:-20]:
                old.unlink()
        except (OSError, subprocess.SubprocessError):
            pass

    def stop(self, why=None):
        if self.running:
            self.save_log(why or 'stopped')
        try:
            self.docker('stop', '--time', '5', NAME, timeout=40)
            self.docker('rm', '-f', NAME, timeout=40)
        except (OSError, subprocess.SubprocessError):
            pass
        self.running, self.started_at, self.ready = None, None, False
        self.detail = why

    def wanted(self):
        request = _read(self.dir / 'request.json')
        if not request or request.get('model') not in MODELS:
            return None
        beat = request.get('heartbeat')
        if not isinstance(beat, (int, float)) or abs(self.clock() - beat) > HEARTBEAT:
            return None
        return request['model'] if request['model'] in installed(self.model_root) else None

    def tick(self):
        now, free, want = self.clock(), self.memory(), self.wanted()
        if want:
            self.last_wanted = now
        if self.running:
            if free < STOP_BELOW:
                self.stop('Stopped: free memory fell to %.2f GiB' % (free / float(GIB)))
                self.blocked_until = now + 60
                return self._state('blocked_memory')
            if (want and want != self.running) or (not want and now - self.last_wanted > IDLE_STOP):
                self.stop('Stopped: not needed' if not want else 'Stopped: another model was requested')
                return self._state('stopped')
            if self.ready and not self.health() and not self.container_running():
                self.stop('The model server stopped unexpectedly (its log is kept in vlm/%s)' % LOG_DIR_NAME)
                self.blocked_until = now + 20
                return self._state('failed')
            if not self.ready:
                if self.health():
                    self.ready = True
                elif now - self.started_at > 240:
                    self.stop('The model server did not become ready in 240 s')
                    self.blocked_until = now + 120
                    return self._state('failed')
            return self._state('ready' if self.ready else 'starting',
                               load_seconds=round(now - self.started_at, 1))
        if not want:
            return self._state('stopped')
        if now < self.blocked_until:
            return self._state('blocked_memory' if 'memory' in (self.detail or '') else 'failed')
        need = MODELS[want][3] * GIB + KEEP_FREE
        if free < need:
            self.detail = 'Needs %.1f GiB free to load %s; %.2f GiB free' % (need / float(GIB), want, free / float(GIB))
            return self._state('blocked_memory')
        self.docker('rm', '-f', NAME, timeout=40)
        code, text = self.docker(*run_args(want, self.model_root, self.image, self.uid, self.gid, self.groups), timeout=120)
        if code:
            self.detail = 'docker run failed: ' + text
            self.blocked_until = now + 120
            return self._state('failed')
        self.running, self.started_at, self.ready, self.detail = want, now, False, None
        return self._state('starting', load_seconds=0.0)

    def serve(self, stop_flag=lambda: False):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stop('Broker started')
        try:
            while not stop_flag():
                try:
                    self.tick()
                except Exception as error:  # the broker must outlive any single fault
                    self.detail = 'Broker fault: %s' % type(error).__name__
                    self._state('failed')
                time.sleep(1.0)
        finally:
            self.stop('Broker stopped')
            self._state('stopped')


# ---------------------------------------------------------------- client (reader side)

class Unavailable(Exception):
    pass


class Client(object):
    def __init__(self, directory, model_root=MODEL_ROOT, clock=time.time, sleep=time.sleep, memory=mem_available):
        self.dir = Path(directory)
        self.model_root, self.clock, self.sleep, self.memory = model_root, clock, sleep, memory
        self.model = None
        self.beat_seconds = 5.0

    def _beat(self):
        _write(self.dir / 'request.json', {'model': self.model, 'heartbeat': self.clock(), 'pid': os.getpid()})

    def broker_alive(self):
        state = _read(self.dir / 'state.json')
        return bool(state and isinstance(state.get('at'), (int, float)) and abs(self.clock() - state['at']) < 15)

    def acquire(self, deadline, prefer=None):
        """Ask for a model and wait until it answers. Returns the model key or raises Unavailable."""
        if not self.dir.is_dir() or not self.broker_alive():
            raise Unavailable('The model service is not running on this Core I/O')
        models = installed(self.model_root)
        if not models:
            raise Unavailable('No model files are installed under %s' % self.model_root)
        no_room = _read(self.dir / 'no_room.json') or {}
        if (isinstance(no_room.get('at'), (int, float)) and self.clock() - no_room['at'] < NO_ROOM_RECHECK
                and int(no_room.get('count') or 0) >= 2):
            free = self.memory()
            if not choose(free, models):
                # On a Core I/O shared with other extensions the model often never fits: read without it at once
                raise Unavailable('Not enough free memory for the model on this Core I/O (%.1f GiB free); '
                                  'checked again within %d min' % (free / float(GIB), NO_ROOM_RECHECK // 60))
        state = _read(self.dir / 'state.json') or {}
        if state.get('state') in ('ready', 'starting') and state.get('model') in models:
            self.model = state['model']             # reuse the model that is already loaded
        else:
            # the smallest model is requested when none fits yet: memory often returns within seconds
            self.model = choose(self.memory(), models, prefer) or models[-1]
        blocked_since = None
        while self.clock() < deadline:
            self._beat()
            state = _read(self.dir / 'state.json') or {}
            fresh = self.clock() - state.get('at', 0) < 5 and state.get('model') in (None, self.model)
            if state.get('state') == 'ready' and state.get('model') == self.model:
                try:
                    (self.dir / 'no_room.json').unlink()
                except OSError:
                    pass
                return self.model
            if state.get('state') == 'failed' and fresh and state.get('detail'):
                self.release()
                raise Unavailable(str(state['detail'])[:160])
            if state.get('state') == 'blocked_memory' and fresh:
                smaller = choose(self.memory(), [m for m in models if MODELS[m][3] < MODELS[self.model][3]])
                if smaller:
                    self.model, blocked_since = smaller, None
                else:
                    blocked_since = self.clock() if blocked_since is None else blocked_since
                    if self.clock() - blocked_since >= MEMORY_WAIT:
                        self.release()
                        try:
                            old = _read(self.dir / 'no_room.json') or {}
                            recent = isinstance(old.get('at'), (int, float)) and self.clock() - old['at'] < NO_ROOM_RECHECK
                            count = (int(old.get('count') or 0) if recent else 0) + 1
                            _write(self.dir / 'no_room.json', {'at': self.clock(), 'free': self.memory(), 'count': count})
                        except OSError:
                            pass
                        raise Unavailable(str(state.get('detail') or 'Not enough free memory for the model')[:160])
            else:
                blocked_since = None
            self.sleep(1.0)
        self.release()
        raise Unavailable('The model did not become ready in time')

    def release(self):
        self.model = None
        try:
            _write(self.dir / 'request.json', {'model': None, 'heartbeat': self.clock(), 'pid': os.getpid()})
        except OSError:
            pass

    def ask(self, jpeg_bytes, prompt, timeout, max_tokens=MAX_TOKENS):
        """One photo, one JSON answer. Raises Unavailable on any failure."""
        if self.model is None:
            raise Unavailable('No model acquired')
        payload = {'model': 'gauge-ai-' + self.model, 'temperature': 0, 'max_tokens': int(max_tokens), 'stream': False,
                   'response_format': {'type': 'json_object'},
                   'messages': [{'role': 'user', 'content': [
                       {'type': 'text', 'text': prompt},
                       {'type': 'image_url', 'image_url': {
                           'url': 'data:image/jpeg;base64,' + base64.b64encode(jpeg_bytes).decode('ascii')}}]}]}
        self._beat()
        started = self.clock()
        done = threading.Event()

        def keep_requesting():
            # one answer can take minutes: without this the broker would see a stale request and unload the model
            while not done.wait(self.beat_seconds):
                try:
                    self._beat()
                except OSError:
                    pass
        beater = threading.Thread(target=keep_requesting, name='model-heartbeat', daemon=True)
        beater.start()
        try:
            status, body = http_json('/v1/chat/completions', payload, timeout=max(5, timeout))
        except (URLError, OSError, ValueError) as error:
            raise Unavailable('Model request failed: %s' % type(error).__name__)
        finally:
            done.set()
            beater.join(timeout=2)
            try:
                self._beat()
            except OSError:
                pass
        if status != 200:
            raise Unavailable('Model request returned HTTP %s' % status)
        try:
            choice = body['choices'][0]
            text = choice['message']['content']
        except (KeyError, IndexError, TypeError):
            raise Unavailable('Model answer has no content')
        answer = parse_json(text)
        if answer is None:
            raise Unavailable('Model answer is not JSON' + (' (cut at the token limit)'
                                                             if choice.get('finish_reason') == 'length' else ''))
        return answer, {'seconds': round(self.clock() - started, 2), 'model': 'Qwen3-VL %s' % self.model.upper(),
                        'finish_reason': choice.get('finish_reason'), 'usage': body.get('usage')}


def parse_json(text):
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text.startswith('```'):
        text = text.strip('`')
        text = text[text.find('{'):]
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find('{'), text.rfind('}')
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(text[start:end + 1])
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def main(argv=None):
    import argparse
    import signal
    ap = argparse.ArgumentParser(description='Model broker (run by the boot service)')
    ap.add_argument('--dir', required=True)
    ap.add_argument('--model-root', default=MODEL_ROOT)
    ap.add_argument('--image', default=IMAGE)
    ap.add_argument('--uid', type=int, default=None)
    ap.add_argument('--gid', type=int, default=None)
    args = ap.parse_args(argv)
    flag = {'stop': False}
    signal.signal(signal.SIGTERM, lambda *_: flag.update(stop=True))
    signal.signal(signal.SIGINT, lambda *_: flag.update(stop=True))
    Broker(args.dir, args.model_root, args.image, uid=args.uid, gid=args.gid).serve(lambda: flag['stop'])


if __name__ == '__main__':
    main()
