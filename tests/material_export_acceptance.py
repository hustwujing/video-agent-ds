"""Owned live-export acceptance state; no worker, retry or remote reconciliation."""
import copy
from contextlib import contextmanager
import hashlib
import json
import io
import os
from pathlib import Path
import re
import shutil
import stat
import signal
from threading import current_thread, main_thread
import urllib.error
import urllib.request

from shared import accounts, db, material_exports as exports
from shared.runtime_config import value
from shared.storage_budget import require_data_path
from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector
from scripts.real_machine_hooks import DirectToolEvidence

ID = re.compile(r'[0-9a-f]{32}')
ROLES = {'api', 'media', 'dsh', 'gateway'}
MAX_JSON = 128 * 1024


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_new(path, data):
    raw = (json.dumps(data, ensure_ascii=True, sort_keys=True) + '\n').encode()
    if len(raw) > MAX_JSON:
        raise ValueError('Export acceptance JSON exceeds limit')
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    sync_directory(Path(path).parent)


def read_private(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON or info.st_mode & 0o077:
            raise ValueError('Invalid private export evidence file')
        raw = stream.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise ValueError('Private export evidence exceeds limit')
        return json.loads(raw)


class Journal:
    def __init__(self, output, scope):
        if scope not in {'selected', 'all'}:
            raise ValueError('Invalid export scope')
        self.output = Path(output).absolute()
        require_data_path(self.output.parent)
        originals = [self.output, self.output.with_suffix('.zip'), self.output.with_suffix('.png'),
                     self.output.with_name(self.output.stem + '-confirm.png')]
        if any(path.exists() or path.is_symlink() for path in originals):
            raise ValueError('Original export artifacts must not be overwritten')
        self.directory = self.output.with_suffix(self.output.suffix + '.owned')
        self.directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        sync_directory(self.directory.parent)
        self.state = {'execution_id': db.ident(), 'scope': scope, 'requests': [], 'owner_id': None,
                      'business_passed': False, 'cleanup_complete': False, 'sequence': 0}
        self.credentials = {'username': 'real-export-' + db.ident()[:12], 'password': db.ident()}
        write_new(self.directory / 'registration.json', self.credentials)
        self.save('before_registration')

    def save(self, phase):
        if self.state['sequence'] >= 32:
            raise ValueError('Export journal transition limit exceeded')
        self.state['sequence'] += 1
        self.state['phase'] = phase
        write_new(self.directory / ('journal-%03d.json' % self.state['sequence']), self.state)

    def bind_owner(self, uid, cookies):
        if not isinstance(uid, str) or not ID.fullmatch(uid) or self.state['owner_id'] is not None:
            raise ValueError('Invalid export fixture owner binding')
        session = [{'name': c.name, 'value': c.value} for c in cookies]
        if len(session) != 1 or session[0]['name'] != 'xiaobai_session' or not session[0]['value']:
            raise ValueError('Exactly one original session is required')
        self.state['owner_id'] = uid
        write_new(self.directory / 'session.json', {'owner_id': uid, 'cookies': session})
        self.save('owner_and_original_session_bound')

    def intent(self, scope, selected):
        if not self.state['owner_id'] or self.state['requests']:
            raise ValueError('Original submission intent already recorded or owner missing')
        body = {'request_id': db.ident(), 'scope': scope, 'item_ids': selected}
        self.state['requests'].append({'body': body, 'job_id': None})
        self.save('original_request_before_post')
        return body

    def accepted(self, job):
        if (not isinstance(job, str) or not ID.fullmatch(job) or not self.state['requests']
                or self.state['requests'][0]['job_id'] is not None):
            raise ValueError('Invalid original export receipt')
        self.state['requests'][0]['job_id'] = job
        self.save('original_export_accepted')

    def browser_receipt(self):
        intent = read_private(self.directory / 'browser-intent.json')
        receipt = read_private(self.directory / 'browser-receipt.json')
        body = intent.get('body', {})
        if (intent.get('owner_id') != self.state['owner_id'] or receipt.get('owner_id') != self.state['owner_id']
                or receipt.get('request_id') != body.get('request_id') or not ID.fullmatch(str(receipt.get('job_id', '')))
                or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', str(body.get('request_id', '')))
                or body.get('scope') != 'selected' or not isinstance(body.get('item_ids'), list)
                or len(body['item_ids']) != 1 or not ID.fullmatch(str(body['item_ids'][0]))):
            raise ValueError('Browser original submission identity mismatch')
        if len(self.state['requests']) != 1 or receipt['job_id'] == self.state['requests'][0]['job_id']:
            raise ValueError('Unexpected browser export receipt')
        self.state['requests'].append({'body': body, 'job_id': receipt['job_id']})
        self.save('browser_original_export_accepted')
        return receipt['job_id']


@contextmanager
def http_deadline(seconds):
    # This test entry is serial on Linux. A process alarm interrupts headers and
    # body reads as well as connection waits; it never leaves a request thread.
    if current_thread() is not main_thread() or not 0 < seconds <= 1800 or signal.getitimer(signal.ITIMER_REAL)[0]:
        raise ValueError('Serial HTTP deadline is unavailable before submission')
    previous = signal.getsignal(signal.SIGALRM)
    def expired(*_):
        raise TimeoutError('Original export HTTP total deadline exceeded; do not replay')
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def call_once(client, method, path, body=None, *, expected=(200, 201, 202), timeout=60):
    """No request replay; bounded same-origin API response, no redirect."""
    from run_real_user_chaos_matrix import BASE
    if not 0 < timeout <= 60:
        raise ValueError('API total deadline exceeds limit')
    if not path.startswith('/api/'):
        raise ValueError('Only exact API routes are accepted')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(client.cookies), NoRedirect())
    raw = None if body is None else json.dumps(body).encode()
    if raw is not None and len(raw) > 65536:
        raise ValueError('API request exceeds limit')
    request = urllib.request.Request(BASE + path, data=raw, method=method,
                                     headers={'Content-Type': 'application/json'} if raw is not None else {})
    with http_deadline(timeout):
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status = response.code
            data = response.read(2 * 1024**2 + 1)
    if len(data) > 2 * 1024**2:
        raise ValueError('API response exceeds limit')
    if status not in expected:
        raise RuntimeError('Export HTTP request rejected: status=' + str(status))
    return status, json.loads(data) if data else {}


def owned_snapshot(journal, cur, *, lock=False, archived=False):
    """At most two exact jobs plus an overflow sentinel; no credential output."""
    state = journal.state
    uid = state['owner_id']
    expected = state['requests']
    if not uid or len(expected) != (2 if state['scope'] == 'selected' else 1):
        raise ValueError('Original export request set is incomplete')
    keys = [x['job_id'] for x in expected]
    if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not ID.fullmatch(k) for k in keys):
        raise ValueError('Original export job set is invalid')
    suffix = ' FOR UPDATE' if lock else ''
    cur.execute('SELECT id,is_deleted FROM accounts WHERE id=%s AND username=%s' + suffix,
                (uid, journal.credentials['username']))
    owner = cur.fetchone()
    if not owner or (archived is not None and owner['is_deleted'] != int(archived)):
        raise ValueError('Original fixture account is unavailable')
    cur.execute('SELECT id,job_key,request_key,request_hash,status,lease,is_deleted FROM material_export_jobs '
                'FORCE INDEX(idx_export_owner) WHERE owner_id=%s ORDER BY is_deleted,id LIMIT 3' + suffix, (uid,))
    jobs = list(cur.fetchall())
    if len(jobs) != len(keys) or {x['job_key'] for x in jobs} != set(keys):
        raise ValueError('Unexpected, missing or overflow export jobs; retaining fixture')
    requested = {x['job_id']: x['body'] for x in expected}
    for row in jobs:
        body = requested[row['job_key']]
        ids = exports.selection(body['scope'], body['item_ids'])
        fingerprint = hashlib.sha256(db.encode([body['scope'], ids]).encode()).hexdigest()
        if (row['request_key'] != body['request_id'] or row['request_hash'] != fingerprint
                or row['status'] != 'completed' or row['lease'] or row['is_deleted'] != owner['is_deleted']):
            raise ValueError('Original export request is not positively completed')
    marks = ','.join(['%s'] * len(keys))
    cur.execute('SELECT job_key,state,verified,local_pending,lease FROM material_export_transfers '
                'WHERE job_key IN (' + marks + ') LIMIT 3' + suffix, keys)
    transfers = list(cur.fetchall())
    if (len(transfers) != len(keys) or {x['job_key'] for x in transfers} != set(keys)
            or any(x['state'] != 'done' or not x['verified'] or x['local_pending'] or x['lease'] for x in transfers)):
        raise ValueError('Original export delivery is not positively cleaned')
    return jobs


def cleanup(journal, client):
    """Retain uncertain identities. Logout original credential, then exact SQL CAS."""
    result = {'cleanup_complete': False, 'status': 'retained', 'reason': 'business_not_verified'}
    if not journal.state['business_passed']:
        return result
    try:
        session = read_private(journal.directory / 'session.json')
        uid = journal.state['owner_id']
        if session['owner_id'] != uid:
            raise ValueError('Original session owner mismatch')
        token = session['cookies'][0]['value']
        digest = accounts.token_hash(token)
        with db.tx() as cur:
            exports.guard(cur)
            jobs = owned_snapshot(journal, cur, lock=True, archived=None)
            archived_before = bool(jobs[0]['is_deleted'])
            cur.execute('SELECT owner_id,is_deleted FROM login_sessions WHERE token_hash=%s', (digest,))
            original_session = cur.fetchone()
            if original_session is not None and original_session['owner_id'] != uid:
                raise ValueError('Original session ownership changed')
            revoked = original_session is None or bool(original_session['is_deleted'])
            if archived_before and not revoked:
                raise ValueError('Archived original credential remains active')
        journal.save('cleanup_ready_before_original_logout')
        # A lost logout response is reconciled by the original session row. Never
        # create a new credential or replay an uncertain export POST.
        if not revoked:
            status, _ = call_once(client, 'POST', '/api/logout', expected=range(100, 600))
            if status != 200:
                return {**result, 'reason': 'original_logout_incomplete', 'http_status': status}
        from http.cookiejar import Cookie, CookieJar
        original = copy.copy(client)
        original.cookies = CookieJar()
        from urllib.parse import urlsplit
        from run_real_user_chaos_matrix import BASE
        host = urlsplit(BASE).hostname
        original.cookies.set_cookie(Cookie(0, 'xiaobai_session', token, None, False, host, False, False,
                                          '/', True, False, None, True, None, None, {}))
        status, _ = call_once(original, 'GET', '/api/library/exports?page_size=1', expected=range(100, 600))
        if status != 401:
            return {**result, 'reason': 'original_session_still_authorized', 'http_status': status}
        with db.tx() as cur:
            exports.guard(cur)
            jobs = owned_snapshot(journal, cur, lock=True, archived=None)
            cur.execute('SELECT owner_id FROM login_sessions WHERE token_hash=%s AND is_deleted=0', (digest,))
            if cur.fetchone():
                raise ValueError('Original session remains after logout')
            ids = [row['id'] for row in jobs]
            marks = ','.join(['%s'] * len(ids))
            if not jobs[0]['is_deleted']:
                cur.execute('UPDATE material_export_jobs SET is_deleted=1 WHERE id>=%s AND id<=%s '
                            'AND id IN (' + marks + ') AND owner_id=%s AND is_deleted=0 AND status=%s AND lease IS NULL',
                            (min(ids), max(ids), *ids, uid, 'completed'))
                if cur.rowcount != len(ids):
                    raise ValueError('Original export cleanup CAS changed')
                cur.execute('UPDATE accounts SET is_deleted=1 WHERE id=%s AND username=%s AND is_deleted=0',
                            (uid, journal.credentials['username']))
                if cur.rowcount != 1:
                    raise ValueError('Original account cleanup CAS changed')
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM accounts WHERE id=%s', (uid,))
            owner = cur.fetchone()
            cur.execute('SELECT id,is_deleted FROM material_export_jobs FORCE INDEX(PRIMARY) WHERE id>=%s AND id<=%s '
                        'AND id IN (' + marks + ') LIMIT 3', (min(ids), max(ids), *ids))
            archived = list(cur.fetchall())
        complete = (owner == {'is_deleted': 1} and len(archived) == len(ids)
                    and all(row['is_deleted'] == 1 for row in archived))
        if not complete:
            raise ValueError('Committed original cleanup verification failed')
        journal.state['cleanup_complete'] = True
        journal.save('original_jobs_and_account_archived')
        return {'cleanup_complete': True, 'status': 'done', 'reason': 'original_identity_verified',
                'job_count': len(ids), 'session_rejected_status': status}
    except Exception as error:
        return {**result, 'reason': 'cleanup_unconfirmed', 'error_type': type(error).__name__}


def preflight(scope, output):
    """A single release-state metadata read; never scan versions to estimate bytes."""
    output = Path(output).absolute()
    require_data_path(output.parent)
    with db.tx() as cur:
        cur.execute("SELECT current_revision,item_count FROM material_release_state WHERE scope_key='global' AND is_deleted=0 LIMIT 1")
        state = cur.fetchone()
    if not state or (scope == 'all' and state['item_count'] > value('LIBRARY_MAX_ITEMS')):
        raise ValueError('Current material count exceeds configured all-export limit; no submission')
    archive_limit = value('LIBRARY_EXPORT_MAX_BYTES') + 512 * 1024**2
    # Conservative six-copy bound covers worker reservation, local verification,
    # host delivery and the independent browser download; no package-size scan.
    required = 6 * archive_limit + value('LIBRARY_MAX_ITEMS') * 2048 + 16 * 1024**2
    free = shutil.disk_usage(output.parent).free
    if free < required:
        raise ValueError('Insufficient data-disk headroom for bounded export acceptance')
    return {**state, 'archive_limit': archive_limit, 'required_free_bytes': required,
            'free_bytes': free, 'aggregate_package_bytes': 'unknown_not_scanned'}


def log_argument(raw):
    role, separator, path = raw.partition('=')
    if role not in ROLES or not separator or not path:
        raise ValueError('Expected api|media|dsh|gateway=PATH')
    return role, Path(path).absolute()


class ExportEvidence(DirectToolEvidence):
    """Actual client/component operations; remote worker lifecycle remains missing."""
    def __init__(self, selector, journal, logs):
        if set(role for role, _ in logs) != ROLES or not 4 <= len(logs) <= 24 or len({p for _, p in logs}) != len(logs):
            raise ValueError('All four bounded service log roles are required')
        super().__init__(selector, {'execution_id': journal.state['execution_id']})
        self.journal = journal
        self.remote = ProcessCollector(observation_limit=16384)
        self.remote_capture = FileLogCapture([p for _, p in logs], self.remote)
        self.capture_finished = False
        self.roles = {f'service_log_{i}': role for i, (role, _) in enumerate(logs)}
        if self.remote.missing:
            self.remote_capture.finish()
            raise ValueError('Service capture unavailable before registration')

    def preserve_business_logs(self):
        if self.capture_finished:
            return
        folder = self.journal.directory / 'service-logs'
        folder.mkdir(mode=0o700)
        self.capture_finished = True
        self.remote_capture.finish(directory=folder)
        collection = self.remote.report()
        raw = json.dumps(collection, sort_keys=True).encode()
        if len(raw) > 8 * 1024**2:
            raise ValueError('Export process collection exceeds limit')
        with (folder / 'collection.json').open('xb') as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        write_new(folder / 'scope.json', {'roles': self.roles, 'status': 'needs_review',
            'capture_end': 'before_original_fixture_cleanup',
            'reason': 'export_worker_and_transfer_job_lifecycle_not_instrumented',
            'collection_sha256': hashlib.sha256(raw).hexdigest()})
        if self.remote.missing:
            raise ValueError('Original service evidence has capture gaps; retain fixture')

    def __exit__(self, kind, error, traceback):
        capture_error = None
        try:
            self.preserve_business_logs()
        except Exception as failure:
            capture_error = failure
        finally:
            self.collector.missing.add('export_worker_and_transfer_job_lifecycle_not_instrumented')
            effective_kind = kind if kind is not None else (type(capture_error) if capture_error else None)
            # The shared helper uses `passed` for evidence completeness. This live
            # entry reports business separately: retain its exact incomplete claim,
            # but emit the measured business verdict rather than conflating it.
            destination = self.stream
            self.stream = io.StringIO()
            try:
                super().__exit__(effective_kind, error or capture_error, traceback)
                for line in self.stream.getvalue().splitlines(keepends=True):
                    try:
                        record = json.loads(line)
                    except ValueError:
                        record = None
                    if isinstance(record, dict) and record.get('case') == self.selector and 'acceptance' in record:
                        record['passed'] = self.journal.state.get('report', {}).get('passed') is True
                        line = json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n'
                    destination.write(line)
                destination.flush()
            finally:
                self.stream = destination
        if capture_error is not None and error is None:
            raise capture_error
