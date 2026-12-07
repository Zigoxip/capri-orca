import atexit
import http.client
import io
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import wave

import numpy as np


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / 'pet-runtime'
PREFERENCES = ROOT / 'russian-audio.json'
SILERO = RUNTIME / 'silero'
SILERO_VOICES = ('xenia', 'kseniya', 'baya')
VOICES = (*SILERO_VOICES, 'irina', 'qwen-capri')
RECOGNIZERS = ('small', 'turbo', 'turbo-cuda')


def preferences():
    try:
        values = json.loads(PREFERENCES.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return 'irina', 'small'
    if not isinstance(values, dict):
        return 'irina', 'small'
    voice = values.get('voice')
    recognition = values.get('recognition')
    return (voice if voice in VOICES else 'irina',
            recognition if recognition in RECOGNIZERS else 'small')


def wav_bytes(samples, rate):
    output = io.BytesIO()
    with wave.open(output, 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        pcm = (np.clip(samples, -1, 1) * 32767).astype('<i2')
        wav.writeframes(pcm.tobytes())
    return output.getvalue()


class CudaWhisper:
    def __init__(self, directory, model, threads):
        executable = next(directory.rglob('whisper-server.exe'))
        with socket.socket() as address:
            address.bind(('127.0.0.1', 0))
            self.port = address.getsockname()[1]
        self.prefix = '/capri-' + secrets.token_hex(18)
        self.ready = False
        self.guard = subprocess.Popen(
            [sys.executable, '-X', 'utf8', __file__, '--guard-server', str(executable),
             '--model', str(model), '--port', str(self.port), '--host', '127.0.0.1',
             '--request-path', self.prefix, '--language', 'ru', '--no-timestamps',
             '--threads', str(threads)],
            cwd=executable.parent, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        atexit.register(self.close)

    def close(self):
        atexit.unregister(self.close)
        self.guard.stdin.close()
        try:
            self.guard.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.guard.kill()

    def wait_until_ready(self):
        if self.ready and self.guard.poll() is None:
            return
        deadline = time.monotonic() + 12
        while self.guard.poll() is None and time.monotonic() < deadline:
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=0.5)
            try:
                connection.request('GET', self.prefix + '/health')
                response = connection.getresponse()
                if response.status == 200 and json.loads(response.read()).get('status') == 'ok':
                    self.ready = True
                    return
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.15)
        raise OSError('CUDA speech service did not start')

    def transcribe(self, samples, context=0, beam_size=5):
        self.wait_until_ready()
        boundary = secrets.token_hex(16)
        parts = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="audio_ctx"\r\n\r\n'
            f'{context}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="beam_size"\r\n\r\n'
            f'{beam_size}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="phrase.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n'
        ).encode('ascii')
        payload = parts + wav_bytes(samples, 16000) + f'\r\n--{boundary}--\r\n'.encode('ascii')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            connection.request('POST', self.prefix + '/inference', body=payload, headers={
                'Content-Type': 'multipart/form-data; boundary=' + boundary,
            })
            reply = connection.getresponse()
            if reply.status != 200:
                raise OSError(f'CUDA recognizer returned HTTP {reply.status}')
            return json.loads(reply.read())['text'].strip()
        except (http.client.HTTPException, ValueError, KeyError) as error:
            raise OSError('CUDA recognizer returned an invalid response') from error
        finally:
            connection.close()


def guard_server(command):
    """Stop the local server when the voice process closes its control pipe."""
    stopped = threading.Event()

    def watch_parent():
        sys.stdin.buffer.read(1)
        stopped.set()

    server = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        while not stopped.wait(0.2):
            if server.poll() is not None:
                return
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=3)


class Speech:
    def __init__(self, speaker=None, *, resident=False):
        self.speaker = speaker or preferences()[0]
        if self.speaker not in VOICES:
            raise ValueError(f'Unknown Russian voice: {self.speaker}')
        self.model = None
        self.fallback = None
        self.qwen_retry_at = 0.0
        self.resident = resident

    def _load(self):
        if self.speaker == 'qwen-capri':
            from qwen_voice import Client
            return Client(resident=self.resident)
        if self.speaker == 'irina':
            path = str(RUNTIME)
            if path not in sys.path:
                sys.path.insert(0, path)
            from piper import PiperVoice
            return PiperVoice.load(str(RUNTIME / 'ru_RU-irina-medium.onnx'))

        path = str(SILERO / 'python')
        if path not in sys.path:
            sys.path.insert(0, path)
        import torch
        torch.set_num_threads(4)
        model = torch.package.PackageImporter(str(SILERO / 'v5_6_ru.pt')).load_pickle(
            'tts_models', 'model')
        model.to('cpu')
        return model

    def prepare(self):
        if self.model is None:
            self.model = self._load()

    def warm(self):
        if self.speaker == 'qwen-capri':
            try:
                self.prepare()
                self.model.warm()
                print('Qwen voice ready (resident)', file=sys.stderr, flush=True)
            except OSError as error:
                print(f'Qwen voice warmup failed: {error}', file=sys.stderr, flush=True)
                self.qwen_retry_at = time.monotonic() + 60

    def make_wav(self, text):
        self.prepare()
        if self.speaker == 'qwen-capri':
            if time.monotonic() >= self.qwen_retry_at:
                try:
                    return self.model.make_wav(text)
                except OSError as error:
                    print(f'Qwen voice: {error}. Using Xenia for now.', file=sys.stderr, flush=True)
                    self.qwen_retry_at = time.monotonic() + 60
            if self.fallback is None:
                self.fallback = Speech('xenia')
            return self.fallback.make_wav(text)
        if self.speaker == 'irina':
            pcm = io.BytesIO()
            with wave.open(pcm, 'wb') as output:
                self.model.synthesize_wav(text, output)
            return pcm.getvalue()

        rate = 24000
        samples = self.model.apply_tts(text=text, speaker=self.speaker, sample_rate=rate,
                                       put_accent=True, put_yo=True)
        return wav_bytes(samples.detach().cpu().numpy(), rate)


if __name__ == '__main__' and sys.argv[1:2] == ['--guard-server']:
    guard_server(sys.argv[2:])
