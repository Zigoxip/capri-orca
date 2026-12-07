"""Use the local Marstek Monitor service for telemetry and mains changes."""

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from queue import Full
import sys
from time import monotonic

import _winapi as win


ROOT = Path(__file__).resolve().parent
PIPE = r'\\.\pipe\MarstekMonitor.Status'
REQUEST = b'{"Diagnostics":false}\n'
PIPE_TIMEOUT = 2.5
MAX_REPLY = 1024 * 1024
ALERT_INTERVAL = 5
SETTINGS = ROOT / 'config-synaps' / 'marstek.json'
MIN_BATTERY_WATTS = 10
INVERTER_MODES = {0: 'ожидание', 1: 'простой', 2: 'заряд', 3: 'разряд',
                  4: 'резерв', 5: 'обновление', 6: 'сквозное питание'}

scm = c.WinDLL('advapi32', use_last_error=True)
scm.OpenSCManagerW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
scm.OpenSCManagerW.restype = w.HANDLE
scm.OpenServiceW.argtypes = [w.HANDLE, w.LPCWSTR, w.DWORD]
scm.OpenServiceW.restype = w.HANDLE
scm.CloseServiceHandle.argtypes = [w.HANDLE]
scm.QueryServiceStatusEx.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD)]
pipe_server_pid = c.WinDLL('kernel32', use_last_error=True).GetNamedPipeServerProcessId
pipe_server_pid.argtypes = [w.HANDLE, c.POINTER(w.ULONG)]


def service_pid():
    manager = scm.OpenSCManagerW(None, None, 1)  # SC_MANAGER_CONNECT
    if not manager:
        raise c.WinError(c.get_last_error())
    try:
        service = scm.OpenServiceW(manager, 'MarstekMonitor', 4)  # SERVICE_QUERY_STATUS
        if not service:
            raise c.WinError(c.get_last_error())
        try:
            status, required = (w.DWORD * 9)(), w.DWORD()
            if not scm.QueryServiceStatusEx(service, 0, status, c.sizeof(status), c.byref(required)):
                raise c.WinError(c.get_last_error())
            if not status[7]:  # SERVICE_STATUS_PROCESS.dwProcessId
                raise ConnectionError('Marstek Monitor service is stopped')
            return status[7]
        finally:
            scm.CloseServiceHandle(service)
    finally:
        scm.CloseServiceHandle(manager)


def remaining_ms(deadline):
    return max(0, round((deadline - monotonic()) * 1000))


def complete_io(operation, error, deadline):
    if error == win.ERROR_IO_PENDING:
        if win.WaitForSingleObject(operation.event, remaining_ms(deadline)) == win.WAIT_TIMEOUT:
            operation.cancel()
            operation.GetOverlappedResult(True)
            raise TimeoutError('Marstek Monitor pipe timed out')
    count, error = operation.GetOverlappedResult(True)
    if error:
        raise c.WinError(error)
    return count


def read_state():
    deadline = monotonic() + PIPE_TIMEOUT
    while True:
        try:
            # Ask for identification only so the pipe peer cannot impersonate the user.
            security_identification = 0x00110000
            handle = win.CreateFile(PIPE, win.GENERIC_READ | win.GENERIC_WRITE, 0, 0,
                                    win.OPEN_EXISTING, win.FILE_FLAG_OVERLAPPED | security_identification, 0)
            break
        except OSError as error:
            if error.winerror != win.ERROR_PIPE_BUSY or not remaining_ms(deadline):
                raise
            win.WaitNamedPipe(PIPE, remaining_ms(deadline))

    try:
        pid = w.ULONG()
        if not pipe_server_pid(handle, c.byref(pid)) or pid.value != service_pid():
            raise PermissionError('Marstek Monitor pipe does not belong to its Windows service')
        write, error = win.WriteFile(handle, REQUEST, overlapped=True)
        if complete_io(write, error, deadline) != len(REQUEST):
            raise OSError('Marstek Monitor pipe write was incomplete')
        line = bytearray()
        while len(line) < MAX_REPLY and remaining_ms(deadline):
            read, error = win.ReadFile(handle, 65536, overlapped=True)
            if not complete_io(read, error, deadline):
                break
            line.extend(read.getbuffer())
            if b'\n' in line:
                reply = json.loads(line.split(b'\n', 1)[0])
                state = reply.get('State') if isinstance(reply, dict) else None
                if not isinstance(state, dict) or type(state.get('Enabled')) is not bool:
                    raise ValueError('Marstek Monitor returned an invalid state')
                return state
        raise ValueError('Marstek Monitor returned an incomplete snapshot')
    finally:
        win.CloseHandle(handle)


def read_time(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


class RegisterSnapshot:
    """Decode the same Venus E v3 registers used by Marstek Monitor."""

    def __init__(self, words, now):
        self.words = words
        self.now = now

    def number(self, address, scale=1, *, signed=False):
        register = self.words.get(str(address), {})
        expires = read_time(register.get('ExpiresAt'))
        value = register.get('Value')
        if expires is None or expires < self.now or type(value) is not int or not 0 <= value <= 65535:
            return None
        if signed and value >= 32768:
            value -= 65536
        return value if scale == 1 else value / scale


@dataclass(frozen=True)
class MainsChange:
    id: str
    available: bool
    voltage: float
    at: datetime

    def alert(self):
        title = 'Свет вернулся, чумба.' if self.available else 'Свет отрубило, чумба.'
        voltage = f'{self.voltage:g}'.replace('.', ',')
        return f'{title} На сетевом входе {voltage} В.'


def mains_changes(state):
    for event in state.get('MainsChanges', []):
        at = read_time(event.get('At'))
        key, kind, voltage = event.get('Id'), event.get('State'), event.get('Voltage')
        if (at is not None and isinstance(key, str) and key and kind in (0, 1)
                and isinstance(voltage, (int, float)) and 0 <= voltage <= 350):
            yield MainsChange(key, kind == 1, voltage, at)


def forecast_settings():
    try:
        values = json.loads(SETTINGS.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        values = {}
    if not isinstance(values, dict):
        values = {}
    capacity = values.get('battery_capacity_wh', 5120)
    if type(capacity) not in (int, float) or not 0 < capacity < 1_000_000:
        capacity = 5120
    reserve = values.get('reserve_percent', 12)
    if path := values.get('forecast_path'):
        try:
            reserve = json.loads(Path(path).read_text(encoding='utf-8-sig')).get('ReservePercent', reserve)
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    if type(reserve) is not int or not 0 <= reserve < 100:
        reserve = 12
    return capacity, reserve


def battery_forecast(state, charge, power, mains, now):
    capacity, reserve = forecast_settings()
    result = {'reserve_percent': reserve, 'minutes_to_reserve': None, 'minutes_to_full': None}
    if charge is None:
        return result
    if mains and charge == 100:
        result['minutes_to_full'] = 0
    if power is None or abs(power) < MIN_BATTERY_WATTS:
        return result

    # Match the monitor's two-minute average for the current direction.
    direction = 1 if power > 0 else -1
    start = now - timedelta(minutes=2)
    samples = []
    for entry in state.get('BatterySamples', []):
        at, watts = read_time(entry.get('At')), entry.get('Watts')
        if (at is not None and start <= at <= now and isinstance(watts, (int, float))
                and direction * watts >= MIN_BATTERY_WATTS):
            samples.append(abs(watts))
    average = sum(samples) / len(samples) if samples else abs(power)
    if direction < 0:
        remaining_charge = max(0, charge - reserve)
        minutes = 60 * capacity * remaining_charge / 100 / average
        result['minutes_to_reserve'] = max(1, round(minutes)) if minutes else 0
    elif mains:
        minutes = 60 * capacity * (100 - charge) / 100 / average
        result['minutes_to_full'] = max(1, round(minutes)) if minutes else 0
    return result


def telemetry(state, now=None):
    now = now or datetime.now(timezone.utc)
    active = state['Enabled'] and not state.get('Reconnecting')
    registers = RegisterSnapshot(state.get('Words', {}) if active else {}, now)
    volts = registers.number(32200, 10)
    charge = registers.number(34002, 10)
    if charge is not None and charge > 100:
        charge = None
    power = registers.number(30001, signed=True)
    mode = registers.number(35100)
    mains = {0: False, 1: True}.get(state.get('Mains')) if volts is not None else None
    frequency = registers.number(32204, 10)

    if not state['Enabled']:
        status = 'paused'
    elif state.get('Reconnecting'):
        status = 'reconnecting'
    else:
        status = 'online' if volts is not None else 'waiting'

    last_reply = read_time(state.get('LastReply'))
    latest = max(mains_changes(state), key=lambda change: change.at, default=None)
    return {
        'source': 'Marstek Monitor',
        'status': status,
        'last_reply_at': last_reply.astimezone().isoformat(timespec='seconds') if last_reply else None,
        'grid': {
            'available': mains, 'voltage_v': volts,
            'frequency_hz': frequency if volts is not None and volts >= 50
                                         and frequency is not None and 40 <= frequency <= 70 else None,
            'power_w': registers.number(30006, signed=True),
        },
        'battery': {
            'charge_percent': charge, 'voltage_v': registers.number(30100, 100),
            'current_a': registers.number(30101, 10, signed=True), 'power_w': power,
            'bms_temperature_c': registers.number(34011, 10, signed=True),
        },
        'backup': {'voltage_v': registers.number(32300, 10),
                   'power_w': registers.number(32302, signed=True)},
        'inverter_mode': INVERTER_MODES.get(mode, f'код {mode}') if mode is not None else None,
        'forecast': battery_forecast(state, charge, power, mains and 150 <= volts <= 350, now),
        'last_mains_change': {
            'available': latest.available, 'voltage_v': latest.voltage,
            'at': latest.at.astimezone().isoformat(timespec='seconds'),
        } if latest else None,
    }


def watch_mains(stopped, emit, log):
    started = datetime.now(timezone.utc)
    seen = set()
    connected = False
    failed = False
    while not stopped.is_set():
        try:
            changes = list(mains_changes(read_state()))
        except (OSError, ValueError) as error:
            if not failed:
                log(f'Marstek Monitor unavailable: {type(error).__name__}')
            failed, connected = True, False
        else:
            if not connected:
                log('Marstek Monitor connected')
            connected, failed = True, False
            seen.intersection_update(change.id for change in changes)
            for change in changes:
                if stopped.is_set():
                    break
                if change.id in seen or change.at < started:
                    continue
                try:
                    emit(change.alert())
                except Full:
                    break
                seen.add(change.id)
        stopped.wait(ALERT_INTERVAL)


STATUS_TOOL = {
    'name': 'status',
    'description': (
        'Получить текущие показания Marstek Monitor. Возвращает наличие городской сети, '
        'напряжения, заряд, ток и мощность батареи, резервную нагрузку, режим инвертора '
        'и оценку времени работы или зарядки. Положительная мощность батареи означает заряд. '
        'null означает, что свежего показания нет. last_mains_change описывает прошлое событие.'
    ),
    'input_schema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}


def serve():
    from axel_wsl import read_frame, write_frame

    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    while request := read_frame(stdin):
        if 'id' not in request:
            continue
        method = request.get('method')
        reply = {'jsonrpc': '2.0', 'id': request['id']}
        if method == 'initialize':
            reply['result'] = {'protocol_version': 1, 'capabilities': {'tools': [STATUS_TOOL]}}
        elif method == 'tool.call' and (request.get('params') or {}).get('name') == 'status':
            try:
                status = telemetry(read_state())
            except (OSError, ValueError):
                status = {'source': 'Marstek Monitor', 'status': 'unavailable',
                          'message': 'Служба Marstek Monitor сейчас недоступна.'}
            reply['result'] = {'content': json.dumps(status, ensure_ascii=False), 'is_error': False}
        elif method == 'shutdown':
            reply['result'] = {}
        else:
            reply['error'] = {'code': -32601, 'message': 'Unknown Marstek Monitor method'}
        write_frame(stdout, reply)
        if method == 'shutdown':
            return


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    serve()
