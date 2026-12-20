"""Private, bounded evidence for one stage-matrix invocation; never a replay API."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import stat
import tempfile
import threading

from legacy_paid_budget import identity, sync_directory
from shared.settings import DATA

SELECTORS = (
    'adapter_catalog_real', 'adapter_plan_real', 'adapter_preprocess_real',
    'adapter_style_frame_real', 'adapter_post_assemble_real', 'adapter_run_view_real',
    'adapter_video_read_real', 'adapter_reference_discover_real',
    'adapter_reference_analyze_real', 'adapter_agent_report_real',
)
MAX_BYTES = 256 * 1024
MAX_OPERATIONS = 24
TOTAL_SECONDS = 7200


class StageDeadlineExceeded(BaseException):
    """Not an SDK retryable Exception; unwind the one original invocation."""


@contextmanager
def wall_deadline(seconds=TOTAL_SECONDS):
    """Interrupt the main thread, including blocked object I/O; no orphan thread."""
    if threading.current_thread() is not threading.main_thread() or signal.getitimer(signal.ITIMER_REAL)[0]:
        raise RuntimeError('Stage deadline requires the main thread without another alarm')
    if type(seconds) not in (int, float) or not 0 < seconds <= TOTAL_SECONDS:
        raise ValueError('Invalid stage deadline')
    def expired(signum, frame):
        raise StageDeadlineExceeded('Original stage invocation deadline; retain identity, do not replay')
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def selected_stages(without_public_discovery):
    if type(without_public_discovery) is not bool:
        raise ValueError('Invalid stage selection')
    return tuple(s for s in SELECTORS if not without_public_discovery or s != 'adapter_reference_discover_real')


class StageJournal:
    def __init__(self, output, original, limits, *, without_public_discovery=False):
        self.selectors = selected_stages(without_public_discovery)
        original = identity(original)
        data = Path(DATA).resolve()
        if output is None:
            base = data / 'real-machine-results'
            base.mkdir(parents=True, exist_ok=True)
            if base.resolve() != base:
                raise ValueError('Symlinked evidence parent')
            output = Path(tempfile.mkdtemp(prefix='v3-stage-matrix-', dir=base)) / 'report.json'
            sync_directory(base)
        self.output = Path(output).absolute()
        if not self.output.is_relative_to(data) or self.output.resolve() != self.output:
            raise ValueError('Evidence must be an unsymlinked private DATA path')
        self.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.output.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Evidence parent must be owned and private')
        sync_directory(self.output.parent.parent)
        self.blocked = False
        self.audit = None
        self.report = {'status': 'running', 'passed': False, 'original_identity': original,
                       'limits': limits, 'planned_stages': list(self.selectors), 'stages': [], 'operations': [], 'cleanup_complete': False,
                       'replay': 'forbidden; interrupted identities require independent reconciliation',
                       'process_acceptance': 'needs_review; business evidence is not a process claim'}
        self.save(first=True)

    def save(self, *, first=False):
        temporary = None
        try:
            raw = (json.dumps(self.report, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
            if len(raw) > MAX_BYTES:
                raise ValueError('Stage journal byte budget exceeded')
            if first:
                fd = os.open(self.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            else:
                fd, name = tempfile.mkstemp(prefix='.stage-journal-', dir=self.output.parent)
                temporary = Path(name)
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if temporary:
                temporary.replace(self.output)
            sync_directory(self.output.parent)
        except BaseException:
            self.blocked = True
            raise
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

    @property
    def uncertain(self):
        return self.blocked or any(row['status'] != 'returned' for row in self.report['operations'])

    def start(self, selector):
        if self.blocked or self.report['status'] != 'running' or len(self.report['stages']) >= len(self.selectors) or selector != self.selectors[len(self.report['stages'])]:
            raise RuntimeError('Stage order or journal fence rejected')
        if self.report['stages'] and not self.report['stages'][-1].get('business_passed'):
            raise RuntimeError('Previous stage did not complete')
        self.report['stages'].append({'case': selector, 'status': 'running', 'business_passed': False})
        if self.audit:
            self.report['stages'][-1]['scope'] = self.audit.begin(selector)
        self.save()

    def observed(self, name, action):
        return self.audit.observe(name, action) if self.audit else action()

    def record(self, selector, **evidence):
        row = self.report['stages'][-1]
        if self.blocked or row['case'] != selector or row['status'] != 'running':
            raise RuntimeError('Invalid stage completion')
        row.update(status='completed', business_passed=True, evidence=evidence)
        self.save()
        return row

    def invoke(self, operation, original, call, summarize=lambda result: {}):
        if self.uncertain or self.report['status'] != 'running' or len(self.report['operations']) >= MAX_OPERATIONS:
            raise RuntimeError('Unresolved original operation or journal limit; no replay')
        entry = {'operation': operation, 'original': original, 'status': 'intent'}
        self.report['operations'].append(entry)
        self.save()  # Must finish before the first SQL/remote side effect.
        try:
            if self.audit and operation == 'media_submit':
                result = self.audit.observe('media.submit', call, tid=original['tid'])
            else:
                result = call()
            receipt = summarize(result)
        except BaseException as error:
            entry.update(status='unknown', error_type=type(error).__name__)
            self.blocked = True
            try:
                self.save()
            except BaseException as persistence:
                error.add_note('Stage journal persistence also failed: ' + type(persistence).__name__)
            raise
        entry.update(status='returned', receipt=receipt)
        self.save()  # A missing receipt never permits the next operation.
        return result

    def finalize(self, case, cleanup, error=None):
        cleanup_error = None
        if error:
            self.report['error_type'] = type(error).__name__
            if self.report['stages'] and self.report['stages'][-1]['status'] == 'running':
                self.report['stages'][-1].update(status='failed', error_type=type(error).__name__)
        try:
            if case and not self.uncertain:
                self.report['cleanup_status'] = 'intent'
                self.save()
                # The business alarm has ended. Include ownership checks,
                # deletion wait and account archival in one fresh total bound.
                with wall_deadline(300):
                    self.report['cleanup_complete'] = bool(cleanup(case))
                self.report['cleanup_status'] = 'done' if self.report['cleanup_complete'] else 'retained'
            else:
                self.report['cleanup_status'] = 'retained_original_identity'
        except BaseException as caught:
            cleanup_error = caught
            self.report['cleanup_error_type'] = type(caught).__name__
        complete = (error is None and cleanup_error is None and self.report['cleanup_complete']
                    and len(self.report['stages']) == len(self.selectors)
                    and all(row['business_passed'] for row in self.report['stages']))
        claims = {}
        if self.audit:
            try:
                with wall_deadline(60):
                    claims = self.audit.close(self.report, complete)
                if complete:
                    if tuple(claims) != self.selectors:
                        raise ValueError('Missing original stage proofs')
                    self.report['process_acceptance'] = 'submitted for independent runner verification'
            except BaseException as caught:
                cleanup_error = cleanup_error or caught
                complete = False
                self.report['process_error_type'] = type(caught).__name__
        self.report.update(status='passed' if complete else 'failed', passed=bool(complete))
        try:
            self.save()
        except BaseException as caught:
            cleanup_error = cleanup_error or caught
        # Never claim an earlier stage passed before cleanup and durable final receipt.
        for row in self.report['stages']:
            print(json.dumps({'case': row['case'], 'passed': bool(complete and not cleanup_error),
                              'business_passed': row['business_passed'],
                              'cleanup_complete': self.report['cleanup_complete'],
                              **({'acceptance': claims[row['case']]} if claims and complete and not cleanup_error else {}),
                              **row.get('evidence', {})}, ensure_ascii=False), flush=True)
        if error and cleanup_error:
            error.add_note('Stage cleanup/evidence also failed: ' + type(cleanup_error).__name__)
        elif cleanup_error:
            raise cleanup_error
        elif error is None and not complete:
            raise RuntimeError('Stage matrix incomplete; original identity retained')
