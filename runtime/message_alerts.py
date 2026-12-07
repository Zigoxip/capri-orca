"""Local Rocket.Chat and Telegram notifications for Capri."""

from collections import Counter, deque
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
import subprocess
from threading import Lock, Thread
import time
from urllib.parse import parse_qs
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parent
SETTINGS = ROOT / 'config-synaps' / 'message-alerts.json'
FILETIME_EPOCH = 116_444_736_000_000_000
TELEGRAM_APP = 'Telegram.TelegramDesktop'


def load_settings():
    try:
        value = json.loads(SETTINGS.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('message-alerts.json must be a JSON object')
    return value


def compact(value, limit=56):
    return ' '.join((value or '').replace('`', '').split())[:limit]


def title_words(value):
    return tuple(re.findall(r'\w+', value.casefold()))


class TelegramAlerts:
    name = 'Telegram'
    interval = 3

    def __init__(self, config, db_path=None):
        self.db_path = db_path or (Path(os.environ['LOCALAPPDATA']) / 'Microsoft' / 'Windows'
                                   / 'Notifications' / 'wpndatabase.db')
        self.personal = config['personal']
        self.prefixes = tuple(words for name in config['prefixes'] if (words := title_words(name)))
        self.chats = {words for name in config['chats'] if (words := title_words(name))}
        self.position = (time.time_ns() // 100 + FILETIME_EPOCH, 0)
        self.seen = deque(maxlen=256)

    def parse(self, payload):
        try:
            toast = ET.fromstring(payload)
            args = parse_qs(toast.get('launch', ''))
            if args.get('action') != ['open']:
                return None
            account, peer, message = (int(args[key][0]) for key in ('session', 'peer', 'msg'))
        except (ET.ParseError, KeyError, TypeError, ValueError):
            return None
        if min(account, peer, message) <= 0 or peer == account:
            return None

        title = toast.findtext('.//text', '').rsplit(' ➜ ', 1)[0]
        if title.endswith(')') and any(args.get(key, ['0'])[0] != '0' for key in ('topic', 'monoforumpeer')):
            _, separator, group = title.rpartition(' (')
            if separator:
                title = group[:-1]
        words = title_words(title)
        peer_type = (peer >> 48) & 0xFF
        if peer_type == 0 and self.personal:
            label = compact(title) or 'личные сообщения'
        elif peer_type in (1, 2) and (words in self.chats or any(
                words[:len(prefix)] == prefix for prefix in self.prefixes)):
            label = compact(title)
        else:
            return None
        return (account, peer, message), label

    def poll(self):
        with closing(sqlite3.connect(self.db_path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            rows = db.execute(
                'SELECT n.ArrivalTime, n.Id, n.Payload '
                'FROM Notification n JOIN NotificationHandler h ON h.RecordId = n.HandlerId '
                'WHERE h.PrimaryId = ? AND (n.ArrivalTime, n.Id) > (?, ?) '
                'ORDER BY n.ArrivalTime, n.Id',
                (TELEGRAM_APP, *self.position),
            ).fetchall()
        for arrival, row_id, payload in rows:
            self.position = (arrival, row_id)
            notice = self.parse(payload)
            if notice:
                key, label = notice
                if key not in self.seen:
                    self.seen.append(key)
                    yield label, 1


class RocketMCP:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.request_id = 0

    def connect(self):
        command = self.config.get('command')
        if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
            raise RuntimeError('Configure rocket.command with the local Rocket.Chat E2EE MCP launcher and its arguments')
        self.responses = Queue()
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=self.config.get('cwd') or ROOT, env=os.environ | {'RC_MCP_EPHEMERAL': '1'},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        Thread(target=self.read_responses, args=(self.process.stdout, self.responses), daemon=True).start()
        self.request('initialize', {
            'protocolVersion': '2024-11-05', 'capabilities': {},
            'clientInfo': {'name': 'capri-message-alerts', 'version': '1.0.0'},
        })
        self.send({'method': 'notifications/initialized'})

    @staticmethod
    def read_responses(stream, responses):
        try:
            for line in stream:
                responses.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)

    def send(self, message):
        line = json.dumps({'jsonrpc': '2.0', **message}, ensure_ascii=False) + '\n'
        self.process.stdin.write(line.encode('utf-8'))
        self.process.stdin.flush()

    def request(self, method, params):
        self.request_id += 1
        self.send({'id': self.request_id, 'method': method, 'params': params})
        end = time.monotonic() + 14
        while time.monotonic() < end:
            try:
                reply = self.responses.get(timeout=max(0, end - time.monotonic()))
            except Empty:
                break
            if reply is None:
                raise RuntimeError('Rocket.Chat MCP disconnected')
            if reply.get('id') == self.request_id:
                if 'error' in reply:
                    raise RuntimeError('Rocket.Chat MCP request failed')
                return reply['result']
        raise TimeoutError('Rocket.Chat MCP timeout')

    def call(self, name, **arguments):
        result = self.request('tools/call', {'name': name, 'arguments': arguments})
        if result.get('isError'):
            raise RuntimeError(f'Rocket.Chat {name} failed')
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=3)
        process.stdout.close()


def timestamp(value):
    return datetime.fromisoformat(value).timestamp() if value else 0


class RocketAlerts:
    name = 'Rocket.Chat'
    interval = 25

    def __init__(self, config):
        self.mcp = RocketMCP(config)
        self.user_id = config['user_id']
        self.latest = None
        self.started = time.time()
        self.own_account = None

    def close(self):
        self.mcp.close()

    def poll(self):
        if self.mcp.process is None:
            self.mcp.connect()
        if self.own_account is None:
            account = self.mcp.call('get_user', user_id=self.user_id)
            self.own_account = '@' + account['username'].casefold()

        response = self.mcp.call('list_rooms', limit=500)
        if response.get('notes'):
            raise RuntimeError('Rocket.Chat room list could not be refreshed')
        rooms = response['rooms']
        if self.latest is None:
            self.latest = {room['id']: max(self.started, timestamp(room['last_activity'])) for room in rooms}
            return
        for room in rooms:
            room_id = room['id']
            previous = self.latest.get(room_id, self.started)
            current = timestamp(room['last_activity'])
            if current <= previous:
                continue
            if self.mcp.call('sync', room=room_id, max_messages=50)['failed_rooms']:
                raise RuntimeError('Rocket.Chat recent messages could not be refreshed')
            after = datetime.fromtimestamp(previous, timezone.utc).isoformat(timespec='milliseconds')
            messages = self.mcp.call(
                'get_messages', room=room_id, after=after, limit=50, include_thread_replies=True,
            )['messages']
            count = 0
            for message in messages:
                at = timestamp(message['ts'])
                author = message['author'].casefold().removesuffix(')')
                if at > previous and not message.get('system_type') and author.rsplit('(', 1)[-1] != self.own_account:
                    count += 1
                current = max(current, at)
            self.latest[room_id] = current
            if count:
                yield compact(room['name']) or 'чат', count


class MessageAlerts:
    def __init__(self, config, stopped, log):
        self.stopped = stopped
        self.log = log
        self.pending = deque(maxlen=80)
        self.lock = Lock()
        self.workers = []
        sources = []
        if (rocket_config := config.get('rocket')) and rocket_config.get('user_id'):
            rocket = RocketAlerts(rocket_config)
            sources.append((rocket, rocket.close))
        if telegram := config.get('telegram'):
            sources.append((TelegramAlerts(telegram), None))
        for source, cleanup in sources:
            worker = Thread(target=self.poll, args=(source, cleanup), daemon=True)
            worker.start()
            self.workers.append(worker)

    def close(self):
        for worker in self.workers:
            worker.join(timeout=1)

    def poll(self, source, cleanup):
        previous_error = None
        connected = False
        try:
            while not self.stopped.is_set():
                try:
                    for label, count in source.poll():
                        with self.lock:
                            self.pending.append((source.name, label, count))
                    previous_error = None
                    if not connected:
                        self.log(f'{source.name} notification source connected')
                        connected = True
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                    kind = type(error).__name__
                    if kind != previous_error:
                        self.log(f'{source.name} notification source unavailable: {kind}')
                    previous_error = kind
                    connected = False
                    if cleanup is not None:
                        cleanup()
                self.stopped.wait(source.interval)
        finally:
            if cleanup is not None:
                cleanup()

    def deliver(self, avatar):
        with self.lock:
            if not self.pending:
                return
        state = json.loads(avatar('state'))
        voice = state.get('voice') or {}
        session = state.get('session') or {}
        if any((state.get('line'), state.get('input'), state.get('prompt_ui'), state.get('hidden'),
                session.get('busy'), voice.get('mic_open'), voice.get('speaking'),
                state.get('bubble') and not state.get('collapsed'))):
            return
        with self.lock:
            counts = Counter()
            for source, label, count in self.pending:
                counts[source, label] += count
            summary = [f'{source} · {label}' + (f' ({count})' if count > 1 else '')
                       for (source, label), count in list(counts.items())[:3]]
            if len(counts) > 3:
                summary.append(f'ещё чатов: {len(counts) - 3}')
            avatar('say Новые сообщения. ' + ' · '.join(summary))
            self.pending.clear()
