"""Test-only durable budget for original legacy generation invocations.

Not a recovery submitter: an interrupted journal is observation-only evidence.
No provider task is retried here, and reservations are never refunded.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import signal
import threading
import time
import sys
import tempfile

from shared import db
from shared.settings import DATA
from material_shoot_direct import Unsupported, settled

MAX_CREDITS = 100000
MAX_FIXTURES = 32
MAX_ATTEMPTS = 32
MAX_REPORT_BYTES = 256 * 1024
MAX_VIDEO_BYTES = 256 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
MAX_TOTAL_SECONDS = 86400
IDENTITY_FIELDS = ('uid', 'cid', 'tid', 'lease', 'username')
ID = re.compile(r'[0-9a-f]{32}')


def quoted_credits(value):
    # This matrix has an integer ceiling and only whole-credit approved offers.
    from shared.credit_pricing import UNITS_PER_CREDIT, credit_units
    credits, remainder = divmod(credit_units(value), UNITS_PER_CREDIT)
    if remainder or credits <= 0:
        raise ValueError('This fixture requires a positive whole-credit profile')
    return credits


def credit_limit(text):
    if (not isinstance(text, str) or not text.isascii() or not text.isdecimal()
            or len(text) > 6 or not 1 <= int(text) <= MAX_CREDITS):
        raise argparse.ArgumentTypeError('max-credits must be an integer from 1 to 100000')
    return int(text)


def bounded_timeout(text):
    if not isinstance(text, str) or not text.isascii() or not text.isdecimal() or not 1 <= int(text) <= 2400:
        raise argparse.ArgumentTypeError('timeout must be an integer from 1 to 2400 seconds')
    return int(text)



def total_timeout(text):
    if (not isinstance(text, str) or not text.isascii() or not text.isdecimal()
            or len(text) > 5 or not 1 <= int(text) <= MAX_TOTAL_SECONDS):
        raise argparse.ArgumentTypeError('total-timeout must be an integer from 1 to 86400 seconds')
    return int(text)


class InvocationDeadline(BaseException):
    """Do not let SDK Exception retry loops swallow the whole-invocation stop."""


def download_video(ref, target, *, budget=None):
    from shared.objects import ObjectStore
    if (not isinstance(ref, dict) or type(ref.get('size')) is not int
            or not 1 <= ref['size'] <= MAX_VIDEO_BYTES
            or not isinstance(ref.get('sha256'), str)
            or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])):
        raise ValueError('Original video requires bounded size and SHA256')
    if budget is not None:
        budget.reserve_download(ref)
    count = 0
    digest = hashlib.sha256()
    blocks = ObjectStore().iter_bytes(ref, 0, ref['size'] - 1)
    try:
        with Path(target).open('xb') as output:
            for block in blocks:
                if not isinstance(block, bytes) or len(block) > 16 * 1024 * 1024 or count + len(block) > ref['size']:
                    raise ValueError('Original video download exceeds its byte boundary')
                output.write(block)
                digest.update(block)
                count += len(block)
    finally:
        blocks.close()
    if count != ref['size'] or digest.hexdigest() != ref['sha256']:
        raise ValueError('Original video bytes do not match the immutable reference')
    return {'bytes': count, 'sha256': digest.hexdigest()}

def identity(value):
    if (not isinstance(value, dict) or set(value) != set(IDENTITY_FIELDS)
            or any(not isinstance(value[k], str) or not ID.fullmatch(value[k]) for k in IDENTITY_FIELDS[:-1])
            or value['username'] != 'real-material-' + value['uid'][:12]):
        raise ValueError('Invalid preallocated original fixture identity')
    return dict(value)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class PaidInvocation:
    def __init__(self, output, max_credits):
        if type(max_credits) is not int or not 1 <= max_credits <= MAX_CREDITS:
            raise ValueError('Invalid cumulative generation credit budget')
        data = Path(DATA).resolve()
        if output is None:
            base = data / 'real-machine-results'
            base.mkdir(parents=True, exist_ok=True)
            if base.resolve() != base:
                raise ValueError('Evidence parent must not be symlinked')
            output = Path(tempfile.mkdtemp(prefix='legacy-paid-', dir=base)) / 'report.json'
            sync_directory(base)
        self.output = Path(output).absolute()
        if not self.output.is_relative_to(data) or self.output.resolve() != self.output:
            raise ValueError('Journal must be a new unsymlinked private DATA path')
        self.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.output.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Journal directory must be owned and private')
        self.report = {'status': 'running', 'passed': False, 'fixtures': [], 'attempts': [], 'results': [],
                       'credit_budget': {'max_credits': max_credits, 'reserved_credits': 0,
                                         'blocked': False, 'refund_policy': 'never_automatically_release'},
                       'scope': 'original generation quote credits; not a dollar cap or model/sandbox cost quote'}
        self.current = None
        self.audit = None
        self.save(first=True)
        print(json.dumps({'event': 'legacy_paid.evidence', 'output': str(self.output)}), flush=True)

    @contextmanager
    def deadline(self, seconds):
        if type(seconds) is not int or not 1 <= seconds <= MAX_TOTAL_SECONDS:
            raise ValueError('Invalid whole-invocation deadline')
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError('Paid invocation deadline requires its main thread')
        start = time.monotonic()
        previous = signal.getitimer(signal.ITIMER_REAL)
        handler = signal.getsignal(signal.SIGALRM)
        effective = min(seconds, previous[0]) if previous[0] else seconds
        self.report['deadline'] = {'total_seconds': seconds, 'effective_seconds': effective, 'expired': False}
        self.save()  # Fail before any fixture, quote or submission.
        def expire(signum, frame):
            self.report['credit_budget']['blocked'] = True
            self.report['deadline']['expired'] = True
            raise InvocationDeadline('Original invocation total deadline expired; no replay')
        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, max(0.000001, effective - (time.monotonic() - start)))
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)
            if previous[0]:
                signal.setitimer(signal.ITIMER_REAL, max(0.000001, previous[0] - (time.monotonic() - start)), previous[1])

    def reserve_download(self, ref):
        limits = self.report.setdefault('downloads', {'reserved_bytes': 0, 'count': 0,
                                                       'max_bytes': MAX_DOWNLOAD_BYTES, 'max_count': 32})
        if limits['count'] >= 32 or limits['reserved_bytes'] + ref['size'] > MAX_DOWNLOAD_BYTES:
            raise ValueError('Original invocation download budget exceeded')
        limits['reserved_bytes'] += ref['size']
        limits['count'] += 1
        self.save()  # No refund on failure; persistence failure stops the GET.

    def save(self, *, first=False):
        body = (json.dumps(self.report, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
        if len(body) > MAX_REPORT_BYTES:
            self.report['credit_budget']['blocked'] = True
            raise ValueError('Paid journal byte budget exceeded')
        temporary = None
        try:
            if first:
                fd = os.open(self.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            else:
                fd, name = tempfile.mkstemp(prefix='.paid-journal-', dir=self.output.parent)
                temporary = Path(name)
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            if temporary is not None:
                temporary.replace(self.output)
            sync_directory(self.output.parent)
        except BaseException:
            self.report['credit_budget']['blocked'] = True
            raise
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def available(self):
        budget = self.report['credit_budget']
        if budget['blocked']:
            raise RuntimeError('Original invocation requires reconciliation; no new submission')
        remaining = budget['max_credits'] - budget['reserved_credits']
        if remaining <= 0:
            raise RuntimeError('No remaining cumulative quote credits')
        return remaining

    def create_case(self, items):
        from run_real_material_shoot import create_case
        if self.report['credit_budget']['blocked']:
            raise RuntimeError('Original invocation requires reconciliation; no new fixture')
        if len(self.report['fixtures']) >= MAX_FIXTURES:
            raise ValueError('Fixture count limit exceeded')
        values = {key: db.ident() for key in IDENTITY_FIELDS[:-1]}
        values['username'] = 'real-material-' + values['uid'][:12]
        values = identity(values)
        if len(items) > 32:
            raise ValueError('Fixture material count limit exceeded')
        record = {'identity': values, 'state': 'create_intent', 'cleanup_complete': False,
                  'materials': [{'id': item['id'], 'selected_version': item['current_version']} for item in items]}
        self.current = record
        self.report['fixtures'].append(record)
        self.save()  # Exact uid/cid/turn/lease exist durably before CREATE transaction.
        try:
            case = create_case(items, original_identity=values)
            if {key: case.get(key) for key in IDENTITY_FIELDS} != values:
                raise RuntimeError('Created fixture identity changed')
            record['state'] = 'created'
            self.save()
            return case
        except BaseException:
            self.report['credit_budget']['blocked'] = True
            raise

    def fixture(self, case):
        matches = [row for row in self.report['fixtures'] if row['identity']['cid'] == case.get('cid')]
        if len(matches) != 1 or matches[0]['identity'] != {key: case.get(key) for key in IDENTITY_FIELDS}:
            raise ValueError('Fixture is not the original invocation identity')
        return matches[0]

    def begin(self, case, run_id, manifest, phase, shots):
        self.available()
        record = self.fixture(case)
        if record['state'] != 'created' or record['cleanup_complete']:
            raise ValueError('Original fixture is not available')
        if len(self.report['attempts']) >= MAX_ATTEMPTS:
            raise ValueError('Submission count limit exceeded')
        if not shots or len(shots) > 3 or len(set(shots)) != len(shots):
            raise ValueError('Invalid bounded original generation targets')
        attempt = {'cid': case['cid'], 'uid': case['uid'], 'turn_id': case['tid'], 'run_id': run_id,
                   'phase': phase, 'shot_ids': list(shots), 'manifest_sha256': db.fingerprint(manifest),
                   'state': 'quote_intent', 'settled': False}
        self.report['credit_budget']['blocked'] = True
        self.report['attempts'].append(attempt)
        self.save()
        return attempt

    def reserve(self, attempt, approval, args):
        quote = approval.get('quote') or {}
        credits = quoted_credits(quote.get('estimated_credits'))
        items = quote.get('items')
        if (approval.get('status') != 'pending' or not ID.fullmatch(str(approval.get('approval_id', '')))
                or quote.get('direct') is not True or type(quote.get('supports_cancel')) is not bool
                or args != dict(approval_id=approval['approval_id'], phase=attempt['phase'], shot_ids=attempt['shot_ids'])
                or quote.get('domain') != 'video' or quote.get('phase') != attempt['phase']
                or type(credits) is not int or credits <= 0 or not isinstance(items, list)
                or len(items) != len(attempt['shot_ids'])
                or any(not isinstance(item, dict) or not isinstance(item.get('id'), str) for item in items)
                or {item.get('id') for item in items if isinstance(item, dict)} != set(attempt['shot_ids'])
                or sum(quoted_credits(item.get('credits')) for item in items) != credits):
            raise ValueError('Actual quote does not match original generation scope')
        budget = self.report['credit_budget']
        attempt.update(approval_id=approval['approval_id'], quote=quote, args=dict(args))
        self.save()
        if credits > budget['max_credits'] - budget['reserved_credits']:
            raise RuntimeError('Actual quote exceeds remaining cumulative credits; no approval or submission')
        budget['reserved_credits'] += credits
        attempt.update(reserved_credits=credits, state='submit_intent')
        self.save()  # Before SQL approval and any accepted/unknown media submission.

    def submitted(self, attempt, result):
        jid = result.get('job_id')
        if not isinstance(jid, str) or not ID.fullmatch(jid):
            raise ValueError('Missing exact submitted media job identity')
        attempt.update(job_id=jid, state='submitted')
        self.save()

    def attempt(self, jid):
        matches = [row for row in self.report['attempts'] if row.get('job_id') == jid]
        if len(matches) != 1:
            raise ValueError('Not an original submitted generation job')
        return matches[0]

    def provider_rows(self, jid):
        attempt = self.attempt(jid)
        with db.tx() as cur:
            cur.execute('SELECT job_id,conversation_id,request_key,item_id,state,task_id,error_code '
                        'FROM provider_attempts FORCE INDEX(uk_provider_request) '
                        'WHERE job_id=%s AND conversation_id=%s ORDER BY request_key LIMIT 65',
                        (jid, attempt['cid']))
            rows = cur.fetchall()
        if len(rows) > 64:
            raise RuntimeError('Original provider history exceeds reconciliation bound')
        for row in rows:
            if (row['job_id'] != jid or row['conversation_id'] != attempt['cid']
                    or row['item_id'] not in attempt['shot_ids']
                    or not isinstance(row['request_key'], str) or not 1 <= len(row['request_key']) <= 96):
                raise ValueError('Provider receipt identity does not match original targets')
        attempt['provider_requests'] = rows
        self.save()
        return rows

    def settle(self, jid, terminal, *, rows=None):
        attempt = self.attempt(jid)
        if terminal not in {'completed', 'failed', 'cancelled'}:
            raise ValueError('Original generation is not terminal')
        rows = self.provider_rows(jid) if rows is None else rows
        if rows != attempt.get('provider_requests'):
            raise ValueError('Terminal rows must be the original bounded provider observation')
        if (not rows or {row['item_id'] for row in rows} != set(attempt['shot_ids'])
                or any(row['state'] not in {'completed', 'failed', 'rejected'} for row in rows)
                or any(row['state'] == 'completed' and not row.get('task_id') for row in rows)):
            raise RuntimeError('Original provider result is unresolved; retain fixture and budget')
        if terminal == 'completed' and any(not any(row['item_id'] == target and row['state'] == 'completed'
                                                   for row in rows) for target in attempt['shot_ids']):
            raise RuntimeError('Completed job lacks an original completed receipt for each target')
        if terminal != 'completed':
            raise RuntimeError('Unverified direct generation, retain the original budget and receipts')
        attempt.update(state=terminal, settled=True, settled_units=settled(attempt, rows))
        self.report['credit_budget']['blocked'] = False
        try:
            self.save()
        except BaseException:
            attempt['settled'] = False
            self.report['credit_budget']['blocked'] = True
            raise

    def begin_sandbox(self, case, args):
        from shared.runtime_config import value
        if self.report['credit_budget']['blocked']:
            raise RuntimeError('Original invocation requires reconciliation; no new sandbox')
        record = self.fixture(case)
        if record['state'] != 'created' or record['cleanup_complete'] or len(self.report['attempts']) >= MAX_ATTEMPTS:
            raise ValueError('Original sandbox fixture is unavailable')
        attempt = {'cid': case['cid'], 'uid': case['uid'], 'turn_id': case['tid'], 'run_id': '',
                   'kind': 'agent_edit', 'args': dict(args), 'input_sha256': db.fingerprint(args),
                   'state': 'submit_intent', 'settled': False,
                   'cost_scope': 'sandbox/model limits; not generation quote credits',
                   'limits': {name: value(name) for name in ('SANDBOX_REQUEST_BUDGET', 'SANDBOX_TOKEN_BUDGET',
                              'SANDBOX_TASK_SECONDS', 'SANDBOX_PREPARATION_SECONDS',
                              'SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS', 'SANDBOX_CAPACITY')}}
        self.report['credit_budget']['blocked'] = True
        self.report['attempts'].append(attempt)
        self.save()
        return attempt

    def record_restart(self, jid):
        from media_restart_proof import record_intent
        record_intent(jid, self.attempt(jid), self.save)

    def record_cancel(self, jid):
        attempt = self.attempt(jid)
        if attempt.get('cancel_intent'):
            raise RuntimeError('Original cancel outcome unknown; do not repeat it')
        attempt['cancel_intent'] = {'job_id': jid, 'cid': attempt['cid']}
        self.save()

    def settle_sandbox(self, jid, revisions):
        attempt = self.attempt(jid)
        if attempt.get('kind') != 'agent_edit':
            raise ValueError('Original job is not a sandbox task')
        with db.tx() as cur:
            cur.execute("SELECT id FROM sandbox_allocation_attempts FORCE INDEX(uk_allocation_attempt) "
                        "WHERE job_id=%s AND state<>'retired' LIMIT 1", (jid,))
            if cur.fetchone():
                raise RuntimeError('Original sandbox allocation remains unresolved')
            cur.execute("SELECT id FROM model_gateway_requests FORCE INDEX(ix_gateway_job_state) "
                        "WHERE job_id=%s AND state IN ('started','unknown') LIMIT 1", (jid,))
            if cur.fetchone():
                raise RuntimeError('Original sandbox model request remains unresolved')
        attempt.update(state='completed', settled=True, revisions=revisions)
        self.report['credit_budget']['blocked'] = False
        try:
            self.save()
        except BaseException:
            attempt['settled'] = False
            self.report['credit_budget']['blocked'] = True
            raise

    def cleanup(self, case):
        from run_real_material_shoot import cleanup
        from owned_case_cleanup import report
        original_failure = sys.exc_info()[0] is not None
        record = None
        try:
            record = self.fixture(case) if case else self.current
            if record is None:
                return True
            if record['cleanup_complete']:
                return True
            if self.report['credit_budget']['blocked'] or record['state'] != 'created':
                return report({'cleanup_complete': False, 'conversation_id': record['identity']['cid'],
                               'owner_id': record['identity']['uid'], 'seed_turn_id': record['identity']['tid'],
                               'reason': 'original_paid_invocation_unresolved'}, original_failure=original_failure)
            complete = cleanup(record['identity'])
            record['cleanup_complete'] = complete
            if not complete:
                self.report['credit_budget']['blocked'] = True
            self.save()
            if not complete and not original_failure:
                raise RuntimeError('Original fixture cleanup is unconfirmed; no success receipt')
            return complete
        except BaseException as error:
            self.report['credit_budget']['blocked'] = True
            if original_failure:
                print(json.dumps({'event': 'legacy_paid.cleanup_incomplete', 'cleanup_complete': False,
                                  'conversation_id': (record or {}).get('identity', {}).get('cid'),
                                  'reason': 'cleanup_or_journal_unconfirmed',
                                  'error_type': type(error).__name__}), flush=True)
                return False
            raise

    def result(self, result):
        if len(self.report['results']) >= 32:
            raise ValueError('Result count limit exceeded')
        self.report['results'].append(result)
        self.save()

    def failure(self, error):
        if isinstance(error, Unsupported):
            record = dict(case=self.report['active_case'], status='not_run', passed=False,
                          business_passed=False, blocker=error.record, supplier_requests=0, frozen_units=0)
            self.report.update(record, failure_reason=error.record['code'])
            self.report['credit_budget']['blocked'] = True
            self.save()
            print(json.dumps(record, ensure_ascii=False), flush=True)
            return
        self.report.update(status='failed', passed=False, error_type=type(error).__name__,
                           failure_reason='original_invocation_failed_or_incomplete')
        self.report['credit_budget']['blocked'] = True
        try:
            self.save()
        except BaseException as journal_error:
            error.add_note('Failure evidence persistence failed: ' + type(journal_error).__name__)

    def finish(self):
        if (self.report['credit_budget']['blocked'] or not self.report['results']
                or not all(row.get('passed') is True for row in self.report['results'])
                or not all(row['cleanup_complete'] for row in self.report['fixtures'])):
            raise RuntimeError('Original invocation is not fully verified and cleaned')
        self.report.update(status='passed', passed=True, cleanup_complete=True)
        self.save()
