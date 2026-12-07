"""Temporary keyboard signals on the AJAZZ AK820MAX USB lighting interface."""

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import json
from pathlib import Path
from time import monotonic
from uuid import UUID

import _winapi as win


ROOT = Path(__file__).resolve().parent
SETTINGS = ROOT / 'config-synaps' / 'ajazz-lighting.json'
RECOVERY = ROOT / 'run' / 'ajazz-lighting-recovery.json'
DEVICE_ID = '#vid_0c45&pid_80b1&mi_02#'
REPORT_BYTES = 65
EFFECT_BYTES = 16
GET_EFFECT = 0x13
SET_EFFECT = 0x23
BREATHING = 7
FALLING_SNOW = 5
SIGNALS = {
    'needs_you': (BREATHING, bytes.fromhex('ff1438'), 4, 4),
    'speaking': (FALLING_SNOW, bytes.fromhex('b80e2a'), 5, 5),
}
POLL_INTERVAL = 0.2
SPEECH_HOLD = 0.8

HID_GUID = (c.c_ubyte * 16).from_buffer_copy(UUID('4d1e55b2-f16f-11cf-88cb-001111000030').bytes_le)
devices = c.WinDLL('cfgmgr32')
devices.CM_Get_Device_Interface_List_SizeW.argtypes = [c.POINTER(w.ULONG), w.LPVOID, w.LPCWSTR, w.ULONG]
devices.CM_Get_Device_Interface_List_SizeW.restype = w.ULONG
devices.CM_Get_Device_Interface_ListW.argtypes = [w.LPVOID, w.LPCWSTR, w.LPWSTR, w.ULONG, w.ULONG]
devices.CM_Get_Device_Interface_ListW.restype = w.ULONG
hid = c.WinDLL('hid')
hid.HidD_GetPreparsedData.argtypes = [w.HANDLE, c.POINTER(c.c_void_p)]
hid.HidD_GetPreparsedData.restype = c.c_ubyte
hid.HidD_FreePreparsedData.argtypes = [c.c_void_p]
hid.HidP_GetCaps.argtypes = [c.c_void_p, c.POINTER(w.USHORT)]
hid.HidP_GetCaps.restype = c.c_long


def keyboard_path():
    length = w.ULONG()
    if devices.CM_Get_Device_Interface_List_SizeW(c.byref(length), c.byref(HID_GUID), None, 0):
        raise OSError('Cannot enumerate HID interfaces')
    paths = c.create_unicode_buffer(length.value)
    if devices.CM_Get_Device_Interface_ListW(c.byref(HID_GUID), None, paths, length.value, 0):
        raise OSError('Cannot read HID interfaces')
    matching = [path for path in paths[:].split('\0') if DEVICE_ID in path.casefold()]
    if len(matching) != 1:
        raise ConnectionError('Expected one connected AK820MAX USB lighting interface')
    return matching[0]


def transferred(operation, error, deadline):
    if error == win.ERROR_IO_PENDING:
        timeout = max(0, round((deadline - monotonic()) * 1000))
        if win.WaitForSingleObject(operation.event, timeout) == win.WAIT_TIMEOUT:
            operation.cancel()
            operation.GetOverlappedResult(True)
            raise TimeoutError('AK820MAX lighting command timed out')
    count, error = operation.GetOverlappedResult(True)
    if error:
        raise c.WinError(error)
    return count


class Keyboard:
    def __init__(self):
        self.path = keyboard_path()
        self.handle = win.CreateFile(self.path, win.GENERIC_READ | win.GENERIC_WRITE, 3, 0,
                                     win.OPEN_EXISTING, win.FILE_FLAG_OVERLAPPED, 0)
        try:
            self.check_interface()
        except BaseException:
            win.CloseHandle(self.handle)
            raise

    def check_interface(self):
        descriptor = c.c_void_p()
        if not hid.HidD_GetPreparsedData(self.handle, c.byref(descriptor)):
            raise OSError('Cannot read AK820MAX HID descriptor')
        try:
            caps = (w.USHORT * 32)()
            if (hid.HidP_GetCaps(descriptor, caps) != 0x110000
                    or list(caps[:5]) != [0x61, 0xFF68, REPORT_BYTES, REPORT_BYTES, 0]):
                raise OSError('AK820MAX interface does not match the USB lighting format')
        finally:
            hid.HidD_FreePreparsedData(descriptor)

    def exchange(self, command, body=b''):
        # The Windows HID buffer starts with report ID zero.
        prefix = bytes((0, 0xAA, command, EFFECT_BYTES, 0, 0, 0, 1, 0))
        request = (prefix + body).ljust(REPORT_BYTES, b'\0')
        deadline = monotonic() + 0.8
        if transferred(*win.WriteFile(self.handle, request, overlapped=True), deadline) != REPORT_BYTES:
            raise OSError('Incomplete AK820MAX lighting report')
        expected = bytes((0, 0x55, command))
        while monotonic() < deadline:
            response, error = win.ReadFile(self.handle, REPORT_BYTES, overlapped=True)
            count = transferred(response, error, deadline)
            packet = response.getbuffer()[:count]
            if count == REPORT_BYTES and packet.startswith(expected):
                return packet[9:9 + EFFECT_BYTES]
        raise TimeoutError('AK820MAX lighting response missing')

    def read_effect(self):
        return self.exchange(GET_EFFECT)

    def set_effect(self, effect):
        if len(effect) != EFFECT_BYTES:
            raise ValueError('Invalid AK820MAX effect')
        body = bytearray(effect)
        body[4] = 255
        body[14:16] = b'\xAA\x55'
        self.exchange(SET_EFFECT, body)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        win.CloseHandle(self.handle)


def comparable_effect(effect):
    # This revision returns white from GET_EFFECT even with a custom color lit.
    return effect[0], effect[9:14]


def signal_effect(original, signal):
    mode, rgb, brightness, speed = SIGNALS[signal]
    effect = bytearray(original)
    effect[0] = mode
    effect[1:4] = rgb
    effect[8] = 0
    effect[9:14] = bytes((brightness, speed, 0, 0, 0))
    return bytes(effect)


@dataclass(frozen=True)
class SavedEffect:
    path: str
    original: bytes
    temporary: bytes

    def save(self, target):
        pending = target.with_suffix('.tmp')
        pending.write_text(json.dumps({
            'path': self.path, 'original': self.original.hex(), 'temporary': self.temporary.hex(),
        }), encoding='utf-8')
        pending.replace(target)

    @classmethod
    def load(cls, source):
        try:
            data = json.loads(source.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        path = data['path']
        original, temporary = bytes.fromhex(data['original']), bytes.fromhex(data['temporary'])
        if DEVICE_ID not in path.casefold() or len(original) != EFFECT_BYTES or len(temporary) != EFFECT_BYTES:
            raise ValueError('Invalid AK820MAX lighting recovery record')
        return cls(path, original, temporary)


class Lighting:
    def __init__(self, recovery=RECOVERY):
        self.recovery = recovery
        self.active = None

    def set_signal(self, requested, idle_color=None):
        next_signal = (requested, idle_color) if requested else None
        if self.active == next_signal and (requested or not self.recovery.exists()):
            return False
        with Keyboard() as keyboard:
            self.restore(keyboard)
            self.active = None
            if requested is None:
                return True
            original = bytearray(keyboard.read_effect())
            if idle_color is not None:
                original[1:4], original[8] = idle_color
            temporary = signal_effect(original, requested)
            original = bytes(original)
            SavedEffect(keyboard.path, original, temporary).save(self.recovery)
            try:
                keyboard.set_effect(temporary)
                applied = keyboard.read_effect()
                if comparable_effect(applied) != comparable_effect(temporary):
                    raise RuntimeError('AK820MAX did not confirm the requested lighting settings')
            except (OSError, RuntimeError):
                keyboard.set_effect(original)
                if comparable_effect(keyboard.read_effect()) == comparable_effect(original):
                    self.recovery.unlink(missing_ok=True)
                raise
            self.active = next_signal
            return True

    def restore(self, keyboard):
        saved = SavedEffect.load(self.recovery)
        if saved is None:
            return
        if saved.path.casefold() != keyboard.path.casefold():
            raise ConnectionError('Original AK820MAX USB interface is unavailable')
        live = comparable_effect(keyboard.read_effect())
        if live == comparable_effect(saved.temporary):
            keyboard.set_effect(saved.original)
            if comparable_effect(keyboard.read_effect()) != comparable_effect(saved.original):
                raise RuntimeError('AK820MAX did not restore the original lighting')
        self.recovery.unlink(missing_ok=True)


def settings():
    try:
        config = json.loads(SETTINGS.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return False, None
    if not isinstance(config, dict):
        raise ValueError('Invalid AJAZZ lighting settings')
    if config.get('enabled') is not True:
        return False, None
    idle_hex = config.get('idle_color')
    if idle_hex is None:
        return True, None
    idle_rgb = bytes.fromhex(idle_hex.removeprefix('#'))
    color_mode = config.get('idle_color_mode', 0)
    if len(idle_rgb) != 3 or type(color_mode) is not int or color_mode not in (0, 1):
        raise ValueError('Invalid AJAZZ idle color')
    return True, (idle_rgb, color_mode)


def requested_signal(state, orca_notice, speaking):
    session = state.get('session') or {}
    if state.get('mood') == 'needs_you' or session.get('mood') == 'needs_you' or orca_notice:
        return 'needs_you'
    if speaking:
        return 'speaking'
    return None


def watch_lighting(avatar, orca_notice, playing, stopped, log):
    lighting = Lighting()
    hold_speech_until = 0
    previous_error = None
    was_enabled = False
    try:
        while not stopped.is_set():
            delay = 1
            try:
                enabled, idle_color = settings()
                if enabled and not was_enabled:
                    log('AJAZZ keyboard lighting enabled')
                was_enabled = enabled
                signal = None
                if enabled:
                    try:
                        state = json.loads(avatar('state'))
                    except (OSError, ValueError, RuntimeError):
                        state = {}
                    if playing.is_set() or (state.get('voice') or {}).get('speaking'):
                        hold_speech_until = monotonic() + SPEECH_HOLD
                    signal = requested_signal(state, orca_notice(), monotonic() < hold_speech_until)
                    delay = POLL_INTERVAL
                else:
                    hold_speech_until = 0
                if lighting.set_signal(signal, idle_color):
                    log(f'AJAZZ keyboard lighting {"applied " + signal if signal else "restored"}')
                previous_error = None
            except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
                failure = str(error)
                if failure != previous_error:
                    log('AJAZZ keyboard lighting: ' + failure)
                previous_error = failure
                delay = 2
            stopped.wait(delay)
    finally:
        try:
            lighting.set_signal(None)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            log(f'AJAZZ lighting restore deferred ({type(error).__name__})')
