"""Run Axel in Ubuntu for the Windows Synaps extension host."""

from functools import lru_cache
import json
from pathlib import Path, PureWindowsPath
import subprocess
import sys


AXEL_HOME = None if sys.platform == 'win32' else Path.home() / '.local' / 'share' / 'capri-axel'
SYNAPS_BASE = Path(__file__).resolve().parent / 'synaps-data'


@lru_cache(maxsize=32)
def linux_path(path):
    value = path.removeprefix('\\\\?\\')
    windows_path = PureWindowsPath(value)
    if windows_path.is_absolute() and windows_path.drive.endswith(':'):
        return subprocess.check_output(['wslpath', '-u', value], stdin=subprocess.DEVNULL,
                                       text=True).strip()
    return path


def prepare_request(frame):
    params = frame.get('params')
    if not isinstance(params, dict):
        return
    for key in ('cwd', 'plugin_root'):
        value = params.get(key)
        if isinstance(value, str):
            params[key] = linux_path(value)
    if frame.get('method') == 'initialize':
        config = params.setdefault('config', {})
        config.update(brain=str(AXEL_HOME / 'brain.r8'), synaps_base=str(SYNAPS_BASE),
                      capture='off', archives='off', forum='off', log_queries='off')


def read_frame(stream):
    size = None
    while True:
        line = stream.readline(4096)
        if not line:
            return None
        if not line.strip():
            break
        name, _, value = line.partition(b':')
        if name.lower() == b'content-length':
            size = int(value.strip())
    if size is None or not 0 < size <= 64 * 1024 * 1024:
        raise ValueError('Invalid Axel extension frame size')
    body = stream.read(size)
    if len(body) != size:
        raise EOFError('Incomplete Axel extension frame')
    return json.loads(body)


def write_frame(stream, frame):
    body = json.dumps(frame, ensure_ascii=False).encode('utf-8')
    stream.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii'))
    stream.write(body)
    stream.flush()


def main():
    command = [str(AXEL_HOME / 'bin' / 'axel'), 'extension']
    with subprocess.Popen(command, stdin=subprocess.PIPE) as axel:
        try:
            while (frame := read_frame(sys.stdin.buffer)) is not None:
                prepare_request(frame)
                write_frame(axel.stdin, frame)
                if frame.get('method') == 'shutdown':
                    break
        except BrokenPipeError:
            pass
        finally:
            try:
                axel.stdin.close()
                axel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                axel.terminate()
    return axel.returncode


def recall_context():
    query = json.load(sys.stdin).strip()
    command = [str(AXEL_HOME / 'bin' / 'axel'), 'recall', '--brain', str(AXEL_HOME / 'brain.r8')]
    notes = []
    if query:
        recall = subprocess.run([*command, '--', query], capture_output=True, text=True, timeout=4)
        if recall.returncode == 0:
            notes = [line.partition('] ')[2] for line in recall.stdout.splitlines()
                     if line.startswith('[') and '] ' in line]
    if not notes:
        recall = subprocess.run(command, capture_output=True, text=True, timeout=4, check=True)
        notes = [line.partition('] ')[2] for line in recall.stdout.splitlines()
                 if line.lstrip().startswith('• [') and '(a secret memory;' not in line]
    print(json.dumps(notes[:4], ensure_ascii=False))
    return 0


def launch_ubuntu():
    import ctypes
    import os

    # Synaps clears the extension environment. WSL needs SystemRoot to start.
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buffer, len(buffer)):
        raise OSError('Could not locate the Windows system directory')
    windows = Path(buffer.value)
    wsl = [str(windows / 'System32' / 'wsl.exe'), '--distribution', 'Ubuntu', '--exec']
    env = os.environ | {'SystemRoot': str(windows)}
    flags = subprocess.CREATE_NO_WINDOW
    script = subprocess.check_output([*wsl, 'wslpath', '-u', str(Path(__file__).resolve())],
                                     stdin=subprocess.DEVNULL, env=env, creationflags=flags,
                                     encoding='utf-8').strip()
    return subprocess.run([*wsl, 'python3', '-u', script, *sys.argv[1:]], env=env, creationflags=flags,
                          stdin=sys.stdin.buffer, stdout=sys.stdout.buffer,
                          stderr=sys.stderr.buffer).returncode


if __name__ == '__main__':
    if sys.platform == 'win32':
        sys.exit(launch_ubuntu())
    if sys.argv[1:] == ['recall-context']:
        sys.exit(recall_context())
    sys.exit(main())
