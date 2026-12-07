from pathlib import Path
import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
from orca_alerts import WaitingNotice, waiting_sessions

APP = ROOT / 'app' / 'synaps-avatar.exe'
SYNAPS = ROOT / 'synaps' / 'synaps.exe'
RUN = ROOT / 'run'
SOCKET = RUN / 'synaps-avatar.sock'
HIDDEN = subprocess.CREATE_NO_WINDOW


class UnixAddress(ctypes.Structure):
    _fields_ = [('family', ctypes.c_ushort), ('path', ctypes.c_char * 108)]


def avatar(command):
    address = UnixAddress(1, os.fsencode(SOCKET))
    winsock = ctypes.WinDLL('ws2_32')
    connect = winsock.connect
    connect.argtypes = [ctypes.c_size_t, ctypes.POINTER(UnixAddress), ctypes.c_int]
    with socket.socket(1, socket.SOCK_STREAM) as connection:
        if connect(connection.fileno(), ctypes.byref(address), ctypes.sizeof(address)):
            raise OSError(winsock.WSAGetLastError(), 'Capri socket connection failed')
        connection.settimeout(3)
        connection.sendall((command + '\n').encode('utf-8'))
        reply = connection.makefile('rb').readline(65536).decode('utf-8').strip()
        if not reply or reply.lower().startswith('error'):
            raise RuntimeError(f'Capri rejected {command.split()[0]}: {reply}')
        return reply


def orca_cli():
    return (os.environ.get('ORCA_CLI_COMMAND') or
            str(Path(os.environ['LOCALAPPDATA']) / 'Programs/orca/resources/bin/orca.exe'))


def watch(process, pet=None):
    previous = {}
    orca = orca_cli()
    notice = WaitingNotice(avatar) if pet is None else None
    failure = None
    last_read = time.monotonic()
    while process.poll() is None:
        try:
            try:
                current = waiting_sessions(orca)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                if time.monotonic() - last_read >= 20:
                    if notice is not None:
                        notice.clear()
                    else:
                        pet.orca_alerts.update({}, orca)
                    previous = {}
                raise
            last_read = time.monotonic()
            if pet is not None:
                pet.orca_alerts.update(current, orca)
                pet.prune_commentary()
                pet.deliver_message_alerts()
            elif not current:
                notice.clear()
            elif any(previous.get(key) != item for key, item in current.items()):
                notice.show('Codex в Orca ждёт твоего ответа.' if len(current) == 1 else
                            f'Codex ждёт твоего ответа в нескольких задачах Orca ({len(current)}).')
            previous = current
            failure = None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            if str(error) != failure:
                with (ROOT / 'bridge.log').open('a', encoding='utf-8') as log:
                    print(time.strftime('%Y-%m-%d %H:%M:%S'), type(error).__name__, str(error), file=log)
                failure = str(error)
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            continue


def start_synaps(env):
    env.update({
        'SYNAPS_BASE_DIR': str(ROOT / 'synaps-data'),
        'PATH': str(SYNAPS.parent) + os.pathsep + env['PATH'],
    })
    env.pop('SYNAPS_PROFILE', None)
    env.pop('SYNAPS_RUNTIME_DIR', None)
    for attempt in range(30):
        status = subprocess.run([str(SYNAPS), 'daemon', 'status'], env=env, capture_output=True,
                                timeout=4, creationflags=HIDDEN)
        if status.returncode == 0 and b'daemon: running' in status.stdout:
            return
        if attempt == 0:
            subprocess.Popen([str(SYNAPS), 'daemon', '--detach'], env=env, cwd=ROOT,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=HIDDEN)
        time.sleep(0.25)
    raise RuntimeError('Synaps daemon did not start')


def start(english, use_pet, speak_alerts, native_synaps):
    RUN.mkdir(exist_ok=True)
    try:
        avatar('state')
    except OSError:
        pass
    else:
        return
    config_root = ROOT / ('config-synaps' if native_synaps else 'config')
    config = config_root / 'synaps-avatar'
    config.mkdir(parents=True, exist_ok=True)
    persona = config / 'persona.md'
    if native_synaps and not persona.exists():
        base = (ROOT / 'pack' / 'persona.md').read_text(encoding='utf-8')
        addon = (ROOT / 'persona-addon.md').read_text(encoding='utf-8')
        persona.write_text(base.rstrip() + '\n\n' + addon, encoding='utf-8')
    settings = config / 'settings.toml'
    if not settings.exists():
        values = '[voice]\nenabled = false\nwake_word = true\nduck = "off"\n\n[brain]\nattention = "mix"\n'
        if native_synaps:
            path = json.dumps(persona.as_posix(), ensure_ascii=False)
            values += f'\n[session]\nthinking = "low"\npersona_file = {path}\n'
        settings.write_text(values, encoding='utf-8')
    env = os.environ | {
        'XDG_CONFIG_HOME': str(config_root),
        'XDG_DATA_HOME': str(ROOT / 'data'),
        'XDG_STATE_HOME': str(ROOT / 'state'),
        'XDG_RUNTIME_DIR': str(RUN),
        'CAPRI_VOICE_MODELS': str(ROOT / 'models'),
        'CAPRI_VOICE_ENDPOINT': str(RUN / 'voice-endpoint.json'),
        'CAPRI_VOICE_STATE': str(RUN / 'voice-media.json'),
        'CAPRI_TRIAL_STT': 'en' if english else 'ru',
        'SA_NO_NOTICE': '1',
    }
    command = [str(APP), '--pack', str(ROOT / 'pack')]
    if native_synaps:
        start_synaps(env)
        env['CAPRI_TRIAL_NATIVE_SYNAPS'] = '1'
        if use_pet:
            flag = RUN / 'commentator-on'
            flag.unlink(missing_ok=True)
            env['CAPRI_TRIAL_COMMENTATOR_FLAG'] = str(flag)
        if speak_alerts:
            subprocess.run([str(APP), '--set', 'voice.speak_unprompted=true'], cwd=ROOT,
                           env=env, creationflags=HIDDEN, timeout=5, check=True)
    else:
        command.append('--no-session')
    if use_pet and not native_synaps:
        env['CAPRI_TRIAL_PET_ENDPOINT'] = str(RUN / 'pet.json')
    process = subprocess.Popen(command, cwd=ROOT, env=env, creationflags=HIDDEN)
    for _ in range(60):
        if process.poll() is not None:
            raise RuntimeError(f'Capri exited: {process.returncode}')
        try:
            avatar('state')
            break
        except OSError:
            time.sleep(0.25)
    else:
        process.terminate()
        raise RuntimeError('Capri did not open its control socket')
    pet = None
    try:
        if use_pet:
            from pet import Pet
            pet = Pet(avatar, speak_alerts, synaps_env=env if native_synaps else None)
        watch(process, pet)
    finally:
        if pet is not None:
            pet.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--english', action='store_true')
    parser.add_argument('--pet', action='store_true')
    parser.add_argument('--synaps', action='store_true')
    parser.add_argument('--speak-alerts', action='store_true')
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--test-alert', action='store_true')
    parser.add_argument('--state', action='store_true')
    parser.add_argument('--quit', action='store_true')
    args = parser.parse_args()
    if args.probe:
        print(f'Waiting local Codex sessions: {len(waiting_sessions(orca_cli()))}')
    elif args.test_alert:
        notice = WaitingNotice(avatar)
        try:
            notice.show('Проверка связи. Codex в Orca ждёт ответа.')
            print('Alert displayed via the Capri socket.')
            time.sleep(4)
        finally:
            notice.clear()
    elif args.state:
        print(avatar('state'))
    elif args.quit:
        avatar('quit')
    else:
        start(args.english, args.pet, args.speak_alerts, args.synaps)


if __name__ == '__main__':
    main()
