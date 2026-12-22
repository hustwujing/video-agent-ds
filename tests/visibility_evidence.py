"""Owned SQL with real ASGI requests or the original restore subprocess."""
from contextlib import ExitStack
import hashlib
import inspect
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import threading
import time
import unittest
from uuid import uuid4

from credit_case_evidence import CreditEvidence
from scripts.real_machine_hooks import DirectToolEvidence
from scripts.process_evidence_files import RawEvidence
from shared import telemetry
from sql_case_capture import Profile, outcome


RESTORES = {
    'test_video_policy_empty_upgrade_and_verify': ('upgrade',),
    'test_restore_then_install_repeat_and_preserve_grant': ('first', 'repeat'),
    'test_partial_ddl_lease_loss_and_resume': ('partial', 'resumed'),
    'test_restore_mismatch_does_not_create_source_tables': ('corrupt',),
}
ROOT = Path(__file__).resolve().parents[1]
COMMAND = ('import sys; from pathlib import Path; from scripts.migrate_credit_ledger import _restore; '
           '_restore(Path(sys.argv[1]), *sys.argv[2:])')


class VisibilityProfile(Profile):
    pending = None
    children = 0

    def __call__(self, frame, event, arg):
        if (self.active and self.pending and event == 'call' and frame.f_code.co_name == '_execute_child'
                and frame.f_globals.get('__name__') == 'subprocess'
                and tuple(frame.f_locals['args']) == self.pending):
            self.pending = None
            self.children += 1
            return
        super().__call__(frame, event, arg)


class VisibilityEvidence(CreditEvidence):
    asgi = False

    def run(self, result=None):
        selector = self._testMethodName
        self.ledger_database = self.database_name()
        self.expected_children = RESTORES.get(selector, ())
        if not self.asgi and not self.expected_children:
            return super().run(result)
        if result is None:
            result = self.defaultTestResult()
        if sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            raise RuntimeError('Credit visibility cases require a dedicated process with an unused profiler')
        profile = self.profile = VisibilityProfile(getattr(self, selector))
        profile.database = self.ledger_database.encode()
        self.routes, self.identities = [], []
        before, count = outcome(result), result.testsRun
        with DirectToolEvidence(selector, dict(execution_id=uuid4().hex)) as self.trace:
            threading.setprofile(profile)
            try:
                sys.setprofile(profile)
                returned = unittest.TestCase.run(self, result)
                # AnyIO worker threads receive their exit signal when asyncio.run closes.
                deadline = time.monotonic() + 2
                while threading.active_count() != 1 and time.monotonic() < deadline:
                    time.sleep(.01)
                intact = sys.getprofile() is profile and threading.getprofile() is profile
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
            if (not intact or not profile.complete() or threading.active_count() != 1
                    or outcome(result) != before or result.testsRun != count + 1):
                return returned  # DirectToolEvidence leaves checks incomplete.

            def dedicated():
                self.assertEqual(profile.children, len(self.expected_children))
                self.assertEqual(len(self.routes), len(self.trace.calls))
                if selector == 'test_online_raw_upload_rejected_before_body':
                    self.assertEqual(len(self.routes), 1)
                    self.assertRegex(self.routes[0], r'^/api/conversations/[0-9a-f]{32}/assets$')
                elif selector == 'test_same_owner_relogin_after_sse_and_redis_loss':
                    cid = self.recovered_conversation
                    self.assertRegex(cid, r'^[0-9a-f]{32}$')
                    conversation = 'GET /api/conversations/' + cid
                    events = conversation + '/events'
                    credits = 'GET /api/credits/'
                    old = credits + 'orders/order'
                    balance = credits + 'balance'
                    self.assertEqual(self.routes, [
                        'POST /api/login', balance, events, 'POST /api/logout', 'POST /api/login',
                        events + '?after=1', balance, credits + 'transactions?page_size=4', old,
                        credits + 'orders/second', conversation + '/history?after=1',
                        events + '?after=1', balance, old])
                elif self.asgi:
                    self.assertTrue(all(path.startswith('/api/credits/') for path in self.routes))
                else:
                    self.assertEqual(tuple(self.routes), self.expected_children)
                    streams = [row for row in self.trace.collector.observations
                               if row['event'] == 'credit.restore.streams']
                    self.assertEqual([row['identities']['call_id'] for row in streams],
                                     [call['call_id'] for call in self.trace.calls])
                return dict(result_count=profile.statements, matched_count=len(self.routes))

            def unique():
                self.assertTrue(self.identities)
                self.assertEqual(len(self.identities), len(set(self.identities)))
                return dict(matched_count=len(set(self.identities)))

            def identity():
                self.assertEqual(len(self.identities), len(self.routes))
                self.assertEqual(profile.database, self.ledger_database.encode())
                self.assertFalse(profile.foreign)
                return dict(matched_count=len(self.identities), result_count=profile.assertions)

            self.trace.assertion('dedicated_tools_first', dedicated)
            self.trace.assertion('no_duplicate_side_effects', unique)
            self.trace.assertion('original_identity_preserved', identity)
        return returned


def checksum_trace(stderr):
    """Accept exactly the exception from the checksum guard, including its two call sites."""
    from scripts.migrate_credit_ledger import _restore
    from shared.maintenance import restore_into_empty

    pattern = re.escape('Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n')
    for function, statement in (
            (_restore, 'maintenance.restore_into_empty(directory)'),
            (restore_into_empty, "if file_sha256!=manifest['file_sha256']:raise RuntimeError('Backup checksum mismatch')")):
        lines, first = inspect.getsourcelines(function)
        positions = [i for i, line in enumerate(lines) if line.strip() == statement]
        if len(positions) != 1:
            return False
        file = Path(inspect.getfile(function)).resolve()
        pattern += re.escape(f'  File "{file}", line {first+positions[0]}, in {function.__name__}\n    {statement}\n')
        pattern += r'(?:    [ ~]*\^+[ ~]*\n)?'
    pattern += re.escape('RuntimeError: Backup checksum mismatch\n')
    return re.fullmatch(pattern, stderr.decode('utf-8', 'strict')) is not None


def restore_child(argv, *, cwd, env, timeout, execution_id):
    """Stay in the runner process group and keep exact private bytes, including failures."""
    root = ROOT / '.data' / 'credit-restore-evidence'
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise PermissionError('Expected an owned private evidence directory')
    if not re.fullmatch(r'[a-f0-9]{32}', execution_id):
        raise ValueError('Invalid restore execution identity')
    folder = root / (execution_id + '-' + uuid4().hex)
    folder.mkdir(mode=0o700)
    limit = 65536
    deadline = time.monotonic() + timeout
    done = False
    streams = {}
    try:
        with ExitStack() as stack:
            for channel in ('stdout', 'stderr'):
                sink = streams[channel] = RawEvidence(folder / (channel + '.raw'), limit)
                stack.callback(sink.finish)
            poll = stack.enter_context(selectors.DefaultSelector())
            child = stack.enter_context(subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            try:
                for channel in streams:
                    poll.register(getattr(child, channel), selectors.EVENT_READ, channel)
                while poll.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv[0], timeout)
                    for key, _ in poll.select(remaining):
                        raw = os.read(key.fd, limit)
                        if not raw:
                            poll.unregister(key.fileobj)
                            continue
                        sink = streams[key.data]
                        sink.feed(raw)
                        if sink.error or sink.total > limit:
                            raise RuntimeError('Incomplete restore subprocess stream')
                child.wait(timeout=max(.001, deadline - time.monotonic()))
                done = True
            finally:
                if not done:
                    child.kill()
                    child.wait(timeout=2)
    finally:
        receipts = {key: sink.finish(stream_complete=done) for key, sink in streams.items()}
        telemetry.event('credit.restore.streams', streams=receipts,
                        child_returncode=child.returncode if done else None)
    if any(not row['complete'] or row['sha256'] != row['saved_sha256'] for row in receipts.values()):
        raise RuntimeError('Incomplete private restore transcript')
    output = {}
    for channel, sink in streams.items():
        with sink.path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit or hashlib.sha256(raw).hexdigest() != receipts[channel]['sha256']:
            raise RuntimeError('Restore transcript changed after capture')
        output[channel] = raw
    return subprocess.CompletedProcess(argv, child.returncode, **output)


class RestoreCapture:
    """Replace only DEVNULL sinks for the original checked, timed restore call."""
    DEVNULL = subprocess.DEVNULL
    SubprocessError = subprocess.SubprocessError

    def __init__(self, case):
        self.case = case

    def run(self, argv, *, cwd, env, stdout, stderr, check, timeout):
        case = self.case
        case.assertEqual((cwd, stdout, stderr, check, timeout), (ROOT, self.DEVNULL, self.DEVNULL, True, 3600))
        case.assertEqual(argv[:3], [sys.executable, '-c', COMMAND])
        directory, data, schema = argv[3:]
        path = Path(directory)
        case.assertEqual(path.parent, case.temp.resolve())
        case.assertEqual(path.name, case.expected_children[len(case.routes)])
        case.assertRegex(data, r'^[a-f0-9]{64}$')
        case.assertRegex(schema, r'^[a-f0-9]{64}$')
        shadow = env['XIAOBAI_DB_NAME']
        case.assertRegex(shadow, r'^xiaobai_claim_check_cr_[0-9a-f]{18}$')
        case.assertEqual(shadow, (path/'rehearsal-target.txt').read_text().strip())
        case.assertNotIn(shadow, case.identities)
        case.assertEqual(env['XIAOBAI_DB_HOST'], '127.0.0.1')
        case.assertFalse(any(key.startswith(('XIAOBAI_BOS_', 'AWS_ENDPOINT_URL')) for key in env))
        case.assertEqual(env['AWS_EC2_METADATA_DISABLED'], 'true')
        for key in ('AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE', 'BOTO_CONFIG'):
            case.assertEqual(env[key], os.devnull)

        def invoke():
            case.profile.pending = tuple(argv)
            result = restore_child(argv, cwd=cwd, env=env, timeout=timeout,
                                   execution_id=case.trace.identities['execution_id'])
            case.assertIsNone(case.profile.pending)
            case.routes.append(path.name)
            case.identities.append(shadow)
            return result

        def inspect_result(result):
            corrupt = path.name == 'corrupt'
            valid = (not result.stdout and (result.returncode == 1 and checksum_trace(result.stderr)
                     if corrupt else result.returncode == 0 and not result.stderr))
            if not valid:
                case.fail('Unexpected restore exit or diagnostic, see private credit.restore.streams evidence')
            if corrupt:
                case.assertFalse((path/'restore.sha256').exists())
                telemetry.event('credit.restore.checksum', error_code='backup_checksum_mismatch',
                                error_phase='restore', reason='backup_checksum_mismatch',
                                exit_code=result.returncode, stderr=result.stderr.decode('utf-8'),
                                actual_bytes=len(result.stderr))
            else:
                case.assertEqual((path/'restore.sha256').read_text(), data + '\n')
            return dict(result_category='checksum_rejected' if corrupt else 'restore_verified',
                        actual_bytes=len(result.stdout) + len(result.stderr))

        result = case.trace.call('mysql.restore', invoke, inspect_result, injection_point=case._testMethodName)
        result.check_returncode()
        return result
