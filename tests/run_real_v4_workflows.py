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
import urllib.error
import urllib.parse
import urllib.request

from shared import db
from run_real_user_chaos_matrix import BASE, Client


class Workflow:
    def __init__(self, name, output):
        self.output = output
        self.report = {'case': name, 'passed': False, 'steps': [], 'requests': []}
        self.client = Client()
        self.save()

    def save(self):
        self.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.output.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.report, ensure_ascii=False, indent=2) + '\n')
        temporary.replace(self.output)

    def request(self, method, target, *, data=None, headers=None):
        request = urllib.request.Request(target, data=data, method=method, headers=headers or {})
        base = urllib.parse.urlsplit(BASE)
        destination = urllib.parse.urlsplit(target)
        # Production cookies remain Secure/path scoped. Only the owned local
        # acceptance connection bypasses browser transport/path restrictions.
        if (base.scheme == 'http' and base.hostname in ('127.0.0.1', '::1', 'localhost')
                and (destination.scheme, destination.netloc) == (base.scheme, base.netloc)):
            cookie = '; '.join(item.name + '=' + item.value for item in self.client.cookies)
            if cookie:
                request.add_unredirected_header('Cookie', cookie)
        return request

    def call(self, method, path, value=None, expected=(200, 201, 202)):
        target = urllib.parse.urljoin(BASE.rstrip('/') + '/', path.lstrip('./'))
        body = None if value is None else json.dumps(value, ensure_ascii=False).encode()
        request = self.request(method, target, data=body,
                               headers={'Content-Type': 'application/json'})
        for attempt in range(6):
            try:
                response = self.client.opener.open(request, timeout=45)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                raw = response.read(2 * 1024 * 1024 + 1)
                assert len(raw) <= 2 * 1024 * 1024, 'API response exceeds canary byte bound'
                payload = json.loads(raw) if raw else {}
                waiting = response.code == 503 and payload.get('waiting') is True
                if waiting and response.code not in expected and attempt < 5:
                    # Explicit ingress rejection; preserve the exact request ID/body.
                    # Transport failures and unknown outcomes are never replayed.
                    delay = max(1, min(30, int(response.headers.get('Retry-After', '1') or 1)))
                    self.report.setdefault('admission_waits', []).append({
                        'path': path, 'attempt': attempt + 1, 'seconds': delay})
                    self.save()
                else:
                    assert response.code in expected, (method, path, response.code, str(payload)[:1000])
                    return payload
            time.sleep(delay)

    def start(self):
        username = 'real-v4-' + db.ident()[:12]
        self.report['username'] = username
        self.save()
        self.call('POST', '/api/register', {'username': username, 'password': db.ident()})
        created = self.call('POST', '/api/conversations', {'title': self.report['case']})
        self.client.cid = created['id']
        self.report['conversation_id'] = self.client.cid
        self.save()

    @property
    def path(self):
        return '/api/conversations/' + self.client.cid

    def submit(self, path, value):
        value = {'request_id': db.ident(), **value}
        self.report['requests'].append({'path': path, 'body': value})
        self.save()
        result = self.call('POST', path, value, expected=(202,))
        self.report['requests'][-1]['result'] = result
        self.save()
        return value, result

    def message(self, text):
        return self.submit(self.path + '/messages', {'text': text})

    def upload(self, name, content):
        intent = self.call('POST', self.path + '/assets/uploads', {'name': name, 'size': len(content)}, expected=(201,))
        self.report['upload_intent'] = intent['id']
        self.save()
        request = urllib.request.Request(intent['url'], data=content, headers=intent.get('headers') or {}, method='PUT')
        with urllib.request.urlopen(request, timeout=60) as response:
            assert response.status in (200, 201, 204)
            assert len(response.read(16385)) <= 16384
        asset = self.call('POST', self.path + '/assets/uploads/' + intent['id'] + '/complete', {})
        return asset['id']

    def reply(self, card, action, **extra):
        return self.submit(self.path + '/interactions/' + card['id'] + '/responses',
                           {'revision': card['revision'], 'action': action, **extra})

    def wait(self, predicate, label, seconds=420):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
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
        self.report['steps'].append({'name': name, **evidence})
        self.save()

    def preview(self, card):
        option = next(item for item in card['options'] if item.get('media'))
        target = urllib.parse.urljoin(BASE.rstrip('/') + '/', option['media'][0]['url'])
        assert urllib.parse.urlsplit(target).netloc == urllib.parse.urlsplit(BASE).netloc
        results = {}
        for method, headers in (('HEAD', {}), ('GET', {'Range': 'bytes=0-127'}), ('GET', {})):
            request = self.request(method, target, headers=headers)
            with self.client.opener.open(request, timeout=45) as response:
                content = response.read(8 * 1024 * 1024 + 1)
                assert len(content) <= 8 * 1024 * 1024
                assert response.status == (206 if headers else 200)
                if method == 'HEAD':
                    assert not content and int(response.headers['Content-Length']) > 0
                elif headers:
                    assert 0 < len(content) <= 128 and response.headers.get('Content-Range')
                else:
                    assert content and response.headers.get('Content-Type', '').startswith('image/')
                    results = {'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest()}
        # The same frozen URL is inaccessible without the owning login.
        try:
            with urllib.request.urlopen(target, timeout=45) as response:
                raise AssertionError('Unauthenticated preview was delivered: ' + str(response.status))
        except urllib.error.HTTPError as error:
            assert error.code in (401, 403)
        self.step('preview_head_range_bytes_and_login', gate_id=card['id'], **results)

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
        self.report.update(passed=True, jobs=jobs, turns=turns, cleanup='retained_for_review')
        # Keep the owned conversation and receipts until post-release evidence
        # review; no deletion/cancellation hides a failed or uncertain request.
        self.save()
        print(json.dumps(self.report, ensure_ascii=False), flush=True)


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
    flow.message('使用素材馆的手势控舞模板，角色胡桃，9:16，建立方案并用 ask_user 展示剧本确认卡。'
                 '模板和角色都已明确，不需要再选。只编辑剧本，不要提交生图、生视频或合片。')
    first = flow.card('script')
    assert first['script_doc']['shots_outline']
    flow.step('compiled_script', gate_id=first['id'], version=first['plan_version'])
    _, edited = flow.reply(first, 'edit', script_edits={'title': '云杉下的手势舞·V4验收'})
    updated = flow.card('script', after=first['id'])
    assert updated['script_doc']['title'] == '云杉下的手势舞·V4验收'
    assert updated['plan_version'] != first['plan_version']
    flow.call('POST', flow.path + '/interactions/' + first['id'] + '/responses',
              {'request_id': db.ident(), 'revision': first['revision'], 'action': 'confirm'}, expected=(409,))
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--case', choices=['discovery', 'script'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_V4') != '1':
        raise RuntimeError('Set XIAOBAI_RUN_REAL_V4=1 only for authorized post-deployment canaries')
    if args.output.exists():
        raise RuntimeError('Evidence already exists; reconcile that run before starting another')
    flow = Workflow('live_v4_' + args.case, args.output)
    try:
        flow.start()
        {'discovery': discovery, 'script': script}[args.case](flow)
        flow.finish()
    except Exception as error:
        flow.report.update(error_type=type(error).__name__, error=str(error)[:2000], cleanup='retained_for_reconciliation')
        flow.save()
        raise


if __name__ == '__main__':
    main()
