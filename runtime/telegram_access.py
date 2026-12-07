"""Telegram user sessions and bounded, on-demand reads for Capri."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parent
ACCESS = ROOT / 'state' / 'telegram-access.dpapi'
sys.path.insert(0, str(ROOT / 'pet-runtime' / 'telegram'))

from telethon import TelegramClient, utils
from telethon.errors import RPCError, SessionPasswordNeededError
from telethon.sessions import StringSession
from windows_secrets import dpapi


class TelegramAccessError(ValueError):
    pass


class AmbiguousTelegramChat(TelegramAccessError):
    def __init__(self, matches):
        super().__init__('Уточни, какой из этих чатов нужен.')
        self.candidates = [{'chat': dialog.name, 'account': role} for role, dialog in matches[:6]]


def load_access():
    if not ACCESS.is_file():
        return {'accounts': {}}
    return json.loads(dpapi(ACCESS.read_bytes(), encrypt=False))


def save_access(config):
    ACCESS.parent.mkdir(parents=True, exist_ok=True)
    pending = ACCESS.with_suffix('.pending')
    try:
        pending.write_bytes(dpapi(json.dumps(config).encode('utf-8'), encrypt=True))
        pending.replace(ACCESS)
    finally:
        pending.unlink(missing_ok=True)


def app_credentials(config, role):
    entry = config['accounts'].get(role, {})
    return entry.get('api_id', config.get('api_id', '')), entry.get('api_hash', config.get('api_hash', ''))


def new_client(api_id, api_hash, session=None, *, receive_updates=False):
    return TelegramClient(
        StringSession(session), api_id, api_hash, device_model='Capri history',
        app_version='1.0', lang_code='ru', receive_updates=receive_updates,
        connection_retries=1, request_retries=1, retry_delay=1, flood_sleep_threshold=0,
    )


async def authorize(api_id, api_hash, *, phone, qr_ready, ask, cancelled):
    client = new_client(api_id, api_hash, receive_updates=phone is None)
    try:
        await asyncio.wait_for(client.connect(), timeout=15)
        try:
            if phone:
                sent = await client.send_code_request(phone)
                code = await ask('Код входа', 'Введи код, который Telegram прислал для этого входа.')
                await client.sign_in(phone, code.strip(), phone_code_hash=sent.phone_code_hash)
            else:
                while not cancelled.is_set():
                    login = await client.qr_login()
                    qr_ready(login.url)
                    try:
                        await login.wait()
                        break
                    except asyncio.TimeoutError:
                        continue
                else:
                    raise TelegramAccessError('Вход отменён.')
        except SessionPasswordNeededError:
            password = await ask('Пароль Telegram', 'Введи облачный пароль двухэтапной проверки Telegram.')
            await client.sign_in(password=password)
        me = await client.get_me()
        if me is None:
            raise TelegramAccessError('Telegram не подтвердил вход.')
        return {'id': me.id, 'label': utils.get_display_name(me), 'session': client.session.save()}
    finally:
        await client.disconnect()


def normalize(value):
    return ' '.join(re.findall(r'\w+', value.casefold().replace('ё', 'е')))


def group_slot(query, settings):
    for role, names in (('primary', settings['prefixes']), ('secondary', settings['chats'])):
        for name in names:
            title = normalize(name)
            if title and (query == title or title.startswith(query + ' ') or query.startswith(title + ' ')):
                return role
    return None


def allows_dialog(dialog, role, settings):
    if dialog.is_user:
        return settings['personal'] and not (dialog.entity.is_self or dialog.entity.bot or dialog.entity.id == 777000)
    title = normalize(dialog.name)
    if role == 'primary':
        return any(title == prefix or title.startswith(prefix + ' ')
                   for name in settings['prefixes'] if (prefix := normalize(name)))
    return any(title == normalize(name) for name in settings['chats'])


@asynccontextmanager
async def open_dialog(chat, settings, *, account=None, exact=False):
    config = load_access()
    signed_in = config['accounts']
    if not signed_in:
        raise TelegramAccessError('Вход Капри в Telegram ещё не завершён.')
    query = normalize(chat)
    group_role = group_slot(query, settings)
    if account and group_role and account != group_role:
        raise TelegramAccessError('Этот чат настроен для другой учётки Telegram.')
    requested_role = group_role or account
    roles = [role for role in signed_in if requested_role in (None, role)]
    if not roles:
        raise TelegramAccessError('Сначала подключи учётку Telegram, в которой находится этот чат.')

    clients = {}
    matches = []
    try:
        for role in roles:
            api_id, api_hash = app_credentials(config, role)
            client = clients[role] = new_client(api_id, api_hash, signed_in[role]['session'])
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramAccessError('Сеанс Telegram истёк. Подключи эту учётку заново.')
            async for dialog in client.iter_dialogs():
                if not allows_dialog(dialog, role, settings):
                    continue
                username = getattr(dialog.entity, 'username', None) or ''
                exact_match = (dialog.name.casefold() == chat.casefold()
                               or bool(username) and username.casefold() == chat.lstrip('@').casefold())
                if exact:
                    if exact_match:
                        matches.append((2, role, dialog))
                    continue
                names = {normalize(dialog.name), normalize(username)}
                if any(name.startswith(query) for name in names):
                    score = 2 if exact_match else int(query in names)
                    matches.append((score, role, dialog))
        best = max((score for score, _, _ in matches), default=-1)
        found = [(role, dialog) for score, role, dialog in matches if score == best]
        if not found:
            if exact:
                raise TelegramAccessError('Укажи точное название доступного чата или @username собеседника.')
            raise TelegramAccessError('Такого чата нет среди подключённых личных переписок и выбранных групп.')
        if len(found) > 1:
            raise AmbiguousTelegramChat(found)
        role, dialog = found[0]
        yield clients[role], role, dialog
    except RPCError as error:
        raise TelegramAccessError(f'Telegram вернул ошибку ({type(error).__name__}).') from None
    finally:
        await asyncio.gather(*(client.disconnect() for client in clients.values()), return_exceptions=True)


async def recent_messages(chat, day, limit, settings, *, account=None, before=None):
    async with open_dialog(chat, settings, account=account) as (client, role, dialog):
        start = datetime.combine(day, time.min).astimezone(timezone.utc) if day else None
        end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc) if day else None
        if before:
            end = min(end, before) if end else before
        options = {'offset_date': end} if end else {}
        messages = []
        cursor = None
        last_in_page = None
        fetched = 0
        async for message in client.iter_messages(dialog.entity, limit=limit + 1, **options):
            stamp = message.date
            if start and stamp < start:
                break
            if fetched == limit:
                cursor = last_in_page
                break
            last_in_page = stamp.astimezone().isoformat()
            fetched += 1
            if message.message and not message.action:
                messages.append({
                    'time': last_in_page,
                    'sender': 'Ты' if message.out else (utils.get_display_name(message.sender) or 'Собеседник')[:120],
                    'text': message.message[:1200],
                })
        return {'source': 'Telegram', 'chat': dialog.name, 'account': role,
                'date': day.isoformat() if day else None, 'messages': list(reversed(messages)),
                **({'before': cursor} if cursor else {})}


async def send_message(chat, text, settings, *, account=None):
    async with open_dialog(chat, settings, account=account, exact=True) as (client, role, dialog):
        try:
            sent = await client.send_message(dialog.entity, text, parse_mode=None)
        except RPCError as error:
            raise TelegramAccessError(f'Telegram не подтвердил отправку ({type(error).__name__}).') from None
        return {'status': 'sent', 'chat': dialog.name, 'account': role, 'message_id': sent.id}
