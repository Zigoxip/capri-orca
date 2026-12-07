"""Local Russian wake phrases using Vosk's streaming C API."""

import ctypes as ct
import json
import os
from pathlib import Path

RATE = 16000
_BATCH_BYTES = RATE * 2 * 80 // 1000
_LOOKBACK_BYTES = 4 * RATE * 2
_NAME = 'капри'
_PHRASE = ('эй', _NAME)
_RECYCLE_BYTES = 60 * RATE * 2
_MAX_ALTERNATIVE_GAP = 1.85
_NAME_ALTERNATIVE_GAP = 1.45
_NAME_ALONE_ALTERNATIVE_GAP = 0.65
_NAME_PAUSE_S = 0.11
_REQUEST_STARTS = frozenset("""
    где зачем как какая какие какой когда кого кому кто куда откуда почему сколько чем что
    будешь давай можешь сможешь ты хочешь пожалуйста
    включи выключи выведи закрывай закрой запиши запомни найди назови напиши напомни объясни
    останови открывай открой отвечай покажи подскажи поищи посмотри посчитай проверь
    прочитай расскажи скажи сделай сравни спроси убери
""".split())


def _bind(lib, name, result, *args):
    fn = getattr(lib, 'vosk_' + name)
    fn.restype = result
    fn.argtypes = args
    return fn


class WakeModel:
    def __init__(self, root=None):
        root = Path(root) if root is not None else Path(__file__).resolve().with_name('wake-ru')
        dlls = root / 'dll'
        with os.add_dll_directory(str(dlls)):
            lib = ct.CDLL(str(dlls / 'libvosk.dll'))
        ptr, string, integer = ct.c_void_p, ct.c_char_p, ct.c_int
        _bind(lib, 'set_log_level', None, integer)(-1)
        self._model = None
        self._free_model = _bind(lib, 'model_free', None, ptr)
        self.new = _bind(lib, 'recognizer_new', ptr, ptr, ct.c_float)
        self.free = _bind(lib, 'recognizer_free', None, ptr)
        self.set_words = _bind(lib, 'recognizer_set_words', None, ptr, ct.c_bool)
        self.set_partial_words = _bind(lib, 'recognizer_set_partial_words', None, ptr, ct.c_bool)
        self.set_alternatives = _bind(lib, 'recognizer_set_max_alternatives', None, ptr, integer)
        self.accept = _bind(lib, 'recognizer_accept_waveform', integer, ptr, string, integer)
        self.result = _bind(lib, 'recognizer_result', string, ptr)
        self.partial = _bind(lib, 'recognizer_partial_result', string, ptr)
        model_path = str(root / 'vosk-model-small-ru-0.22').encode('utf-8')
        self._model = _bind(lib, 'model_new', ptr, string)(model_path)
        if not self._model:
            raise RuntimeError('could not load the Russian wake model')
        find_word = _bind(lib, 'model_find_word', integer, ptr, string)
        if any(find_word(self._model, word.encode('utf-8')) < 0 for word in _PHRASE):
            raise RuntimeError('the Russian model is missing a wake word')

    def __del__(self):
        if getattr(self, '_model', None):
            self._free_model(self._model)

    def stream(self, sensitivity=0.5):
        return WakeStream(self, min(0.60, max(0.28, 0.52 - 0.24 * sensitivity)))


class WakeStream:
    def __init__(self, model, confidence):
        self.model, self.confidence = model, confidence
        self.decoder = None
        self.pending = bytearray()
        self.ring = bytearray()
        self.bytes_seen = 0
        self.previous = None

    def __enter__(self):
        self._open()
        return self

    def __exit__(self, *_):
        self._close()

    def _open(self):
        self.decoder = self.model.new(self.model._model, RATE)
        if not self.decoder:
            raise RuntimeError('could not start the Russian wake decoder')
        self.model.set_words(self.decoder, True)
        self.model.set_partial_words(self.decoder, True)
        self.model.set_alternatives(self.decoder, 6)

    def _close(self):
        if self.decoder:
            self.model.free(self.decoder)
            self.decoder = None
        self.pending.clear()
        self.ring.clear()
        self.bytes_seen = 0
        self.previous = None

    def discard(self):
        """Forget all audio across a playback or privacy pause."""
        if self.bytes_seen or self.pending:
            self._close()
            self._open()

    def feed(self, chunk):
        """Return only PCM after a verified phrase, or None when still idle."""
        self.pending.extend(chunk)
        while len(self.pending) >= _BATCH_BYTES:
            batch = bytes(self.pending[:_BATCH_BYTES])
            del self.pending[:_BATCH_BYTES]
            self.ring.extend(batch)
            del self.ring[:max(0, len(self.ring) - _LOOKBACK_BYTES)]
            self.bytes_seen += len(batch)
            status = self.model.accept(self.decoder, batch, len(batch))
            if status < 0:
                raise RuntimeError('Russian wake decoder rejected microphone input')
            if status:
                cut = self._final_cut(json.loads(self.model.result(self.decoder)))
            elif self.bytes_seen % (2 * _BATCH_BYTES) == 0:
                words = json.loads(self.model.partial(self.decoder)).get('partial_result', [])
                cut = self._phrase_end(words, self.confidence)
                if cut is None:
                    cut = self._name_end(words, self.confidence)
            else:
                continue

            stable = self.previous is not None and cut is not None and abs(cut - self.previous) <= _BATCH_BYTES
            self.previous = None if status else cut
            if cut is not None and (status or stable):
                offset = cut - (self.bytes_seen - len(self.ring))
                if 0 <= offset <= len(self.ring):
                    return bytes(self.ring[offset:]) + bytes(self.pending)
            if self.bytes_seen >= _RECYCLE_BYTES and (status or self.bytes_seen >= 2 * _RECYCLE_BYTES):
                self.discard()
        return None

    def _final_cut(self, result):
        # A fast "Капри" can rank just below "Каприо". Require an exact phrase among
        # the open-vocabulary hypotheses and close to the best acoustic/language score.
        alternatives = result.get('alternatives', [])
        if not alternatives:
            return None
        best = alternatives[0]['confidence']
        name_cut = None
        for hypothesis in alternatives:
            gap = best - hypothesis['confidence']
            if gap > _MAX_ALTERNATIVE_GAP:
                break
            words = hypothesis.get('result', [])
            cut = self._phrase_end(words)
            if cut is not None:
                return cut
            name_gap = _NAME_ALONE_ALTERNATIVE_GAP if len(words) == 1 else _NAME_ALTERNATIVE_GAP
            if name_cut is None and gap <= name_gap:
                name_cut = self._name_end(words)
        return name_cut

    @staticmethod
    def _phrase_end(words, confidence=None):
        if words and words[0]['word'] in ('ну', 'так'):
            words = words[1:]
        first = words[:2]
        # Keep the full vocabulary in competition. Restricting the grammar to the wake
        # words makes it confidently recognize "Эй, Карина" and other unrelated speech.
        if tuple(word['word'] for word in first) != _PHRASE:
            return None
        if confidence is not None and min(word['conf'] for word in first) < confidence:
            return None
        if not 0.22 <= first[-1]['end'] - first[0]['start'] <= 2.0:
            return None
        return round(first[-1]['end'] * RATE) * 2

    @staticmethod
    def _name_end(words, confidence=None):
        if not words or words[0]['word'] != _NAME:
            return None
        name = words[0]
        if not 0.18 <= name['end'] - name['start'] <= 1.2:
            return None
        if confidence is not None and name['conf'] < max(confidence, 0.55):
            return None
        if len(words) == 1:
            # A partial result like "Капри" may grow into "Капри сидит...".
            if confidence is not None:
                return None
        else:
            following = words[1]
            pause = following['start'] - name['end']
            if pause < _NAME_PAUSE_S and following['word'] not in _REQUEST_STARTS:
                return None
        return round(name['end'] * RATE) * 2
