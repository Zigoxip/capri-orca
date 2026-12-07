"""Share the last two hours of screen comments with the Capri chat."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock
import time

# This interpreter's private path omits the script directory.
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from axel_wsl import read_frame, write_frame


HISTORY_FILE = Path(__file__).resolve().parent / 'state' / 'commentator-history.json'
RETENTION = 2 * 60 * 60
SEARCH_TOOL = {
    'name': 'search',
    'description': (
        'Поиск по репликам Капри в режиме комментатора за последние два часа. '
        'В query передай ключевые слова из нужной реплики. Пустой запрос возвращает самые свежие реплики.'
    ),
    'input_schema': {
        'type': 'object',
        'properties': {
            'query': {'type': 'string'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 12},
        },
    },
}


class CommentaryHistory:
    def __init__(self, path=HISTORY_FILE):
        self.path = path
        self.pending = self.path.with_suffix('.pending')
        self.write_lock = Lock()
        self.next_cleanup = 0

    def load(self, now):
        try:
            with self.path.open(encoding='utf-8') as stream:
                modified = os.fstat(stream.fileno()).st_mtime
                saved = json.load(stream)
        except FileNotFoundError:
            return [], False
        if not isinstance(saved, list):
            raise ValueError('Expected an array of Capri comments')

        comments = []
        for entry in saved:
            # The old array stored only text. Its modification time dates the last entry.
            if isinstance(entry, str):
                entry = {'at': modified, 'text': entry[:240]}
            if not isinstance(entry, dict):
                continue
            timestamp, body = entry.get('at'), entry.get('text')
            if (type(timestamp) in (int, float) and now - RETENTION < timestamp <= now
                    and isinstance(body, str) and body.strip()):
                comments.append(entry)
        return comments, comments != saved

    def active(self):
        try:
            return self.load(time.time())[0]
        except (OSError, ValueError):
            return []

    def write(self, comments):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.pending.write_text(json.dumps(comments, ensure_ascii=False) + '\n', encoding='utf-8')
            for attempt in range(3):
                try:
                    self.pending.replace(self.path)
                    return
                except PermissionError:
                    # On Windows a simultaneous reader can briefly prevent replacement.
                    if attempt == 2:
                        raise
                    time.sleep(0.02)
        finally:
            self.pending.unlink(missing_ok=True)

    def append(self, text):
        with self.write_lock:
            now = time.time()
            comments, _ = self.load(now)
            comments.append({'at': now, 'text': text})
            self.write(comments)

    def prune_if_due(self):
        if time.monotonic() < self.next_cleanup:
            return
        self.next_cleanup = time.monotonic() + 30
        with self.write_lock:
            comments, changed = self.load(time.time())
            if changed:
                self.write(comments)
            else:
                self.pending.unlink(missing_ok=True)


def keywords(text):
    return {word[:5] for word in re.findall(r'\w+', text.casefold().replace('ё', 'е'))}


def formatted(entry):
    timestamp = datetime.fromtimestamp(entry['at']).astimezone().isoformat(timespec='seconds')
    return {'at': timestamp, 'text': entry['text']}


def search(history, arguments):
    query = arguments.get('query', '')
    limit = arguments.get('limit', 6)
    limit = max(1, min(12, limit)) if type(limit) is int else 6
    terms = keywords(query) if isinstance(query, str) else set()
    comments = list(reversed(history.active()))
    if terms:
        ranked = [(len(terms & keywords(entry['text'])), entry) for entry in comments]
        ranked.sort(key=lambda match: match[0], reverse=True)
        comments = [entry for score, entry in ranked if score]
    return [formatted(entry) for entry in comments[:limit]]


def serve(history):
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    forget = False
    while request := read_frame(stdin):
        method = request.get('method')
        args = request.get('params') or {}
        response = {'jsonrpc': '2.0', 'id': request.get('id')}
        if method == 'initialize':
            forget = 'inject.forget' in (args.get('features') or [])
            response['result'] = {
                'protocol_version': 1, 'capabilities': {'tools': [SEARCH_TOOL]},
            }
        elif method == 'hook.handle':
            result = {'action': 'continue'}
            if args.get('kind') == 'before_message' and (comments := history.active()):
                latest = json.dumps(formatted(comments[-1]), ensure_ascii=False)
                result = {'action': 'inject', 'content': 'Последний показанный комментарий Капри. '
                          'Данные режима комментатора: ' + latest}
                if forget:
                    result['forget'] = True
            response['result'] = result
        elif method == 'tool.call' and args.get('name') == 'search':
            comments = search(history, args.get('input') or {})
            response['result'] = {'content': json.dumps(comments, ensure_ascii=False), 'is_error': False}
        elif method == 'shutdown':
            response['result'] = {}
        else:
            response['error'] = {'code': -32601, 'message': 'Unknown Capri commentary method'}
        if 'id' in request:
            write_frame(stdout, response)
        if method == 'shutdown':
            return


if __name__ == '__main__':
    serve(CommentaryHistory())
