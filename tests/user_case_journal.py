"""Private acceptance-only intents; never authorizes replay or product writes."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import re
import urllib.parse
import tempfile
import threading
import time

from shared.settings import DATA
from shared.runtime_config import value as configured

MAX_BODY = 2 * 1024 * 1024
MAX_REQUEST = 256 * 1024
MAX_RECORDS = 128


@contextmanager
def wall_deadline(seconds):
    """Serial Linux helper preserving an earlier enclosing deadline."""
    if threading.current_thread() is not threading.main_thread() or not 0 < seconds <= 1800:
        raise ValueError('A serial bounded acceptance deadline is required before network I/O')
    previous = signal.getsignal(signal.SIGALRM)
    prior, interval = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    def expired(*_):
        raise TimeoutError('Original acceptance deadline expired; retain identities, do not replay')
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(seconds, prior) if prior else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if prior:
            signal.setitimer(signal.ITIMER_REAL, max(.000001, prior - (time.monotonic() - started)), interval)


def validate_receipt(method, path, status, payload):
    """Require identities only on API routes whose successful receipts define them."""
    if method != 'POST' or not 200 <= status < 300:
        return
    identifier = None
    if path == '/api/conversations':
        identifier = 'id'
    elif re.fullmatch(r'/api/conversations/[^/]+/(messages|interactions/[^/]+/responses)', path):
        identifier = 'turn_id'
    elif re.fullmatch(r'/api/conversations/[^/]+/assets/uploads(?:/[^/]+/complete)?', path):
        identifier = 'id'
    if identifier and (not isinstance(payload.get(identifier), str)
                       or not re.fullmatch(r'[0-9a-f]{32}', payload[identifier])):
        raise ValueError('Successful original API receipt has no valid ' + identifier)
    if re.fullmatch(r'/api/conversations/[^/]+/assets/uploads', path):
        url = payload.get('url')
        if not isinstance(url, str) or not 1 <= len(url) <= 8192:
            raise ValueError('Successful upload intent has no bounded target URL')
        target = urllib.parse.urlsplit(url)
        if (target.scheme not in ('https', 'http') or not target.hostname or target.username or target.password
                or (target.scheme == 'http' and target.hostname not in ('127.0.0.1', 'localhost', '::1'))):
            raise ValueError('Successful upload intent target is unsafe')
        headers = payload.get('headers', {})
        if (not isinstance(headers, dict) or len(headers) > 16
                or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 128 or len(v) > 8192
                       for k, v in headers.items())):
            raise ValueError('Successful upload intent headers are invalid')


class UserJournal:
    def __init__(self, *, timeout):
        parent = DATA / 'real-machine-results'
        parent.mkdir(parents=True, exist_ok=True)
        self.directory = Path(tempfile.mkdtemp(prefix='user-intents-', dir=parent))
        self.path = self.directory / 'journal.json'
        self.blocked = False
        self.state = {'schema_version': 1, 'scope': 'owned acceptance original requests, no automatic replay',
                      'identity': {}, 'requests': [], 'timeout_seconds': timeout,
                      'cost_scope': 'existing director/search/review/sandbox budgets; no generation approval',
                      'cleanup_complete': False, 'acceptance_config_snapshot': {key: configured(key) for key in (
                          'DSH_MODEL_REQUEST_LIMIT','DSH_PROXY_TOTAL_SECONDS','DSH_TOOL_TIMEOUT_SECONDS',
                          'DISCOVERY_TIMEOUT_SECONDS','REFERENCE_ANALYSIS_MODEL_CALL_LIMIT',
                          'REFERENCE_ANALYSIS_TIMEOUT_SECONDS','VIDEO_REVIEW_TIMEOUT_SECONDS',
                          'SANDBOX_REQUEST_BUDGET','SANDBOX_TASK_SECONDS')}}
        self.save()
        self._sync(parent)
        print(json.dumps({'event': 'real_case.journal', 'path': str(self.path)}), flush=True)

    @staticmethod
    def _sync(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(fd)
        finally: os.close(fd)

    def save(self):
        raw = (json.dumps(self.state, ensure_ascii=False, sort_keys=True) + '\n').encode()
        if len(raw) > 1024 * 1024:
            self.blocked = True
            raise ValueError('Owned request journal exceeds one MiB')
        temporary = self.directory / 'pending.tmp'
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as out:
                out.write(raw); out.flush(); os.fsync(out.fileno())
            os.replace(temporary, self.path)
            self._sync(self.directory)
        except BaseException:
            self.blocked = True
            raise

    def identity(self, **values):
        for key, value in values.items():
            if key not in {'username', 'password', 'uid', 'cid', 'last_turn_id'}:
                raise ValueError('Unknown private identity field')
            previous = self.state['identity'].get(key)
            if key != 'last_turn_id' and previous is not None and previous != value:
                raise ValueError('Original identity cannot change')
        self.state['identity'].update(values)
        self.save()

    def begin(self, method, path, body, *, metadata=None):
        if self.blocked:
            raise RuntimeError('Original request is unresolved; no new side effect or cleanup')
        if len(self.state['requests']) >= MAX_RECORDS or len(body or b'') > MAX_REQUEST:
            raise ValueError('Owned request count or body limit exceeded before submission')
        record = {'ordinal': len(self.state['requests']) + 1, 'method': method, 'path': path,
                  'body_sha256': hashlib.sha256(body or b'').hexdigest(),
                  'body': (body or b'').decode('utf-8'), 'state': 'intent', 'attempts': 0}
        if metadata: record['metadata'] = metadata
        self.state['requests'].append(record)
        self.blocked = True
        self.save()
        return record

    def attempted(self, record):
        record['attempts'] += 1
        self.save()

    def resolved(self, record, status, payload, *, rejected=False):
        record['http_status'] = status
        record['state'] = 'rejected' if rejected else 'received'
        record['receipt'] = {key: payload[key] for key in ('id', 'turn_id', 'status')
                             if key in payload and isinstance(payload[key], (str, int, bool))}
        self.save()
        self.blocked = False

    def unknown(self, record, error):
        self.blocked = True
        record.update(state='unknown', error_type=type(error).__name__, reason='original_response_unconfirmed_no_retry')
        try: self.save()
        except Exception: pass  # Preserve original exception; intent already durable.

    def cleanup(self, result):
        self.state['cleanup'] = result
        self.state['cleanup_complete'] = bool(result.get('cleanup_complete'))
        self.save()
