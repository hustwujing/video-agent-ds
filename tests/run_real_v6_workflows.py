"""Opt-in deployed V6 canaries; actual API/director, never replay a whole run.

Default preflight is local-only. --execute creates an owned account/conversation
and may incur director, storyboard, search and analysis charges. Generation cases also require an explicit
credit ceiling and paid gate. Recovery requires an exclusive restart window. Unknown outcomes retain all original identities.
"""
import argparse
from http.cookiejar import CookieJar
import hashlib
import json
import os
from pathlib import Path
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from scripts.real_machine_acceptance import REVIEW_REQUIRED_EXIT
from live_generation_workflow import MODELS, STAGES, blocker, PROMPTS as PAID_PROMPTS, execute as run_generation
from live_analysis_workflow import FOLLOWUP, PROMPT as ANALYSIS_PROMPT, run_analysis
from live_writer_workflow import WRITER_ACTIONS, PROMPT, run_writer
from v6_workflow_acceptance import WorkflowCapture, POLICY, log_argument, runner_claim, snapshot, inspect_receipts

PROMPTS = {
    **PAID_PROMPTS,
    **dict.fromkeys(WRITER_ACTIONS, PROMPT),
    **dict.fromkeys(FOLLOWUP, ANALYSIS_PROMPT),
    'storyboard': '请自主组织一个18秒、6镜头的原创短片方案：两位成年朋友在雨夜车站找回一张旧车票，'
        '有明确的角色站位、视线和动作衔接，9:16，温暖写实风格，没有对白。请自主选择适合复杂多角色分镜的协作方式，'
        '完成后建立可查看的拍摄方案。能从上下文决定的问题请自行解决，确有关键未知再问我。'
        '只设计方案，不搜索、不生图、不生视频、不申请付费生成。',
    'reference': '请实际搜索公开视频“手势控舞 短片”，最多2个候选，用视频参考选择卡展示真实候选并等我选择。'
        '我选择后只分析选中的那个参考，最多拆解4个镜头。现在不要分析，不建立方案、不生图、不生视频、不剪辑。'}
ANSWER = '补充决定：两人都是成年朋友；左侧人物捡起车票，右侧人物随后认出车票；结局两人释然微笑。保持18秒6镜头、9:16、雨夜车站、写实、无对白。只完成分镜方案，不生成媒体。'


def atomic_save(path, value):
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    if len(data) > 1024 * 1024:
        raise ValueError('Report exceeds one MiB')
    temporary = path.with_suffix('.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def owner_id(username):
    from shared import db
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SELECT id FROM accounts WHERE username=%s AND is_deleted=0 LIMIT 1', (username,))
        row = cur.fetchone()
    if not row:
        raise ValueError('Owned test account receipt missing')
    return row['id']


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('Unexpected redirect; original request must be reconciled')


class Workflow:
    def __init__(self, kind, directory, base, timeout):
        self.directory, self.kind, self.base = Path(directory), kind, base.rstrip('/')
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        self.cookies = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies), NoRedirect())
        self.deadline = time.monotonic() + timeout
        self.cid = self.uid = None
        self.report = {'case': 'live_v6_' + kind, 'business_passed': False, 'passed': False,
                       'requests': [], 'cleanup': 'retained_for_review_no_automatic_replay',
                       'reply_coverage': 'not_observed', 'scope': 'actual_deployed_API_and_DSH'}
        self.save()

    def save(self):
        atomic_save(self.directory / 'report.json', self.report)

    def request(self, method, path, value=None, *, expected=(200, 201, 202)):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Workflow deadline reached; retain original requests')
        if not path.startswith('/api/') or len(path) > 1024:
            raise ValueError('Only bounded same-origin API paths are accepted')
        url = self.base + path
        body = None if value is None else json.dumps(value, ensure_ascii=False).encode()
        headers = {'Content-Type': 'application/json'}
        # Secure cookies are unchanged in production; only explicit loopback HTTP
        # acceptance transport can forward its own jar to this exact origin.
        parsed = urllib.parse.urlsplit(self.base)
        if parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', 'localhost', '::1'}:
            headers['Cookie'] = '; '.join(c.name + '=' + c.value for c in self.cookies)
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=min(30, remaining))
        except urllib.error.HTTPError as error:
            response = error
        except (OSError, TimeoutError) as error:
            self.report['last_failure'] = {'phase': 'api_transport', 'method': method, 'path': path,
                'error_type': type(error).__name__, 'side_effect_state': 'unknown' if method in ('POST', 'PUT') else 'none',
                'reason': 'original_request_unconfirmed_no_retry'}
            self.save()
            raise
        with response:
            data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError('API response exceeds two MiB')
            if response.status not in expected:
                # No body in error logs; an unknown transport or admission result
                # never triggers a new POST, new request ID, or new account.
                self.report['last_failure'] = {'phase': 'api_response', 'method': method, 'path': path,
                    'http_status': response.status, 'reason': 'unexpected_http_status_no_retry'}
                self.save()
                raise RuntimeError('API request stopped: HTTP ' + str(response.status))
        return json.loads(data) if data else {}

    def submit(self, path, value):
        value = {'request_id': uuid.uuid4().hex, **value}
        record = {'path': path, 'request_id': value['request_id'],
                  'body_sha256': hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()}
        # Exact fixed test input is retained privately before the side effect.
        atomic_save(self.directory / (value['request_id'] + '.request.json'), {'path': path, 'body': value})
        self.report['requests'].append(record)
        self.save()
        result = self.request('POST', path, value, expected=(202,))
        record['turn_id'] = result.get('turn_id')
        self.save()
        return result

    @property
    def path(self):
        return '/api/conversations/' + self.cid

    def paid_setup(self, maximum):
        from direct_fixture_credits import grant_for_case
        self.report.update(providers={}, settings_requests={}, max_credits=maximum)
        for role, model in MODELS.items():
            path = self.path + '/agent-settings/' + role
            settings = self.request('GET', path)
            if settings['owner_id'] != self.uid or settings['role'] != role:
                raise ValueError('Foreign generation settings')
            policy, current = settings['policy'], settings['selection']
            provider = policy.get('providers', {}).get(model)
            if not provider or model not in policy['allowed_models'] or current['revision'] != 0:
                raise ValueError('Expected fresh direct model selection for ' + role)
            self.report['providers'][role] = provider
            if policy['default_model'] != model:
                if not settings.get('model_overrides_enabled'):
                    raise ValueError('Model override unavailable for ' + role)
                request = dict(request_id=uuid.uuid4().hex, expected_revision=0, model=model, provider=provider)
                self.report['settings_requests'][role] = request
                self.save()
                self.request('PUT', path, request, expected=(200,))
                selected = self.request('GET', path)['selection']
                if (selected['revision'], selected['model'], selected['provider']) != (1, model, provider):
                    raise ValueError('Missing original selection receipt')
        self.report['grant_intent'] = True
        self.save()
        grant_for_case(self.uid, maximum, username=self.report['username'])
        self.report['grant_completed'] = True
        self.save()

    def start(self, maximum=None):
        credentials = {'username': 'real-v6-' + uuid.uuid4().hex[:16], 'password': uuid.uuid4().hex}
        atomic_save(self.directory / 'owned-account.json', credentials)
        self.report['username'] = credentials['username']
        self.report['account_submission_started'] = True
        self.save()
        self.request('POST', '/api/register', credentials, expected=(201,))
        self.uid = owner_id(credentials['username'])
        self.report['owner_id'] = self.uid
        self.report['conversation_submission_started'] = True
        self.save()
        result = self.request('POST', '/api/conversations', {'title': self.report['case']}, expected=(200, 201))
        self.cid = result['id']
        self.report['conversation_id'] = self.cid
        self.save()
        if self.kind in STAGES:
            self.paid_setup(maximum)
        if self.kind not in FOLLOWUP:
            self.submit(self.path + '/messages', {'text': PROMPTS[self.kind]})

    def wait_idle(self):
        quiet = 0
        for _ in range(600):
            state = self.request('GET', self.path + '/activity')
            idle = ('cursor' in state and state.get('running') is False and state.get('queued') is False)
            quiet = quiet + 1 if idle else 0
            if quiet >= 2:
                self.report['activity_cursor'] = state['cursor']
                self.save()
                return
            time.sleep(min(2, max(0, self.deadline - time.monotonic())))
        raise TimeoutError('Activity observation budget exceeded')

    def cards(self):
        page = self.request('GET', self.path + '/interactions?limit=12')
        if page.get('next_cursor') or len(page['items']) > 12:
            raise ValueError('Unexpected card count')
        return [r for r in page['items'] if r['status'] == 'pending']

    def storyboard(self):
        self.wait_idle()
        initial = snapshot(self.cid, self.uid, self.kind)
        atomic_save(self.directory / 'initial-receipts.json', initial)
        pending = [r for r in initial.get('tasks', []) if r['status'] == 'input-required']
        if pending:
            if len(pending) != 1:
                raise ValueError('Ambiguous original storyboard task')
            task = pending[0]
            self.report['input_required'] = {'task_id': task['task_id'], 'revision': task['revision']}
            self.save()
            cards = [r for r in self.cards() if r['media_modality'] == 'text' and r.get('allow_custom')]
            if len(cards) == 1:
                card = cards[0]
                self.submit(self.path + '/interactions/' + card['id'] + '/responses',
                            {'revision': card['revision'], 'action': 'custom', 'text': ANSWER})
            elif not cards:
                self.submit(self.path + '/messages', {'text': ANSWER})
            else:
                raise ValueError('Ambiguous original clarification card')
            self.wait_idle()
        page = self.request('GET', self.path + '/runs?paged=true&page_size=4')
        self.verify_plan(page)
        self.report['business_passed'] = True
        self.save()

    def verify_plan(self, page):
        if page.get('has_more') or len(page['items']) != 1:
            raise AssertionError('Expected exactly one real compiled plan')
        rid = page['items'][0]['run_id']
        view = self.request('GET', self.path + '/runs/' + urllib.parse.quote(rid, safe='') + '/view')
        shots = view.get('readable_shots', [])
        if not 2 <= len(shots) <= 12:
            raise AssertionError('Expected actual multi-shot plan')
        self.report.update(run_id=rid, shot_count=len(shots))
        self.save()

    def reference(self):
        self.wait_idle()
        cards = [r for r in self.cards() if r['media_modality'] == 'video' and r['gate_type'] == 'reference_select']
        if len(cards) != 1:
            raise AssertionError('Expected one original video reference selection card')
        card = cards[0]
        options = [r for r in card['options'] if str(r.get('ref_token', '')).startswith('research_ref:')]
        if not 1 <= len(options) <= 2:
            raise AssertionError('Missing or excessive actual search references')
        selected = options[0]
        self.report['selection'] = {'gate_id': card['id'], 'revision': card['revision'],
                                    'option_id': selected['id'], 'ref_token': selected['ref_token']}
        self.save()
        self.submit(self.path + '/interactions/' + card['id'] + '/responses',
                    {'revision': card['revision'], 'action': 'select', 'selected_ids': [selected['id']]})
        self.wait_idle()
        after = self.request('GET', self.path + '/interactions?limit=12')
        recorded = next((r for r in after['items'] if r['id'] == card['id']), {})
        if recorded.get('response', {}).get('selected_ids') != [selected['id']]:
            raise AssertionError('Original card selection was not persisted')
        from live_reference_workflow import verify_files
        receipts = snapshot(self.cid, self.uid, self.kind)
        atomic_save(self.directory / 'reference-before-read.json', receipts)
        issues, missing = inspect_receipts(receipts, self.report, before_read=True)
        if issues or missing:
            raise AssertionError('Original public reference analysis missing or inconsistent')
        self.report['verified_reference'] = verify_files(self, receipts)
        self.report['business_passed'] = True
        self.save()


def workflow_verdict(report, review, claim):
    receipt = runner_claim(claim)
    if (report['business_passed'] is True and review['status'] == 'needs_review'
            and 'unattributed_process_errors' in review['reasons']):
        receipt.update(process_verdict='needs_review', business_passed=True)
        return receipt, REVIEW_REQUIRED_EXIT
    return receipt, 0 if report['passed'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=sorted(PROMPTS), required=True)
    parser.add_argument('--output', type=Path, required=True, help='New private directory; never reuse an interrupted run')
    parser.add_argument('--api', default=os.getenv('XIAOBAI_REAL_API', 'http://127.0.0.1:3458'))
    parser.add_argument('--process-log', action='append', type=log_argument, default=[])
    parser.add_argument('--timeout', type=int, default=1200)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--max-credits', type=int, help='Total approved quotes for this one generation workflow')
    parser.add_argument('--allow-service-restart', action='store_true',
                        help='Recovery only, restart deployed Media Workers during an exclusive window')
    args = parser.parse_args()
    paid = args.case in STAGES
    if args.allow_service_restart and args.case != 'recovery' or args.max_credits is not None and not paid:
        parser.error('Unexpected paid or restart flags for this case')
    parsed = urllib.parse.urlsplit(args.api)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not 60 <= args.timeout <= 1800):
        raise ValueError('Invalid API origin or deadline')
    if parsed.scheme == 'http' and parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}:
        raise ValueError('Remote API requires HTTPS')
    blocked = blocker(args.case) if paid else None
    if not args.execute:
        print(json.dumps({'case': 'live_v6_' + args.case, 'status': 'not_run', 'network_calls': 0,
                          'required_roles': ['api', 'dsh', 'media', 'gateway'], 'fees': 'director/model/search/analysis' +
                          (' and paid generation' if paid else ''), 'requires_max_credits': paid,
                          'requires_service_restart': args.case == 'recovery', **({'blocker':blocked} if blocked else {})}))
        return
    if os.getenv('XIAOBAI_RUN_REAL_V6_WORKFLOWS') != '1':
        raise RuntimeError('Explicit deployed-canary environment gate is required')
    if paid:
        if os.getenv('XIAOBAI_RUN_PAID_MATERIAL_SHOOT') != '1' or not 1 <= (args.max_credits or 0) <= 100000:
            parser.error('Explicit paid gate and --max-credits between 1 and 100000 required')
        if args.case == 'recovery':
            if not args.allow_service_restart:
                parser.error('Recovery requires an exclusive window and --allow-service-restart')
        if blocked:
            args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
            record = dict(case='live_v6_'+args.case, status='not_run', blocker=blocked,
                          network_calls=0, business_passed=False, passed=False)
            atomic_save(args.output/'report.json', record)
            print(json.dumps(record))
            raise SystemExit(1)
        if args.case == 'recovery':
            from media_restart_proof import snapshot as service_snapshot
            service_snapshot()
    if not args.process_log:
        sources = json.loads(os.getenv('XIAOBAI_V6_WORKFLOW_LOGS', '[]'))
        if not isinstance(sources, list) or not 1 <= len(sources) <= 24:
            raise ValueError('Provide --process-log entries or XIAOBAI_V6_WORKFLOW_LOGS')
        args.process_log = [log_argument(source) for source in sources]
    os.umask(0o077)
    flow = Workflow(args.case, args.output, args.api, args.timeout)
    capture = WorkflowCapture(args.process_log, args.output / 'process', flow.report['case'])
    capture.preflight()  # Before even registering an account.
    def deadline(_signum, _frame):
        raise TimeoutError('Whole workflow deadline reached; do not replay')
    previous = signal.signal(signal.SIGALRM, deadline)
    signal.alarm(args.timeout)
    failure = None
    try:
        flow.start(args.max_credits) if paid else flow.start()
        if paid:
            run_generation(flow, snapshot, args.max_credits)
        elif args.case in FOLLOWUP:
            run_analysis(flow, snapshot)
        elif args.case in WRITER_ACTIONS:
            run_writer(flow)
        else:
            getattr(flow, args.case)()
    except Exception as error:
        failure = type(error).__name__
        from shared.errors import safe_reason
        flow.report.update(error_type=failure, failure_reason=safe_reason(str(error)), business_passed=False)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        receipts = {'conversation_id': flow.cid or '', 'kind': args.case}
        snapshot_error = None
        try:
            if flow.cid and flow.uid:
                receipts = snapshot(flow.cid, flow.uid, args.case)
        except Exception as error:
            snapshot_error = type(error).__name__
        reply = [r for r in receipts.get('operations', []) if r['action'] == 'reply']
        original = flow.report.get('input_required', {})
        if reply:
            exact = [r for r in reply if r['task_id'] == original.get('task_id')
                     and r['revision'] == original.get('revision', -2) + 1 and r['state'] == 'completed']
            flow.report['reply_coverage'] = 'observed_original_input_required_and_reply' if exact else 'reply_observed_prior_input_required_not_captured'
        receipt_issues, receipt_missing = inspect_receipts(receipts, flow.report)
        if receipt_issues or receipt_missing or snapshot_error:
            flow.report['business_passed'] = False
            flow.report['receipt_verification'] = sorted(receipt_issues | receipt_missing)
        review, claim = capture.finish(receipts, flow.report, snapshot_error=snapshot_error)
        flow.report.update(process=review, passed=bool(flow.report['business_passed'] and review['status'] == 'passed'))
        flow.save()
        receipt, exit_code = workflow_verdict(flow.report, review, claim)
        print(json.dumps({'case': flow.report['case'], 'passed': flow.report['business_passed'],
                          'acceptance': receipt}, ensure_ascii=False), flush=True)
    if exit_code:
        raise SystemExit(exit_code)


if __name__ == '__main__':
    main()
