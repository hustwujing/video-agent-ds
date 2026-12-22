"""Post-deployment V4 canaries: real API/director/discovery/object storage.

No generation authorization is granted. Persist request IDs before submission;
an interrupted or failed run is retained for reconciliation, never replayed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from shared import db
from shared.objects import boss_public_origin
from run_real_user_chaos_matrix import BASE, Client
from shared.settings import DATA
from user_case_journal import wall_deadline


class Workflow:
    def __init__(self, name, output):
        self.output = Path(output).absolute()
        root = Path(DATA).resolve()
        if not self.output.is_relative_to(root) or self.output.resolve() != self.output:
            raise ValueError('V4 evidence must be a new unsymlinked private DATA path')
        self.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.output.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('V4 evidence parent must be owned and private')
        self.client = Client()
        self.failed = False
        self.capture = None
        self.report = {'case': name, 'passed': False, 'business_passed': False, 'steps': [], 'requests': [],
                       'cleanup_complete': False, 'denied_requests': [], 'process_acceptance': 'needs_review; requires original process logs',
                       'limits': {'case_seconds': 1800, 'api_response_bytes': 2*1024*1024,
                                  'preview_bytes': 8*1024*1024, 'report_bytes': 256*1024,
                                  'workflow_submissions': 32, 'steps': 24},
                       'cost_scope': 'Real director/discovery model calls; no generation authorization or quote'}
        self._sync(self.output.parent.parent)
        self.save(first=True)
        # This private journal persists registration credentials and all mutation
        # intents. It is never copied into stdout or the public workflow receipt.
        self.report['request_journal'] = str(self.client.ensure_journal().path)
        self.save()

    @staticmethod
    def _sync(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(fd)
        finally: os.close(fd)

    def save(self, *, first=False):
        temporary = None
        try:
            raw = (json.dumps(self.report, ensure_ascii=False, indent=2) + '\n').encode()
            if len(raw) > 256*1024:
                raise ValueError('V4 report exceeds 256 KiB')
            if first:
                fd = os.open(self.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            else:
                fd, name = tempfile.mkstemp(prefix='.v4-report-', dir=self.output.parent)
                temporary = Path(name); os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            if temporary: temporary.replace(self.output)
            self._sync(self.output.parent)
        except BaseException:
            self.failed = True
            if self.client.journal is not None: self.client.journal.blocked = True
            raise
        finally:
            if temporary and temporary.exists(): temporary.unlink()

    def request(self, method, target, *, data=None, headers=None):
        base = urllib.parse.urlsplit(BASE); destination = urllib.parse.urlsplit(target)
        if ((destination.scheme, destination.netloc) != (base.scheme, base.netloc)
                or destination.username or destination.password or destination.fragment):
            raise ValueError('Preview must use the original API origin')
        request = urllib.request.Request(target, data=data, method=method, headers=headers or {})
        if base.scheme == 'http' and base.hostname in ('127.0.0.1', '::1', 'localhost'):
            cookie = '; '.join(item.name + '=' + item.value for item in self.client.cookies)
            if cookie: request.add_unredirected_header('Cookie', cookie)
        return request

    def call(self, method, path, value=None, expected=(200, 201, 202)):
        self.require_open()
        return self.client.call(method, path, value, expected=expected)[1]

    def require_open(self):
        if self.failed or self.client.ensure_journal().blocked:
            raise RuntimeError('Original workflow failed; reconcile without replay')
        self.client.remaining()

    def start(self):
        self.require_open()
        self.client.start(self.report['case'])
        self.report.update(username=self.client.username, owner_id=self.client.uid,
                           conversation_id=self.client.cid)
        self.save()

    @property
    def path(self):
        return '/api/conversations/' + self.client.cid

    def submit(self, path, value):
        self.require_open()
        if len(self.report['requests']) >= 32:
            raise ValueError('V4 workflow submission count exceeds 32')
        value = {'request_id': db.ident(), **value}
        self.report['requests'].append({'path': path, 'body': value})
        self.save()
        result = self.call('POST', path, value, expected=(202,))
        self.report['requests'][-1]['result'] = {key: result[key] for key in ('id','turn_id','status') if key in result}
        self.save()
        return value, result

    def message(self, text):
        return self.submit(self.path + '/messages', {'text': text})

    def upload(self, name, content):
        self.require_open()
        asset_id = self.client.upload(name, content)
        self.report['upload'] = {'asset_id': asset_id, 'bytes': len(content),
                                 'sha256': hashlib.sha256(content).hexdigest()}
        self.save()
        return asset_id

    def reply(self, card, action, **extra):
        return self.submit(self.path + '/interactions/' + card['id'] + '/responses',
                           {'revision': card['revision'], 'action': action, **extra})

    def wait(self, predicate, label, seconds=420):
        if type(seconds) is not int or not 1 <= seconds <= 420:
            raise ValueError('V4 poll timeout must be 1..420 seconds')
        deadline = min(self.client.deadline, time.monotonic() + seconds)
        while time.monotonic() < deadline:
            self.client.remaining()
            value = predicate()
            if value:
                return value
            time.sleep(2)
        raise TimeoutError(label + ': ' + self.client.cid)

    def card(self, modality, *, after=None, revision=None):
        def read():
            page = self.call('GET', self.path + '/interactions?limit=12')
            return next((card for card in page['items'] if card['status'] == 'pending'
                         and card['media_modality'] == modality and card['id'] != after
                         and (revision is None or card['revision'] == revision)), None)
        return self.wait(read, 'waiting for ' + modality + ' card')

    def idle(self):
        def read():
            with db.tx() as cur:
                cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status IN ('queued','running') "
                            'AND is_deleted=0 ORDER BY sequence_id LIMIT 1', (self.client.cid,))
                turn = cur.fetchone()
                cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND status IN ('queued','running') "
                            'AND is_deleted=0 ORDER BY pk_id LIMIT 1', (self.client.cid,))
                job = cur.fetchone()
            return not turn and not job
        self.wait(read, 'waiting for terminal tasks')

    def step(self, name, **evidence):
        if len(self.report['steps']) >= 24:
            raise ValueError('V4 workflow step limit exceeded')
        self.report['steps'].append({'name': name, **evidence})
        self.save()

    @staticmethod
    def storage_request(location, headers, method='GET'):
        if method not in ('GET', 'HEAD'):
            raise ValueError('Unsupported preview method')
        origin = boss_public_origin()
        if (not origin or not location or len(location) > 8192 or not location.startswith(origin + '/')
                or '#' in location or any(ord(c) < 33 or ord(c) > 126 for c in location)):
            raise ValueError('Unexpected preview storage origin')
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query, max_num_fields=32)
        if len(query.get('X-Amz-Signature', [])) != 1:
            raise ValueError('Expected a signed preview URL')
        request = urllib.request.Request(location, method=method)
        if method == 'GET' and headers and headers.get('Range') == 'bytes=0-127':
            request.add_header('Range', 'bytes=0-127')
        return request

    def read_preview(self, method, target, headers=None, *, authenticated=True):
        from http.cookiejar import CookieJar
        self.require_open()
        request = self.request(method, target, headers=headers)
        if not authenticated:
            request.remove_header('Cookie')
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs): return None
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.client.cookies if authenticated else CookieJar()), NoRedirect())
        with wall_deadline(min(45, self.client.remaining())):
            try: response = opener.open(request, timeout=min(45, self.client.remaining()))
            except urllib.error.HTTPError as error: response = error
            if response.status == 307 and authenticated and method in ('GET', 'HEAD'):
                with response:
                    storage = self.storage_request(response.headers.get('Location'), headers, method)
                # Separate opener, no cookie jar, no further redirects, same wall deadline.
                try:
                    response = urllib.request.build_opener(NoRedirect()).open(
                        storage, timeout=min(45, self.client.remaining()))
                except urllib.error.HTTPError as error:
                    response = error
                if 300 <= response.status < 400:
                    response.close()
                    raise ValueError('Unexpected second preview redirect')
            with response:
                content = response.read(8*1024*1024 + 1)
                if len(content) > 8*1024*1024:
                    raise ValueError('Preview exceeds eight MiB')
                if self.capture and not authenticated:
                    self.report['denied_requests'].append(dict(trace_id=response.headers.get('X-Trace-ID'),
                                                               request_id=response.headers.get('X-Request-ID')))
                return response.status, content, {key: response.headers.get(key) for key in ('Content-Length','Content-Type','Content-Range')}

    def preview(self, card):
        option = next(item for item in card['options'] if item.get('media'))
        target = urllib.parse.urljoin(BASE.rstrip('/') + '/', option['media'][0]['url'])
        assert urllib.parse.urlsplit(target).netloc == urllib.parse.urlsplit(BASE).netloc
        results = {}; statuses = []
        size, prefix = 0, b''
        for method, headers in (('HEAD', {}), ('GET', {'Range': 'bytes=0-127'}), ('GET', {})):
            status, content, actual_headers = self.read_preview(method, target, headers)
            statuses.append(status)
            assert status == (206 if headers else 200)
            if method == 'HEAD':
                size = int(actual_headers['Content-Length'])
                assert not content and 0 < size <= 8*1024*1024
            elif headers:
                prefix = content
                assert len(prefix) == min(128, size)
                assert actual_headers.get('Content-Range') == f'bytes 0-{len(prefix)-1}/{size}'
            else:
                assert len(content) == size and content.startswith(prefix)
                assert actual_headers.get('Content-Type', '').startswith('image/')
                results = {'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}
        # Same frozen URL, separate empty CookieJar, no redirect or credential forwarding.
        status, _, _ = self.read_preview('GET', target, authenticated=False)
        assert status in (401, 403), 'Unauthenticated preview must remain inaccessible'
        self.step('preview_head_range_bytes_and_login', gate_id=card['id'], statuses=statuses,
                  unauthenticated_status=status, **results)

    def finish(self):
        self.idle()
        with db.tx() as cur:
            cur.execute('SELECT id,kind,status,phase FROM media_jobs WHERE conversation_id=%s '
                        'ORDER BY pk_id LIMIT 33', (self.client.cid,))
            jobs = cur.fetchall()
            assert len(jobs) <= 32
            assert all(row['kind'] in ('image_search', 'reference_discover') for row in jobs), jobs
            assert all(row['status'] == 'completed' and row['phase'] == 'done' for row in jobs), jobs
            cur.execute("SELECT request_key FROM discovery_model_attempts WHERE conversation_id=%s "
                        "AND state IN ('started','unknown') LIMIT 1", (self.client.cid,))
            assert not cur.fetchone(), 'Original model request remains unresolved'
            cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (self.client.cid,))
            assert not cur.fetchone(), 'Canary must not submit generation requests'
            cur.execute('SELECT id,status FROM turns WHERE conversation_id=%s AND is_deleted=0 '
                        'ORDER BY sequence_id LIMIT 65', (self.client.cid,))
            turns = cur.fetchall()
            assert turns and len(turns) <= 64 and all(row['status'] == 'completed' for row in turns), turns
        self.report.update(business_passed=True, jobs=jobs, turns=turns, cleanup='pending')
        self.save()

    def finalize(self, error=None):
        secondary = None
        if error:
            self.failed = True
            self.report.update(error_type=type(error).__name__, cleanup='retained_for_reconciliation')
        else:
            try:
                self.report['cleanup'] = 'intent'
                self.save()
                self.report['cleanup_complete'] = bool(self.client.cleanup())
                self.report['cleanup'] = 'done' if self.report['cleanup_complete'] else 'retained_for_reconciliation'
            except BaseException as caught:
                secondary = caught
                self.report.update(cleanup='retained_for_reconciliation', cleanup_error_type=type(caught).__name__)
        self.report['passed'] = bool(error is None and secondary is None and self.report['business_passed']
                                     and self.report['cleanup_complete'])
        if self.capture:
            try:
                if self.report['passed']:
                    self.capture.record_workflow(self.report)
                    self.capture.finish_flow(self.report)
                    self.report['process_acceptance']=self.capture.gate_status
            except BaseException as caught:
                secondary=secondary or caught
                self.report.update(passed=False,process_error_type=type(caught).__name__)
            finally:
                if not self.capture.finished:
                    try:
                        self.capture.capture.finish(directory=self.capture.directory)
                    except BaseException as caught:
                        secondary=secondary or caught
        try:
            self.save()
        except BaseException as caught:
            secondary = secondary or caught
        print(json.dumps({'case': self.report['case'], 'passed': bool(self.report['passed'] and not secondary),
                          'business_passed': self.report['business_passed'],
                          'cleanup_complete': self.report['cleanup_complete'],
                          'error_type': type(error or secondary).__name__ if error or secondary else None,
                          'output': str(self.output), **{k:self.report[k] for k in ('acceptance','conversation_id')
                                                         if k in self.report}}, ensure_ascii=False), flush=True)
        if error and secondary:
            error.add_note('V4 final evidence/cleanup also failed: ' + type(secondary).__name__)
        elif secondary:
            raise secondary
        elif error is None and not self.report['passed']:
            if self.report['cleanup_complete']:
                raise RuntimeError('V4 process evidence did not pass; original cleanup complete')
            raise RuntimeError('Original V4 cleanup did not complete; retained for reconciliation')


def discovery(flow):
    flow.message('请实际搜索“原神 宵宫 立绘”图片，调用 image_search，limit=2，'
                 '启用站点引导和图片筛选。完成后用 ask_user 图片卡展示真实候选，'
                 '允许刷新和自定义上传，等我选择。刷新时也用真实搜索。不建立方案、不生成素材。')
    first = flow.card('image')
    flow.preview(first)
    _, receipt = flow.reply(first, 'refresh')
    refreshed = flow.card('image', revision=first['revision'] + 1)
    assert refreshed['id'] == first['id']
    flow.preview(refreshed)
    flow.step('refresh', turn_id=receipt['turn_id'], revision=refreshed['revision'])
    request, selected = flow.reply(refreshed, 'select', selected_ids=[refreshed['options'][0]['id']])
    replay = flow.call('POST', flow.path + '/interactions/' + refreshed['id'] + '/responses', request, expected=(202,))
    assert replay == selected
    flow.idle()
    flow.step('selection_idempotency', turn_id=selected['turn_id'])
    flow.message('请用 ask_user 发一张文字自定义选择卡，允许自定义和上传。'
                 '我会上传纯文本说明文件，收到后只阅读并简短确认，不搜索、不生成、不建立方案。')
    custom = flow.card('text')
    asset = flow.upload('notes.v4.txt', '验收暗号：云杉。只需确认收到。'.encode())
    _, receipt = flow.reply(custom, 'custom', text='请读取附件并确认暗号。', asset_ids=[asset])
    flow.idle()
    with db.tx() as cur:
        cur.execute('SELECT payload FROM turns WHERE id=%s AND conversation_id=%s',
                    (receipt['turn_id'], flow.client.cid))
        payload = db.decode(cur.fetchone()['payload'])
        assert payload['attachments'][0]['id'] == asset
    flow.step('arbitrary_text_upload_receipt', asset_id=asset, turn_id=receipt['turn_id'])


def script(flow):
    from real_catalog_reply import catalog_reply
    flow.message('使用素材馆的手势控舞模板，角色胡桃默认造型，9:16。先展示库内角色图片多选卡，'
                 '我点选后建立方案并展示剧本确认卡。只编辑剧本，不要提交生图、生视频或合片。')
    flow.idle()
    receipt = catalog_reply(flow.client, reply=flow.reply)
    flow.step('confirmed_character', gate_id=receipt['id'], turn_id=receipt['turn_id'])
    first = flow.card('script')
    assert first['script_doc']['shots_outline']
    flow.step('compiled_script', gate_id=first['id'], version=first['plan_version'])
    _, edited = flow.reply(first, 'edit', script_edits={'title': '云杉下的手势舞·V4验收'})
    updated = flow.card('script', after=first['id'])
    assert updated['script_doc']['title'] == '云杉下的手势舞·V4验收'
    assert updated['plan_version'] != first['plan_version']
    flow.call('POST', flow.path + '/interactions/' + first['id'] + '/responses',
              {'request_id': db.ident(), 'revision': first['revision'], 'action': 'confirm'}, expected=(409,))
    if flow.capture:
        flow.report['denied_requests'].append(flow.client.last_response_ids)
    flow.step('edit_invalidates_original', turn_id=edited['turn_id'], version=updated['plan_version'])
    request, receipt = flow.reply(updated, 'confirm')
    assert flow.call('POST', flow.path + '/interactions/' + updated['id'] + '/responses', request, expected=(202,)) == receipt
    flow.idle()
    with db.tx() as cur:
        cur.execute('SELECT content_hash,confirmed_hash,confirmation_gate_id FROM creative_plans '
                    'WHERE conversation_id=%s AND run_id=%s AND is_deleted=0', (flow.client.cid, updated['run_id']))
        row = cur.fetchone()
        assert row['content_hash'] == row['confirmed_hash'] == updated['plan_version']
        assert row['confirmation_gate_id'] == updated['id']
        cur.execute("SELECT id FROM approvals WHERE conversation_id=%s AND status='approved' LIMIT 1", (flow.client.cid,))
        assert not cur.fetchone(), 'Creative confirmation must not grant paid consent'
    flow.step('version_bound_confirmation_without_paid_approval', turn_id=receipt['turn_id'])


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', choices=['discovery', 'script', 'reference_notice'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--process-log',action='append',default=[])
    parser.add_argument('--verify-notice', action='store_true')
    args = parser.parse_args(argv)
    if args.verify_notice and args.case != 'discovery':
        parser.error('Only discovery can verify search notices')
    if args.case == 'reference_notice' and not args.process_log:
        parser.error('Reference notice requires original service logs')
    if os.getenv('XIAOBAI_RUN_REAL_V4') != '1':
        raise RuntimeError('Set XIAOBAI_RUN_REAL_V4=1 only for authorized post-deployment canaries')
    if args.output.exists():
        raise RuntimeError('Evidence already exists; reconcile that run before starting another')
    flow = Workflow('live_v4_' + args.case, args.output)
    if args.process_log:
        from real_edit_acceptance import log_argument
        from v4_workflow_capture import V4Capture
        flow.capture=V4Capture([log_argument(item) for item in args.process_log],
                               args.output.with_suffix('.process'),flow.report['case'])
        flow.capture.preflight()
    error = None
    try:
        with wall_deadline(min(1800, flow.client.remaining())):
            flow.start()
            if args.case == 'reference_notice':
                flow.message('请用 reference_discover 指定 scope=bilibili 只检索一次“手势控舞”的公开视频，最多 3 个。'
                             '告诉我结果和下一步。不要分析、生成或建方案。')
            else:
                {'discovery': discovery, 'script': script}[args.case](flow)
            flow.finish()
            if args.verify_notice or args.case == 'reference_notice':
                from discovery_notice import check_notice
                view = check_notice(flow.client)
                flow.step('visible_notice', **view)
                if args.case == 'reference_notice' and not view['observed']:
                    raise ValueError('No external limitation was observed')
    except BaseException as caught:
        error = caught
        raise
    finally:
        flow.finalize(error)


if __name__ == '__main__':
    main()
