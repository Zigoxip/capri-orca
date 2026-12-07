"""On-demand messenger tools for Capri's private Synaps profile."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic

if __name__ == '__main__':
    import ctypes

    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root))
    # Synaps starts process extensions with a minimal environment.
    windows = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetWindowsDirectoryW(windows, len(windows))
    for key in ('WINDIR', 'SystemRoot'):
        os.environ.setdefault(key, windows.value)

import asyncio

from axel_wsl import read_frame, write_frame
from message_alerts import RocketMCP, load_settings, title_words
from telegram_access import AmbiguousTelegramChat, TelegramAccessError, recent_messages, send_message


MAX_MESSAGES = 60
MAX_TEXT = 900
ACCOUNTS = {'primary': 'первая учётка', 'secondary': 'вторая учётка'}
TELEGRAM = r'(?:telegram|телеграмм?|телеграме|телегу|телеге|телега)'
VOICE_HINT = '[voice: spoken; read aloud. 1-2 short sentences, ~40 words; code, paths, URLs only after a line ---]'
DIRECT_SEND = re.compile(
    r'\A\s*(?:капри[,.!?:—\s]+)?(?:пожалуйста[,\s]+)?'
    r'(?:отправь|пошли|напиши|ответь|(?:я\s+)?разрешаю(?:\s+тебе)?\s+отправить)\s+'
    rf'(?:в\s+)?{TELEGRAM}\s+(?:в\s+)?(?:чат\s+)?([^:\n]+):\s*(.+)\Z', re.I | re.S,
)
SEND_TOOL = 'telegram_send'
INPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'chat': {'type': 'string', 'description': 'Конкретный чат или имя собеседника.'},
        'day': {'type': 'string', 'description': 'today, yesterday либо дата YYYY-MM-DD. Без поля: последние сообщения.'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_MESSAGES},
        'before': {'type': 'string', 'description': 'Для предыдущей страницы передай before из результата.'},
    },
    'required': ['chat'],
}
TOOLS = [
    {
        'name': 'telegram_history',
        'description': (
            'Прочитать текст сообщений выбранного чата Telegram по прямой просьбе пользователя. '
            'Доступные чаты и псевдонимы задаются в локальной конфигурации.'
        ),
        'input_schema': {
            **INPUT_SCHEMA, 'properties': {
                **INPUT_SCHEMA['properties'],
                'account': {'type': 'string', 'enum': ['primary', 'secondary'],
                            'description': 'Первая или вторая локально подключённая учётная запись.'},
            },
        },
    },
    {
        'name': 'rocket_history',
        'description': (
            'Прочитать историю конкретной комнаты Rocket.Chat через локальный E2EE MCP '
            'по прямой просьбе пользователя. Принимает название комнаты, #канал или имя собеседника.'
        ),
        'input_schema': INPUT_SCHEMA,
    },
    {
        'name': SEND_TOOL,
        'description': (
            'Отправить текстовое сообщение в Telegram по прямой команде пользователя. '
            'Используй точное название чата или @username и передай полный текст. '
            'Для разговорной просьбы Synaps покажет текст и получателя для подтверждения.'
        ),
        'input_schema': {
            'type': 'object', 'additionalProperties': False, 'required': ['chat', 'text'],
            'properties': {
                'chat': {'type': 'string', 'description': 'Точное название, локальный псевдоним или @username.'},
                'text': {'type': 'string', 'description': 'Полный текст сообщения.'},
                'account': {'type': 'string', 'enum': list(ACCOUNTS),
                            'description': 'Укажи учётку, если пользователь её выбрал.'},
            },
        },
    },
]


class HistoryError(ValueError):
    pass


def telegram_chat_name(value):
    chat = value.strip().strip('«»"“”').strip()
    telegram = load_settings().get('telegram') or {}
    aliases = telegram.get('aliases') or {}
    return aliases.get(chat.casefold(), chat)


def send_fields(data):
    if not isinstance(data, dict):
        raise HistoryError('Для отправки нужны чат и текст.')
    chat, text, account = data.get('chat'), data.get('text'), data.get('account')
    if not isinstance(chat, str) or not title_words(chat) or len(chat) > 160 or '\n' in chat:
        raise HistoryError('Укажи конкретный чат Telegram или @username.')
    if not isinstance(text, str) or not text.strip() or len(text.encode('utf-16-le')) > 8192:
        raise HistoryError('Нужен текст сообщения до 4096 символов Telegram.')
    if account not in (None, *ACCOUNTS):
        raise HistoryError('Укажи первую или вторую учётку.')
    return telegram_chat_name(chat), text.strip(), account


def send_key(fields):
    chat, body, account = fields
    return chat.casefold(), body, account


@dataclass
class SendTurn:
    exact: tuple | None
    expires: float
    pending_calls: set = field(default_factory=set)
    attempted: set = field(default_factory=set)


class SendGate:
    """Confirm and bind Telegram sends to the exact tool arguments."""

    def __init__(self):
        self.turns = {}

    def hook(self, event):
        kind, session = event.get('kind'), event.get('session_id')
        proceed = {'action': 'continue'}
        if kind == 'before_message':
            now = monotonic()
            self.turns = {key: turn for key, turn in self.turns.items() if key != session and turn.expires >= now}
            message = (event.get('message') or '').removeprefix(VOICE_HINT)
            if session and (direct := DIRECT_SEND.match(message)):
                exact = send_key((telegram_chat_name(direct[1]), direct[2].strip(), None))
                self.turns[session] = SendTurn(exact, now + 600)
            return proceed
        if kind == 'on_message_complete':
            # Synaps emits this event for assistant messages before running their tools.
            if (event.get('data') or {}).get('has_tool_use') is not True:
                self.turns.pop(session, None)
            return proceed
        tool = event.get('tool_runtime_name') or event.get('tool_name')
        if kind != 'before_tool_call' or tool not in (
            f'capri_messages:{SEND_TOOL}', f'capri_messages_{SEND_TOOL}', SEND_TOOL,
        ):
            return proceed
        if not session:
            return {'action': 'block', 'reason': 'Отправка доступна из интерактивного чата Капри.'}
        try:
            fields = send_fields(event.get('tool_input') or {})
        except HistoryError as error:
            return {'action': 'block', 'reason': str(error)}
        now = monotonic()
        turn = self.turns.get(session)
        if turn is None or now >= turn.expires:
            turn = self.turns[session] = SendTurn(None, now + 600)
        key = send_key(fields)
        if key in turn.attempted or key in turn.pending_calls:
            return {'action': 'block', 'reason': 'Этот текст уже был запрошен к отправке в этом ответе.'}
        if key == turn.exact:
            turn.pending_calls.add(key)
            return proceed
        chat, text, account = fields
        label = f' · {ACCOUNTS[account]}' if account else ''
        preview = f'Отправить в Telegram · {chat}{label}?\n\n{text}'
        if len(preview) > 1150 or preview.count('\n') > 11:
            return {'action': 'block', 'reason': 'Для длинного сообщения укажи точный чат и весь текст в прямой команде.'}
        # Synaps dispatches tool.call only after approving this confirmation.
        turn.pending_calls.add(key)
        return {'action': 'confirm', 'message': preview}

    def consume(self, params):
        fields = send_fields(params.get('input') or {})
        key = send_key(fields)
        turn = self.turns.get(params.get('session_id'))
        if turn is None or monotonic() >= turn.expires or key not in turn.pending_calls:
            raise HistoryError('Для этого получателя и текста нет подтверждённого вызова отправки.')
        turn.pending_calls.remove(key)
        turn.attempted.add(key)
        return fields


def decode_request(arguments):
    chat = str(arguments.get('chat') or '').strip()
    if not chat or len(chat) > 160 or not title_words(chat):
        raise HistoryError('Укажи название конкретного чата или имя собеседника.')

    day = arguments.get('day')
    if day in ('today', 'сегодня'):
        day = date.today()
    elif day in ('yesterday', 'вчера'):
        day = date.today() - timedelta(days=1)
    elif day:
        try:
            day = date.fromisoformat(day)
        except (ValueError, TypeError):
            raise HistoryError('Укажи today, yesterday или дату YYYY-MM-DD.') from None
    else:
        day = None

    limit = arguments.get('limit')
    limit = min(MAX_MESSAGES, max(1, limit)) if type(limit) is int else 36
    before = arguments.get('before')
    if before:
        try:
            before = datetime.fromisoformat(before).astimezone(timezone.utc)
        except (ValueError, TypeError):
            raise HistoryError('Для предыдущей страницы используй отметку before из результата.') from None
    account = arguments.get('account')
    if account is not None and account not in ('primary', 'secondary'):
        raise HistoryError('Укажи первую или вторую учётку.')
    return chat, day, limit, account, before


def utc_start(day):
    return datetime.combine(day, time.min).astimezone(timezone.utc).isoformat()


def rocket_history(chat, day, limit, account=None, before=None):
    config = load_settings().get('rocket')
    if not config:
        raise HistoryError('Доступ Rocket.Chat выключен в настройках Капри.')
    mcp = RocketMCP(config)
    try:
        mcp.connect()
        rooms = mcp.call('list_rooms', limit=500)['rooms']
        query = chat.lstrip('#@').casefold()
        exact = [room for room in rooms if query in {
            room['id'].casefold(), room['name'].casefold(), (room.get('handle') or '').casefold(),
        }]
        matches = exact or [room for room in rooms if query in room['name'].casefold()
                            or query in (room.get('handle') or '').casefold()]
        if not matches:
            raise HistoryError('В Rocket.Chat не нашёл доступную комнату с таким названием.')
        if len(matches) > 1:
            return {'status': 'Уточни, какой из этих чатов нужен.',
                    'candidates': [room['name'] for room in matches[:6]]}
        room = matches[0]
        options = {'room': room['id'], 'limit': limit, 'include_thread_replies': True}
        if day:
            options.update(after=utc_start(day), before=utc_start(day + timedelta(days=1)))
        if before:
            options['before'] = min(before.isoformat(), options.get('before', before.isoformat()))
        page = mcp.call('get_messages', **options)
    finally:
        mcp.close()

    messages = [
        {'time': message['ts'], 'sender': message['author'][:120], 'text': message['text'][:MAX_TEXT],
         **({'reply_in_thread': True} if message.get('thread_id') else {})}
        for message in page['messages'] if message.get('text') and not message.get('system_type')
    ]
    cursor = page.get('older_than_cursor') if page['has_older'] else None
    return {'source': 'Rocket.Chat', 'chat': room['name'], 'date': str(day) if day else None,
            'messages': messages, **({'before': cursor} if cursor else {}),
            **({'notes': page['notes']} if page.get('notes') else {})}


def telegram_settings():
    settings = load_settings().get('telegram')
    if not settings:
        raise HistoryError('Доступ Telegram выключен в настройках Капри.')
    return settings


def telegram_history(chat, day, limit, account=None, before=None):
    async def read():
        return await asyncio.wait_for(
            recent_messages(telegram_chat_name(chat), day, limit, telegram_settings(),
                            account=account, before=before), timeout=24,
        )

    return asyncio.run(read())


def telegram_send(chat, text, account):
    async def write():
        return await asyncio.wait_for(
            send_message(chat, text, telegram_settings(), account=account), timeout=24,
        )

    return asyncio.run(write())


def serve():
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    gate = SendGate()
    while request := read_frame(stdin):
        if 'id' not in request:
            continue
        method = request.get('method')
        params = request.get('params') or {}
        reply = {'jsonrpc': '2.0', 'id': request['id']}
        if method == 'initialize':
            reply['result'] = {'protocol_version': 1, 'capabilities': {'tools': TOOLS}}
        elif method == 'hook.handle':
            reply['result'] = gate.hook(params)
        elif method == 'tool.call':
            try:
                if params['name'] == SEND_TOOL:
                    data = telegram_send(*gate.consume(params))
                else:
                    args = decode_request(params.get('input') or {})
                    handler = {'rocket_history': rocket_history, 'telegram_history': telegram_history}[params['name']]
                    data = handler(*args)
                reply['result'] = {'content': json.dumps(data, ensure_ascii=False), 'is_error': False}
            except AmbiguousTelegramChat as error:
                data = {'status': str(error), 'candidates': error.candidates}
                reply['result'] = {'content': json.dumps(data, ensure_ascii=False), 'is_error': False}
            except (HistoryError, TelegramAccessError) as error:
                reply['result'] = {'content': str(error), 'is_error': True}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
                action = 'Отправка не подтверждена' if params.get('name') == SEND_TOOL else 'Источник истории не ответил'
                reply['result'] = {'content': f'{action} ({type(error).__name__}).', 'is_error': True}
        elif method == 'shutdown':
            reply['result'] = {}
        else:
            reply['error'] = {'code': -32601, 'message': 'Unknown Capri history method'}
        write_frame(stdout, reply)
        if method == 'shutdown':
            return


if __name__ == '__main__':
    serve()
