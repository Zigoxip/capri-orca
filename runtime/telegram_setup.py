"""Local authorization window for the two Telegram accounts used by Capri."""

import asyncio
from pathlib import Path
from queue import Empty, Queue
import re
import sys
from threading import Event, Thread
import tkinter as tk
from tkinter import simpledialog, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))

from telegram_access import TelegramAccessError, app_credentials, authorize, load_access, save_access
import qrcode


ACCOUNTS = {'Первая учётная запись': 'primary', 'Вторая учётная запись': 'secondary'}
ERRORS = {
    'ApiIdInvalidError': 'Telegram отклонил API ID или API hash. Сверь значения на странице приложения.',
    'PhoneCodeInvalidError': 'Telegram отклонил код. Запусти вход ещё раз и введи новый код.',
    'PasswordHashInvalidError': 'Telegram отклонил пароль. Проверь пароль двухэтапной проверки.',
    'FloodWaitError': 'Telegram ограничил частоту входов. Повтори попытку позже.',
}


class ClipboardEntry(ttk.Entry):
    def __init__(self, parent, **options):
        super().__init__(parent, **options)
        self.bind('<Control-KeyPress>', self.control_key)
        self.bind('<<Paste>>', self.paste_key)
        self.bind('<Shift-Insert>', self.paste_key)

    def paste(self):
        if self.instate(['disabled']) or self.instate(['readonly']):
            return True
        try:
            value = self.clipboard_get().strip()
        except tk.TclError:
            return False
        if not value:
            return False
        self.delete(0, tk.END)
        self.insert(0, value)
        return True

    def paste_key(self, _event):
        self.paste()
        return 'break'

    def control_key(self, event):
        if event.keycode == 86 or event.keysym.lower() == 'v':
            return self.paste_key(event)
        return None


class EntryDialog(simpledialog.Dialog):
    def __init__(self, parent, title, prompt, *, masked=False):
        self.prompt = prompt
        self.masked = masked
        super().__init__(parent, title)

    def body(self, master):
        ttk.Label(master, text=self.prompt, wraplength=355).grid(row=0, columnspan=2, sticky='w')
        self.field = ClipboardEntry(master, width=28, show='•' if self.masked else '')
        self.field.grid(row=1, column=0, padx=(0, 8), pady=8)
        ttk.Button(master, text='Вставить', command=self.field.paste).grid(row=1, column=1)
        return self.field

    def apply(self):
        self.result = self.field.get()


class SetupWindow:
    def __init__(self, window, secondary=False):
        self.window = window
        self.closed = Event()
        self.messages = Queue()
        self.config = load_access()
        window.title('Капри · доступ к Telegram')
        window.protocol('WM_DELETE_WINDOW', self.close)
        window.resizable(False, False)

        panel = ttk.Frame(window, padding=20)
        panel.grid(sticky='nsew')
        ttk.Label(panel, text='Подключить Telegram', font=('Segoe UI', 16, 'bold')).grid(
            row=0, column=0, columnspan=3, sticky='w', pady=(0, 12))
        ttk.Label(panel, text='API ID').grid(row=1, column=0, sticky='w', pady=4)
        self.app_id = ClipboardEntry(panel, width=31)
        self.app_id.grid(row=1, column=1, sticky='ew', padx=(12, 0), pady=4)
        ttk.Button(panel, text='Вставить', command=lambda: self.paste(self.app_id)).grid(
            row=1, column=2, padx=(8, 0))
        ttk.Label(panel, text='API hash').grid(row=2, column=0, sticky='w', pady=4)
        self.app_hash = ClipboardEntry(panel, width=31, show='•')
        self.app_hash.grid(row=2, column=1, sticky='ew', padx=(12, 0), pady=4)
        ttk.Button(panel, text='Вставить', command=lambda: self.paste(self.app_hash)).grid(
            row=2, column=2, padx=(8, 0))
        ttk.Label(panel, text='Учётка').grid(row=3, column=0, sticky='w', pady=5)
        self.account = ttk.Combobox(panel, values=list(ACCOUNTS), width=33, state='readonly')
        self.account.grid(row=3, column=1, sticky='ew', padx=(12, 0), pady=5)
        self.account.current(1 if secondary or 'primary' in self.config['accounts'] else 0)
        self.account.bind('<<ComboboxSelected>>', self.load_keys)
        self.load_keys()
        self.qr = ttk.Button(panel, text='Войти по QR', command=lambda: self.start(False))
        self.qr.grid(row=4, column=0, sticky='ew', pady=(10, 0))
        self.sms = ttk.Button(panel, text='Войти по номеру', command=lambda: self.start(True))
        self.sms.grid(row=4, column=1, sticky='w', padx=(12, 0), pady=(10, 0))

        self.status = tk.StringVar()
        self.set_status()
        ttk.Label(panel, textvariable=self.status, wraplength=410, justify='left').grid(
            row=5, column=0, columnspan=3, sticky='w', pady=(12, 0))
        self.canvas = tk.Canvas(panel, width=300, height=300, highlightthickness=0, background='white')
        self.canvas.grid(row=6, column=0, columnspan=3, pady=(12, 0))
        self.canvas.grid_remove()
        self.window.after(120, self.read_events)

    def set_status(self, prefix=''):
        connected = [label for label, slot in ACCOUNTS.items() if slot in self.config['accounts']]
        status = 'Подключены: ' + ', '.join(connected) if connected else 'Вставь API ID и API hash из настроек приложения.'
        self.status.set((prefix + '\n' if prefix else '') + status)

    def paste(self, field):
        if not field.paste():
            self.set_status('В буфере нет текста. Скопируй значение на странице Telegram.')

    def load_keys(self, event=None):
        role = ACCOUNTS[self.account.get()]
        api_id, api_hash = app_credentials(self.config, role)
        for field, value in ((self.app_id, api_id), (self.app_hash, api_hash)):
            field.delete(0, tk.END)
            field.insert(0, str(value))

    def set_busy(self, busy):
        for control in (self.qr, self.sms, self.account, self.app_id, self.app_hash):
            control.state(['disabled'] if busy else ['!disabled'])

    def start(self, use_phone):
        api_id, api_hash = self.app_id.get().strip(), self.app_hash.get().strip()
        if not api_id.isdecimal() or int(api_id) == 0 or not re.fullmatch(r'[0-9a-f]{32}', api_hash, re.I):
            self.set_status('Проверь API ID и API hash.')
            return
        phone = None
        if use_phone:
            phone = EntryDialog(self.window, 'Номер Telegram',
                                'Номер учётки в международном формате.').result
            if not phone:
                return
        slot = ACCOUNTS[self.account.get()]
        self.set_busy(True)
        self.status.set('Подключаюсь к Telegram…')
        worker = Thread(target=self.login, args=(slot, int(api_id), api_hash, phone), daemon=True)
        worker.start()

    def ask_user(self, title, prompt):
        response = Queue()
        self.messages.put(('ask', (response, title, prompt)))
        while not self.closed.is_set():
            try:
                answer = response.get(timeout=0.25)
            except Empty:
                continue
            if answer is not None:
                return answer
            break
        raise TelegramAccessError('Вход отменён.')

    def login(self, slot, api_id, api_hash, phone):
        async def ask(title, prompt):
            return await asyncio.to_thread(self.ask_user, title, prompt)

        def display_qr(url):
            qr = qrcode.QRCode(border=4)
            qr.add_data(url)
            self.messages.put(('qr', qr.get_matrix()))

        try:
            record = asyncio.run(authorize(api_id, api_hash, phone=phone, qr_ready=display_qr,
                                           ask=ask, cancelled=self.closed))
            if self.closed.is_set():
                return
            config = load_access()
            if any(other_slot != slot and other['id'] == record['id']
                   for other_slot, other in config['accounts'].items()):
                raise TelegramAccessError('Уже подключена эта учётка. Выбери другой аккаунт в Telegram.')
            config.setdefault('api_id', api_id)
            config.setdefault('api_hash', api_hash)
            record.update(api_id=api_id, api_hash=api_hash)
            config['accounts'][slot] = record
            save_access(config)
            self.messages.put(('done', config))
        except TelegramAccessError as error:
            self.messages.put(('error', str(error)))
        except Exception as error:
            kind = type(error).__name__
            self.messages.put(('error', ERRORS.get(kind, f'Вход не завершён ({kind}).')))

    def show_qr(self, matrix):
        self.canvas.delete('all')
        block = 300 // len(matrix)
        start = (300 - len(matrix) * block) // 2
        for i, row in enumerate(matrix):
            for j, dark in enumerate(row):
                if dark:
                    x, y = start + j * block, start + i * block
                    self.canvas.create_rectangle(x, y, x + block, y + block, fill='black', outline='')
        self.canvas.grid()
        self.status.set('В Telegram на телефоне открой Настройки → Устройства → Подключить устройство '
                        'и отсканируй код выбранной учёткой.')

    def read_events(self):
        while not self.closed.is_set():
            try:
                event, value = self.messages.get_nowait()
            except Empty:
                break
            if event == 'qr':
                self.show_qr(value)
            else:
                self.canvas.grid_remove()
                if event == 'ask':
                    response, title, text = value
                    response.put(EntryDialog(self.window, title, text, masked=True).result)
                    continue
                self.set_busy(False)
                if event == 'done':
                    self.config = value
                    if len(value['accounts']) == 1:
                        self.account.current(1 if 'primary' in value['accounts'] else 0)
                    self.load_keys()
                    self.set_status('Готово. Историю уже можно запросить в чате Капри.'
                                    if len(value['accounts']) == 2 else 'Учётка подключена.')
                else:
                    self.set_status(value)
        if not self.closed.is_set():
            self.window.after(120, self.read_events)

    def close(self):
        self.closed.set()
        self.window.destroy()


if __name__ == '__main__':
    root = tk.Tk()
    SetupWindow(root, secondary='--secondary' in sys.argv[1:])
    root.mainloop()
