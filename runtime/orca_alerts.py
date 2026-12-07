"""Codex waiting and blocked notifications for Capri."""

import json
import re
import subprocess
import threading


ORCA_ALERT_LENGTH = 205
HIDDEN = subprocess.CREATE_NO_WINDOW
WAITING_STATES = {'waiting', 'blocked'}


def excerpt(value, length, *, keep_end=False):
    if not isinstance(value, str):
        return ''
    clean = ' '.join(value.split())
    clean = re.sub(
        r'(?i)bearer\s+\S+|(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{10,}'
        r'|(?:api[_ -]?key|password|token|secret)\s*[:=]\s*\S+',
        '[скрыто]', clean,
    )
    if keep_end and len(clean) > length:
        head = length // 4
        return clean[:head].rstrip() + ' … ' + clean[-(length - head - 3):].lstrip()
    return clean[:length]


def agent_data(orca, *args, timeout):
    result = subprocess.run(
        [orca, 'agent', *args, '--environment', 'local', '--json'],
        timeout=timeout, check=True, creationflags=HIDDEN, capture_output=True, encoding='utf-8',
    )
    response = json.loads(result.stdout)
    if not response.get('ok') or not isinstance(response.get('result'), dict):
        raise RuntimeError('Orca returned no agent data')
    return response['result']


def waiting_sessions(orca):
    agents = agent_data(orca, 'list', timeout=7).get('agents')
    if not isinstance(agents, list):
        raise ValueError('Orca returned no agent snapshot')
    return {
        item['orcaSessionId']: {
            'state': item['state'], 'title': item.get('title'), 'workspace': item.get('workspace'),
            'last_reply': item.get('lastAssistantMessage'),
        }
        for item in agents if item.get('agent') == 'codex' and item.get('orcaSessionId')
        and item.get('state') in WAITING_STATES
    }


def orca_context(orca, session_id, item):
    context = {
        'state': item['state'], 'title': excerpt(item.get('title'), 100),
        'workspace': excerpt(item.get('workspace'), 100),
    }
    try:
        entries = agent_data(orca, 'read', session_id, '--limit', '100', timeout=4).get('entries', [])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        entries = []
    for entry in reversed(entries):
        if entry.get('kind') != 'message':
            continue
        role = entry.get('role')
        if role == 'user':
            context['user'] = excerpt(entry.get('text'), 420, keep_end=True)
            break
        if role == 'assistant' and not context.get('assistant'):
            context['assistant'] = excerpt(entry.get('text'), 720, keep_end=True)
    if not context.get('assistant'):
        context['previous_reply'] = excerpt(item.get('last_reply'), 200, keep_end=True)
    return context


def fallback_notice(context):
    subject = context.get('title') or context.get('workspace')
    assistant = context.get('assistant', '')
    question = re.search(r'(?:^|[.!?]\s+)([^.!?]{8,132}\?)\s*$', assistant)
    if question:
        heading = f'Чумба, Codex в «{excerpt(subject, 48)}».' if subject else 'Чумба, вопрос от Codex.'
        return f'{heading} {question[1]}'
    where = f' по задаче «{excerpt(subject, 85)}»' if subject else ' в Orca'
    if context['state'] == 'blocked':
        return f'Чумба, Codex застрял{where}. Ему нужно твоё решение.'
    return f'Чумба, Codex ждёт твоего ответа{where}.'


def notice_line(text):
    clean = excerpt(text.replace('**', '').replace(chr(96), ''), ORCA_ALERT_LENGTH + 1)
    if len(clean) > ORCA_ALERT_LENGTH:
        clean = clean[:ORCA_ALERT_LENGTH - 1].rsplit(' ', 1)[0].rstrip(' ,.:') + '…'
    return clean


class WaitingNotice:
    def __init__(self, avatar):
        self.avatar = avatar
        self.text = None
        self.marked = False

    def show(self, text):
        self.avatar('say ' + text)
        self.text = text
        self.avatar('mood needs_you')
        self.marked = True

    def visible(self, state):
        return self.text is not None and state.get('bubble') == self.text and not state.get('collapsed')

    def clear(self, keep_waiting=False):
        if self.text is None and (keep_waiting or not self.marked):
            return
        state = json.loads(self.avatar('state'))
        if self.marked and not keep_waiting:
            session = state.get('session') or {}
            mood = session.get('mood') or 'idle'
            if (state.get('mood') == 'needs_you' and mood != 'needs_you'
                    and not (state.get('prompt_ui') or session.get('prompt'))):
                self.avatar('mood ' + mood)
            self.marked = False
        if self.visible(state):
            try:
                self.avatar('collapse')
            except RuntimeError as error:
                if 'error: no bubble' not in str(error):
                    raise
        self.text = None


class ResolvedWait:
    def __init__(self, alerts, key, item):
        self.alerts = alerts
        self.key = key
        self.item = item

    def is_set(self):
        return self.alerts.stopped.is_set() or self.alerts.current.get(self.key) is not self.item


class OrcaAlerts:
    """Track one reply per current Orca request and cancel obsolete work."""

    def __init__(self, avatar, generate, speak, stopped, log):
        self.avatar = avatar
        self.generate = generate
        self.speak = speak
        self.stopped = stopped
        self.log = log
        self.notice = WaitingNotice(avatar)
        self.current = {}
        self.pending = {}
        self.shown = None
        self.changed = threading.Condition()
        self.worker = threading.Thread(target=self.work, daemon=True)
        self.worker.start()

    def update(self, snapshot, orca):
        with self.changed:
            previous = self.current
            self.current = {key: previous[key] if previous.get(key) == item else item
                            for key, item in snapshot.items()}
            self.pending = {key: (exe, item) for key, (exe, item) in self.pending.items()
                            if self.current.get(key) is item}
            for key, item in self.current.items():
                if previous.get(key) is not item:
                    self.pending[key] = (orca, item)
            if self.shown is not None:
                key, item = self.shown
                if self.current.get(key) is not item:
                    self.notice.clear(keep_waiting=bool(self.current))
                    self.shown = None
            if not self.current:
                self.notice.clear()
            self.changed.notify_all()

    def close(self):
        with self.changed:
            self.changed.notify_all()
        self.worker.join(timeout=3)

    def work(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.pending or self.stopped.is_set())
                if self.stopped.is_set():
                    return
                key = next(iter(self.pending))
                orca, item = self.pending.pop(key)
            resolved = ResolvedWait(self, key, item)
            context = orca_context(orca, key, item)
            if resolved.is_set():
                continue
            try:
                text = notice_line(self.generate(context, resolved))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                if resolved.is_set():
                    continue
                self.log(f'Orca alert generation unavailable: {type(error).__name__}')
                text = ''
            generated = bool(text)
            text = text or notice_line(fallback_notice(context))
            if self.publish(key, item, text, resolved):
                self.log(f'Orca {item["state"]} alert displayed ({"model" if generated else "context fallback"})')
                if self.speak is not None:
                    self.speak(text, resolved)

    def publish(self, key, item, text, resolved):
        while not resolved.is_set():
            with self.changed:
                if resolved.is_set():
                    break
                try:
                    state = json.loads(self.avatar('state'))
                    session = state.get('session') or {}
                    voice = state.get('voice') or {}
                    if any((session.get('busy'), session.get('prompt'), state.get('prompt_ui'),
                            voice.get('mic_open'), voice.get('speaking'), self.notice.visible(state))):
                        self.changed.wait(timeout=0.5)
                        continue
                    self.notice.show(text)
                    self.shown = (key, item)
                    return True
                except (OSError, ValueError, RuntimeError):
                    self.changed.wait(timeout=1)
        return False
