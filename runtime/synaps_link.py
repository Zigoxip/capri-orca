import base64
import ctypes as c
from ctypes import wintypes as w
import hashlib
import json
import msvcrt
from pathlib import Path
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parent
SYNAPS = ROOT / 'synaps' / 'synaps.exe'
BASE = ROOT / 'synaps-data'
ALERT_PROFILE = 'capri-alerts'
HIDDEN = subprocess.CREATE_NO_WINDOW


def cli(env, *args, timeout=8):
    return subprocess.run([str(SYNAPS), *args], env=env, cwd=ROOT, capture_output=True,
                          timeout=timeout, creationflags=HIDDEN, check=True)


def session_info(env):
    data = json.loads(cli(env, 'daemon', 'sessions', '--json').stdout)
    sessions = data['sessions'] if isinstance(data, dict) else data
    for item in sessions:
        if item.get('name') == 'capri':
            return item
    raise RuntimeError('Capri has no attached Synaps session')


def ensure_alert_daemon(env):
    run = Path(env['SYNAPS_BASE_DIR']) / 'run'
    if (run / f'daemon-{ALERT_PROFILE}.json').exists():
        try:
            cli(env, 'daemon', '--profile', ALERT_PROFILE, 'status', timeout=3)
            return
        except subprocess.CalledProcessError:
            pass
    subprocess.Popen([str(SYNAPS), 'daemon', '--profile', ALERT_PROFILE, '--detach'],
                     env=env, cwd=ROOT, creationflags=HIDDEN, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(0.25)
        try:
            cli(env, 'daemon', '--profile', ALERT_PROFILE, 'status', timeout=3)
            return
        except subprocess.CalledProcessError:
            continue
    raise RuntimeError('Synaps notification daemon did not start')


class Connection:
    def __init__(self, base, profile=None, stopped=None, *, tail_items=1):
        self.stopped = stopped
        self.tail_items = tail_items
        suffix = '' if profile is None else '-' + profile
        run = Path(base) / 'run'
        record = json.loads((run / f'daemon{suffix}.json').read_text(encoding='utf-8'))
        path = (run / f'daemon{suffix}.sock').absolute()
        key = str(path.parent.resolve() / path.name).lower().removeprefix('\\\\?\\')
        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]
        pipe = r'\\.\pipe\synaps-daemon-' + digest
        self.file = open(pipe, 'r+b', buffering=0)
        self.handle = msvcrt.get_osfhandle(self.file.fileno())
        self.buffer = bytearray()
        kernel = c.WinDLL('kernel32', use_last_error=True)
        check_pid = kernel.GetNamedPipeServerProcessId
        check_pid.argtypes = [w.HANDLE, c.POINTER(w.ULONG)]
        self.peek = kernel.PeekNamedPipe
        self.peek.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, c.POINTER(w.DWORD),
                              c.POINTER(w.DWORD), c.POINTER(w.DWORD)]
        pid = w.ULONG()
        if not check_pid(self.handle, c.byref(pid)) or pid.value != record['pid']:
            self.file.close()
            raise RuntimeError('Synaps named pipe did not match the local daemon')

    def __enter__(self):
        try:
            self.send(type='hello', protocol_version=3, cwd=str(ROOT),
                      client_version='0.12.0', client={
                          'kind': 'attach', 'terminal': None, 'instance': str(uuid.uuid4()),
                          'history': 'digest', 'tail_items': self.tail_items, 'capabilities': {},
                          'name': 'capri-bridge',
                      })
            self.receive_type('welcome')
            return self
        except BaseException:
            self.file.close()
            raise

    def __exit__(self, *_):
        self.file.close()

    def send(self, **frame):
        remaining = memoryview((json.dumps(frame, ensure_ascii=False) + '\n').encode('utf-8'))
        while remaining:
            if self.stopped is not None and self.stopped.is_set():
                raise RuntimeError('Synaps request cancelled')
            sent = self.file.write(remaining)
            if not sent:
                raise RuntimeError('Synaps pipe closed before writing')
            remaining = remaining[sent:]

    def receive(self, deadline):
        available = w.DWORD()
        while time.monotonic() < deadline:
            if self.stopped is not None and self.stopped.is_set():
                raise RuntimeError('Synaps request cancelled')
            end = self.buffer.find(b'\n')
            if end >= 0:
                line = self.buffer[:end]
                del self.buffer[:end + 1]
                return json.loads(line)
            if not self.peek(self.handle, None, 0, None, c.byref(available), None):
                raise OSError(c.get_last_error(), 'Synaps pipe disconnected')
            if available.value:
                self.buffer.extend(self.file.read(min(available.value, 65536)))
                if len(self.buffer) > 64 * 1024 * 1024:
                    raise RuntimeError('Synaps response exceeded its frame limit')
            else:
                time.sleep(0.02)
        raise TimeoutError('Synaps did not respond in time')

    def receive_type(self, kind, timeout=12):
        deadline = time.monotonic() + timeout
        while True:
            frame = self.receive(deadline)
            actual = frame['type']
            if actual == kind:
                return frame
            if actual in ('refused', 'error', 'bye'):
                raise RuntimeError('Synaps refused the connection or attachment')

    def command(self, session_id, cmd, **fields):
        self.send(type='cmd', session_id=session_id, cmd={'cmd': cmd, **fields})

    def turn(self, session_id, text, attachments=None, *, timeout=55):
        self.command(session_id, 'submit', text=text, attachments=attachments or [])
        deadline = time.monotonic() + timeout
        answer = []
        made_turn = False
        while True:
            frame = self.receive(deadline)
            if frame['type'] in ('refused', 'error', 'bye'):
                raise RuntimeError('Synaps refused the request')
            if frame['type'] != 'event':
                continue
            event = frame['event']
            code = event['ev']
            if code == 'turn_started':
                made_turn = True
            if code in ('refused', 'aborted', 'prompt'):
                reason = event.get('reason') or code
                raise RuntimeError(f'Synaps did not complete the request: {reason}')
            if code == 'stream':
                stream = event['event']
                if stream.get('llm') == 'response_reset':
                    answer.clear()
                elif stream.get('llm') == 'text':
                    answer.append(stream['text'])
                if stream.get('session') == 'error':
                    raise RuntimeError(stream.get('message', 'Synaps turn failed'))
            if code == 'idle' and made_turn:
                reply = ' '.join(''.join(answer).split())
                if not reply:
                    raise RuntimeError('Synaps returned no text')
                return reply


def recent_display(env, session_id, stopped=None):
    with Connection(env['SYNAPS_BASE_DIR'], stopped=stopped, tail_items=18) as client:
        client.send(type='attach', attach='existing', session_id=session_id, mode='observe')
        snapshot = client.receive_type('attached')
        return snapshot['display_tail']['items']


def ask_temporary(env, model, persona, text, attachments=None, stopped=None, *, timeout=55):
    ensure_alert_daemon(env)
    with Connection(env['SYNAPS_BASE_DIR'], ALERT_PROFILE, stopped) as client:
        client.send(type='attach', attach='create', mode='mirror', owned={},
                    config={'model_override': model, 'system': persona, 'cwd': str(ROOT),
                            'persist': False, 'await_extensions': False})
        snapshot = client.receive_type('attached')
        return client.turn(snapshot['meta']['id'], text, attachments, timeout=timeout)


def image_blocks(path, text):
    image = path.read_bytes()
    if not image or len(image) > (7 * 1024 * 1024) // 2:
        raise RuntimeError('Capture exceeds the Synaps image limit')
    media_type = 'image/png' if path.suffix.casefold() == '.png' else 'image/jpeg'
    return [
        {'type': 'text', 'text': text},
        {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type,
                                     'data': base64.b64encode(image).decode('ascii')}},
    ]


def submit_capture(env, path, stopped=None):
    meta = session_info(env)
    if meta.get('busy') or meta.get('awaiting_input'):
        raise RuntimeError('The Capri session is busy')
    prompt = 'Что скажешь?'
    with Connection(env['SYNAPS_BASE_DIR'], stopped=stopped) as client:
        client.send(type='attach', attach='existing', session_id=meta['id'], mode='mirror')
        snapshot = client.receive_type('attached')
        if snapshot['streaming'] or snapshot['pending_prompts']:
            raise RuntimeError('The Capri session is busy')
        return client.turn(snapshot['meta']['id'], prompt, image_blocks(path, prompt))
