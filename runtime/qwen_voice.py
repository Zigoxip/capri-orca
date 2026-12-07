from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import wave


ROOT = Path(__file__).resolve().parent
QWEN = ROOT / 'pet-runtime' / 'qwen'
DESIGN = QWEN / 'models' / 'design'
BASE = QWEN / 'models' / 'base'
REFERENCE = QWEN / 'reference.wav'
REFERENCE_TEXT = QWEN / 'reference.txt'
VOICE_PROMPT = QWEN / 'voice-prompt.safetensors'
IDLE_SECONDS = 5 * 60
DESIGN_TEXT = (
    'Эй, чумба! Наконец-то ты меня позвал. Дай секунду, гляну, где застрял Кодекс. '
    'О, так вот в чём дело! Ну что, разберёмся?'
)
STYLE = (
    'Original young adult woman, fluent native conversational Russian, clear everyday pronunciation. '
    'Her voice has a warm, slightly raspy middle register and an audible mischievous smile. '
    'Streetwise, quick-witted, casually confident, teasing but affectionate. Make the greeting '
    'bright and spontaneous, then lower the pitch as if sharing a discovery with a friend. '
    'Lively shifts in pitch and rhythm, natural micro-pauses, quick but never rushed. '
    'Intimate conversational delivery at a desk, clean dry studio audio, no effects, no music. '
    'Avoid a formal narrator cadence, exaggerated cartoon squeaks or breathy whispering.'
)
PREVIEW = 'Чумба, ты звал? Я здесь. Сейчас гляну, что у тебя со сборкой.'
CHECKS = (
    'Эй, чумба. Я на связи.',
    PREVIEW,
    'Сборка споткнулась на последнем тесте. Хочешь, разберёмся, что там произошло?',
)


def runtime():
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['TRANSFORMERS_OFFLINE'] = '1'
    for location in (ROOT, QWEN / 'python', QWEN / 'fast', QWEN / 'sox-pure'):
        if str(location) not in sys.path:
            sys.path.insert(0, str(location))
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError('Qwen voice requires the local NVIDIA GPU')
    torch.set_num_threads(4)
    return torch


def memory_usage(torch):
    import psutil
    torch.cuda.synchronize()
    return {'allocated_mib': round(torch.cuda.memory_allocated() / (1024**2)),
            'reserved_mib': round(torch.cuda.memory_reserved() / (1024**2)),
            'peak_mib': round(torch.cuda.max_memory_reserved() / (1024**2)),
            'ram_mib': round(psutil.Process().memory_info().rss / (1024**2))}


def load_original(path, torch):
    from qwen_tts import Qwen3TTSModel
    return Qwen3TTSModel.from_pretrained(
        str(path), device_map='cuda:0', dtype=torch.bfloat16,
        attn_implementation='sdpa', local_files_only=True,
    )


def encode(samples, rate):
    import numpy as np
    from russian_audio import wav_bytes
    data = np.asarray(samples, dtype=np.float32).reshape(-1)
    if len(data) < rate // 4 or not np.isfinite(data).all() or np.abs(data).max() < 0.015:
        raise ValueError('Qwen produced no usable speech')
    return wav_bytes(data, rate)


def design_voice():
    torch = runtime()
    torch.manual_seed(2617)
    torch.cuda.reset_peak_memory_stats()
    start = time.monotonic()
    design = load_original(DESIGN, torch)
    ready = time.monotonic()
    waves, rate = design.generate_voice_design(
        text=DESIGN_TEXT, language='Russian', instruct=STYLE, max_new_tokens=340,
    )
    REFERENCE.write_bytes(encode(waves[0], rate))
    REFERENCE_TEXT.write_text(DESIGN_TEXT, encoding='utf-8')
    print(json.dumps({'device': torch.cuda.get_device_name(),
                      'design_load_s': round(ready-start, 2),
                      'design_synthesis_s': round(time.monotonic()-ready, 2),
                      'reference_s': round(len(waves[0])/rate, 2),
                      **memory_usage(torch)}, ensure_ascii=False), flush=True)


def cache_reference():
    torch = runtime()
    import soundfile as sf
    from safetensors.torch import save_file

    original = load_original(BASE, torch)
    samples, rate = sf.read(str(REFERENCE), dtype='float32')
    text = REFERENCE_TEXT.read_text(encoding='utf-8')
    item, = original.create_voice_clone_prompt(
        ref_audio=(samples, rate), ref_text=text, x_vector_only_mode=False,
    )
    pending = VOICE_PROMPT.with_suffix('.pending')
    save_file({'ref_code': item.ref_code.cpu().contiguous(),
               'ref_spk_embedding': item.ref_spk_embedding.cpu().contiguous()},
              str(pending), metadata={'ref_text': text})
    pending.replace(VOICE_PROMPT)


class Renderer:
    def __init__(self):
        self.torch = runtime()
        from faster_qwen3_tts import FasterQwen3TTS
        from qwen_tts.inference.qwen3_tts_model import VoiceClonePromptItem
        from safetensors import safe_open

        self.tts = FasterQwen3TTS.from_pretrained(
            str(BASE), device='cuda:0', dtype=self.torch.bfloat16,
            attn_implementation='sdpa', max_seq_len=768,
        )
        with safe_open(str(VOICE_PROMPT), framework='pt', device=0) as cached:
            self.prompt = [VoiceClonePromptItem(
                ref_code=cached.get_tensor('ref_code'),
                ref_spk_embedding=cached.get_tensor('ref_spk_embedding'),
                x_vector_only_mode=False, icl_mode=True,
                ref_text=cached.metadata()['ref_text'],
            )]

    def render(self, text):
        limit = min(440, max(100, 45 + len(text)))
        waves, rate = self.tts.generate_voice_clone(
            text=text, language='Russian', voice_clone_prompt=self.prompt,
            max_new_tokens=limit, temperature=0.8,
            repetition_penalty=1.08, non_streaming_mode=True,
        )
        return encode(waves[0], rate)


def benchmark():
    torch = runtime()
    torch.cuda.reset_peak_memory_stats()
    begin = time.monotonic()
    model = Renderer()
    loaded = time.monotonic()
    results = []
    for text in CHECKS:
        started = time.monotonic()
        result = model.render(text)
        with wave.open(io.BytesIO(result), 'rb') as wav:
            duration = wav.getnframes() / wav.getframerate()
        results.append({'generate_s': round(time.monotonic() - started, 2),
                        'audio_s': round(duration, 2), **memory_usage(torch)})
        if text == PREVIEW:
            folder = ROOT / 'Voice Samples'
            folder.mkdir(exist_ok=True)
            (folder / 'qwen-capri-fast.wav').write_bytes(result)
    print(json.dumps({'load_s': round(loaded-begin, 2), 'requests': results}), flush=True)


def requests(resident=False):
    import ctypes
    from ctypes import wintypes
    import msvcrt

    # A blocked stdin reader holds Python's stream lock while PyTorch imports.
    # Poll the Windows pipe before reading so initialization can inspect stdin.
    peek = ctypes.WinDLL('kernel32').PeekNamedPipe
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                     dword_pointer, dword_pointer, dword_pointer)
    peek.restype = wintypes.BOOL
    pipe = msvcrt.get_osfhandle(sys.stdin.fileno())
    available = wintypes.DWORD()
    while True:
        deadline = None if resident else time.monotonic() + IDLE_SECONDS
        while deadline is None or time.monotonic() < deadline:
            if not peek(pipe, None, 0, None, ctypes.byref(available), None):
                return
            if available.value:
                break
            time.sleep(0.05)
        else:
            return
        line = sys.stdin.buffer.readline()
        if not line:
            return
        yield line


def serve(resident=False):
    wire = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        engine = None
        for line in requests(resident):
            try:
                request = json.loads(line)
                if request.get('warmup') is True:
                    if engine is None:
                        engine = Renderer()
                        engine.render('На связи.')
                    wire.write(b'QWEN READY\n')
                    wire.flush()
                    continue
                text = request['text']
                if not isinstance(text, str) or not text.strip() or len(text) > 600:
                    raise ValueError('Invalid speech request')
                if engine is None:
                    engine = Renderer()
                wav = engine.render(text)
                wire.write(f'QWEN {len(wav)}\n'.encode('ascii'))
                wire.write(wav)
                wire.flush()
            except Exception as error:
                print(f'Qwen voice: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
                wire.write(b'QWEN 0\n')
                wire.flush()
                return


class Client:
    def __init__(self, resident=False):
        self.worker = None
        self.lock = threading.Lock()
        self.resident = resident

    def _start(self):
        for file in (BASE / 'model.safetensors', VOICE_PROMPT):
            if not file.is_file():
                raise FileNotFoundError(file)
        args = [sys.executable, '-X', 'utf8', '-u', __file__, 'serve']
        if self.resident:
            args.append('--resident')
        self.worker = subprocess.Popen(
            args,
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def _stop(self):
        worker = self.worker
        self.worker = None
        if worker is not None:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
            worker.stdin.close()
            worker.stdout.close()

    def warm(self):
        self._request({'warmup': True})

    def make_wav(self, text):
        return self._request({'text': text})

    def _request(self, request):
        warmup = request.get('warmup') is True
        with self.lock:
            cold = self.worker is None or self.worker.poll() is not None
            if cold:
                self._stop()
                self._start()
            worker = self.worker
            response = queue.Queue(maxsize=1)

            def read_reply():
                try:
                    for _ in range(50):
                        line = worker.stdout.readline(4096)
                        if line.startswith(b'QWEN ') or not line:
                            break
                    if not line.startswith(b'QWEN '):
                        raise OSError('Qwen sent no audio response')
                    if warmup:
                        if line != b'QWEN READY\n':
                            raise OSError('Qwen did not finish warming up')
                        response.put(None)
                        return
                    size = int(line[5:])
                    if not 44 <= size <= 4800000:
                        raise OSError('Qwen did not render the phrase')
                    data = worker.stdout.read(size)
                    if len(data) != size or not data.startswith(b'RIFF'):
                        raise OSError('Qwen sent an incomplete audio response')
                    response.put(data)
                except (OSError, ValueError) as error:
                    response.put(OSError(str(error)))

            try:
                worker.stdin.write((json.dumps(request) + '\n').encode('utf-8'))
                worker.stdin.flush()
                threading.Thread(target=read_reply, daemon=True).start()
                result = response.get(timeout=50 if cold else 12)
                if isinstance(result, OSError):
                    raise result
                return result
            except (OSError, queue.Empty) as error:
                self._stop()
                raise OSError('Qwen voice was unavailable for this phrase') from error


if __name__ == '__main__':
    if sys.argv[1:] == ['design']:
        design_voice()
    elif sys.argv[1:] == ['cache-reference']:
        cache_reference()
    elif sys.argv[1:] == ['benchmark']:
        benchmark()
    elif sys.argv[1:] in (['serve'], ['serve', '--resident']):
        serve(resident='--resident' in sys.argv[2:])
