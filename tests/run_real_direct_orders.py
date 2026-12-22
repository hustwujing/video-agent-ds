"""One explicitly authorized direct-tools order. No autonomous director or billing claim.

Run one selector via scripts/run_real_machine_cases.py. XIAOBAI_RUN_PAID_DIRECT_ORDER=1,
XIAOBAI_DIRECT_PROBE_CONFIG_DATA (trusted absolute data directory), and route-specific
XIAOBAI_PAID_<ROUTE>_INTENT (new 32 hex nonce) and _MAX_CREDITS (integer) required.
The nonce is consumed before creating fixtures. Never retry or remove its directory.
"""
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import traceback
from unittest.mock import patch

import redis

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from check_direct_director import Director
from check_priority_dispatch import wait_owned_redis, stop_owned_redis
from test_direct_story import state
import direct_dispatch
from scripts.real_machine_hooks import DirectToolEvidence
from shared import credit_ledger, db, direct_channel, direct_offers, direct_runtime as rt
from shared import generation_settings, media, run_state, turns
from shared.credit_pricing import credit_units
from shared.direct_media_http import HTTPS
from shared.media_routes import RouteAccess
from shared.objects import digest
from tools import Tools


# Only already probed, fixed text-only profiles. No raw prompt or URL from users.
CASES = {
    'openai-image': ('G1.1', 'png', 1024, 1024, 0),
    'ark-image': ('A1-T1', 'mjpeg', 2048, 2048, 0),
    'ark-video': ('A2-T1', 'h264', 864, 496, 4),
    'happywan': ('H1-T1', 'h264', 854, 480, 2),
}
PROMPT = '一只蓝绿色陶杯静放在浅木桌上，午后窗边，柔和阳光缓缓移动，固定镜头，无文字、无人物。'


def persist(folder, name, **fields):
    raw = json.dumps(fields, ensure_ascii=True, allow_nan=False).encode()
    assert len(raw) <= 65536
    with (folder / name).open('xb') as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def authorize(name):
    key = 'XIAOBAI_PAID_' + name.replace('-', '_').upper()
    token = os.environ.get(key + '_INTENT', '')
    budget = os.environ.get(key + '_MAX_CREDITS', '')
    source = Path(os.environ.get('XIAOBAI_DIRECT_PROBE_CONFIG_DATA', ''))
    if (not __debug__ or os.getenv('XIAOBAI_RUN_PAID_DIRECT_ORDER') != '1'
            or not re.fullmatch('[a-f0-9]{32}', token) or not re.fullmatch('[1-9][0-9]{0,5}', budget)
            or not source.is_absolute() or not source.is_dir()):
        raise ValueError('missing direct order authorization')
    assert rt.DATA.resolve() == ROOT / '.data' and not rt.DATA.is_symlink()
    assert os.getenv('XIAOBAI_DB_HOST', '127.0.0.1') == '127.0.0.1'
    assert os.getenv('MYSQL_ROOT_PASSWORD') and os.getenv('XIAOBAI_BOS_PREFIX')
    os.umask(0o077)
    parent = rt.DATA / 'paid-direct-orders'
    parent.mkdir(mode=0o700, exist_ok=True)
    rt._private(parent.lstat(), directory=True)
    folder = parent / token
    folder.mkdir(mode=0o700)
    return source, folder, credit_units(int(budget))


def selected_offer(catalog, name):
    # Inactive versions are retained solely for original request recovery.
    grants = direct_offers.load_offers(catalog).access
    route, = [access.route for access in grants if access.route.ref.route_id == name]
    row, = [r for r in rt._read('direct-offers.json')
            if r['route_id'] == name and r['version'] == route.ref.version]
    return route, row


def isolated_binding(source, name):
    # Validate the installed route, evidence and credential binding before deriving
    # one in-memory test permission. Never write runtime files or alter the server.
    with patch.object(rt, 'DATA', source):
        catalog = rt.load_catalog()
        authorized, row = selected_offer(catalog, name)
        def selected(filename):
            entry, = [r for r in rt._read(filename)
                      if r['route_id'] == name and r['version'] == row['version']]
            return entry
        config = selected('direct-catalog.json')
        auth = selected('direct-runtime.json')
    route = rt._route(config)
    rt._binding(route, auth)
    assert route == authorized and config['active'] and row['allowed'] and row['verified'] and row['deployed']
    grant = RouteAccess(route, 'isolated-direct-order', True, True, True)
    row.update(verified=True, deployed=True, allowed=True, evidence_id=grant.evidence_id,
               binding=direct_offers.binding_digest(grant))
    fixture = {'direct-catalog.json': [config], 'direct-runtime.json': [auth], 'direct-offers.json': [row]}
    with patch.object(rt, '_read', side_effect=fixture.__getitem__):
        offers = direct_channel.configure(rt.load_catalog())
        runtime = rt.load_runtime(access=offers.access)
    offer = offers.resolve(route.adapter.role, route.model, route.provider)
    assert offer.route == route and CASES[name][0] in row['prices']
    return runtime, route


def start_cache(stack):
    directory = stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / '.data'))
    socket = Path(directory) / 'cache.sock'
    process = subprocess.Popen(['redis-server', '--port', '0', '--unixsocket', str(socket),
        '--unixsocketperm', '700', '--dir', directory, '--save', '', '--appendonly', 'no',
        '--maxmemory', '64mb', '--maxmemory-policy', 'noeviction'], env={'PATH': os.defpath},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    stack.callback(stop_owned_redis, process)
    url = 'unix://' + str(socket)
    client = redis.Redis.from_url(url, socket_connect_timeout=.5, socket_timeout=.5)
    stack.callback(client.close)
    wait_owned_redis(process, client)
    return url


class Order(Director):
    sent = polls = 0
    task = None
    verified = False

    def close_database(self):
        if self.sent and not self.verified:
            self.admin.close()
        else:
            super().close_database()

    def keys(self):
        page = self.store.client.list_objects_v2(Bucket=self.store.bucket, Prefix=self.prefix+'/', MaxKeys=16)
        assert not page.get('IsTruncated')
        return [r['Key'] for r in page.get('Contents', [])]

    def clean_objects(self):
        if self.sent and not self.verified:
            return
        keys = self.keys()
        assert self.prefix.endswith('/probes/' + self.ident)
        assert all(k.startswith(self.prefix + '/runtime/sha256/') for k in keys)
        for key in keys:
            self.store.client.delete_object(Bucket=self.store.bucket, Key=key)
        assert not self.keys()
        self.removed = len(keys)

    def prepare(self, stack, source):
        self.redis_url = start_cache(stack)
        self.setUp()
        assert self.name.startswith('xiaobai_claim_check_provider_delete_')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name')
            assert cur.fetchone()['name'] == self.name
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.folder)))
        self.runtime, self.route = isolated_binding(source, self.route_id)
        self.store = self.runtime.store
        assert not self.keys()
        self.addCleanup(self.clean_objects)
        self.cli = self.enterContext(patch.object(Tools, 'cli', side_effect=AssertionError('CLI forbidden')))
        self.phase, self.target = ('batch', 's') if self.seconds else ('design', 'd')
        self.selection = dict(phase=self.phase, run_id='run', shot_ids=[self.target])
        image = self.route.model if not self.seconds else 'seedream-5.0-pro'
        video = self.route.model if self.seconds else 'sed2'
        os.environ.update(XIAOBAI_IMAGE_MODEL=image, XIAOBAI_VIDEO_MODEL=video,
                          XIAOBAI_IMAGE_ALLOWED_MODELS=image, XIAOBAI_VIDEO_ALLOWED_MODELS=video)
        self.data = state(image=image, video=video)
        self.data.update(conversation_id=self.cid, script_doc={'title':'静物拍摄'})
        design, shot = self.data['design_image_stage'][0], self.data['video_shots'][0]
        design['prompt'] = shot['prompt'] = PROMPT
        if self.route_id == 'openai-image':
            design.update(image_resolution='1K', image_quality='low', uses_default_image_quality=False)
        if self.seconds:
            shot['duration_sec'] = float(self.seconds)
            shot['adapter_routes']['primary']['params']['duration'] = self.seconds
        persist(self.folder, 'fixture', database=self.name, conversation=self.cid, owner=self.uid, prefix_id=self.ident)
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')", (self.uid,self.uid))
            cur.execute("""INSERT INTO conversations(id,owner_id,title,session_id,workspace,active_run)
                           VALUES (%s,%s,'fixture',%s,'{}','run')""", (self.cid,self.uid,self.cid))
            self.data['generation_settings'] = generation_settings.resolve(cur, dict(id=self.cid,owner_id=self.uid))
        self.publish()
        with db.tx() as cur:
            credit_ledger.grant(cur,self.uid,'fixture',units=self.limit,actor='fixture',evidence='test')
            db.enqueue(cur,self.cid,'request','user',{'text':'生成静物样片'})
        self.conv, self.turn = turns.claim()
        proposal = self.tools().call('run_generation', dict(self.selection,dry_run=True))
        self.amount = credit_units(proposal['estimated_credits'])
        item, = proposal['items']
        assert proposal['direct'] and proposal['price_version'] == self.route.price_version
        assert proposal['model'] == self.route.model and proposal['provider'] == self.route.provider
        assert item['id'] == self.target and 0 < self.amount <= self.limit
        assert item['mode'] == ('text_to_video' if self.seconds else 'text_to_image')
        if self.seconds:
            assert item['duration_sec'] == self.seconds and item['enable_audio'] is False
            assert item['resolution'] == '480p' and item['aspect_ratio'] == '16:9'
        else:
            assert item['resolution'] == f'{self.width}x{self.height}'
        persist(self.folder, 'reserved', turn=self.turn['id'], price_version=self.route.price_version,
                units=self.amount, profile=item, version=self.route.ref.version)

    def enqueue_order(self):
        director = self.tools()
        self.jid = director.call('run_generation',self.generate)['job_id']
        assert director.background_job == self.jid
        assert director.call('run_generation',self.generate)['job_id'] == self.jid
        assert self.tools().call('run_generation',self.generate)['job_id'] == self.jid
        assert self.inspect() == ('queued',0,self.limit-self.amount,self.amount)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(self.jid,))
            payload = db.decode(cur.fetchone()['payload'])
        assert payload['_direct_order'] == 'direct.' + self.aid and payload['shot_ids'] == [self.target]
        persist(self.folder,'order',approval=self.aid,job=self.jid,quote=payload['quote_digest'])
        turns.finish(self.conv,self.turn)

    def wire(self):
        fields = dict(model=self.route.upstream_id)
        if self.route_id == 'openai-image':
            return dict(**fields, prompt=PROMPT, size='1024x1024', n=1, quality='low', output_format='png')
        if self.route_id == 'ark-image':
            return dict(**fields, prompt=PROMPT, size='2048x2048', watermark=False, response_format='url')
        if self.route_id == 'ark-video':
            return dict(**fields, content=[dict(type='text', text=PROMPT)], duration=4,
                        ratio='16:9', resolution='480p', generate_audio=False)
        return dict(**fields, input=dict(prompt=PROMPT), parameters=dict(reference_task_type='auto',
                    resolution='480P',ratio='16:9',duration=2,audio=False,output_format='mp4',watermark=False))

    def dispatch(self):
        send = HTTPS.send

        async def controlled(client, route, request):
            assert route == self.route and time.monotonic() < self.deadline
            post = request.method == 'POST'
            if post:
                assert not self.sent and json.loads(request.body) == self.wire()
                path = {'ark-video':'/contents/generations/tasks',
                        'happywan':'/services/aigc/video-generation/video-synthesis'}.get(self.route_id)
                assert request.path == (path or '/images/generations')
                persist(self.folder, 'submitted', job=self.jid, digest=hashlib.sha256(request.body).hexdigest())
                self.sent = 1
            else:
                assert self.seconds and request.method == 'GET' and self.task and self.polls < 100
                path = '/tasks/' if self.route_id == 'happywan' else '/contents/generations/tasks/'
                assert request.path == path + self.task
                self.polls += 1
            answer = await send(client, route, request)
            if post and answer.status == 200 and self.seconds:
                try:
                    body = json.loads(answer.body)
                    task = body['output']['task_id'] if self.route_id == 'happywan' else body['id']
                    if type(task) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', task):
                        self.task = task
                except (KeyError, TypeError, ValueError, RecursionError):
                    pass  # The actual adapter owns malformed and conflicting receipt handling.
            persist(self.folder, 'http-' + str(self.polls), status=answer.status, original_task=self.task,
                    elapsed_ms=round(1000*(time.monotonic()-self.start)))
            return answer

        with patch.object(HTTPS, 'send', controlled):
            for _ in range(740):
                assert time.monotonic() < self.deadline
                result = self.inspect()
                if result[0] in ('completed','failed','cancelled'):
                    assert result == ('completed',1,self.limit-self.amount,0)
                    return
                job = media.claim('generation' if self.seconds else 'image_generation')
                if not job:
                    time.sleep(1)
                    continue
                assert job['id'] == self.jid and media.is_direct(job)
                asyncio.run(direct_dispatch.execute(job, self.runtime))
                with db.tx() as cur:
                    cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2',(self.jid,))
                    attempt, = cur.fetchall()
                assert self.sent and attempt['state'] in ('accepted','completed')
                assert (attempt['task_id'] or None) == self.task
        raise TimeoutError('isolated order budget exhausted')

    def verify(self):
        with db.tx() as cur:
            cur.execute('SELECT state,settled_units,released_units FROM credit_order_items WHERE owner_id=%s LIMIT 2',
                        (self.uid,))
            item, = cur.fetchall()
            assert item == dict(state='settled',settled_units=self.amount,released_units=0)
            cur.execute('SELECT kind,units FROM credit_transactions WHERE owner_id=%s ORDER BY id LIMIT 4',(self.uid,))
            entries = list(cur.fetchall())
            assert [(e['kind'],e['units']) for e in entries] == [
                ('grant',self.limit), ('freeze',self.amount), ('settle',self.amount)]
            cur.execute('SELECT cost_pending,delivery_digest,diagnostics FROM direct_execution_bindings '
                        'WHERE job_id=%s LIMIT 2',(self.jid,))
            link, = cur.fetchall()
            assert link['cost_pending'] == 1 and link['delivery_digest']
            observation = db.decode(link['diagnostics'])['provider_reported']['succeeded']
            assert observation['source'] == ('query' if self.seconds else 'submit') and observation['fields']
            cur.execute('SELECT id,object_ref,media_type FROM assets WHERE conversation_id=%s LIMIT 2',(self.cid,))
            asset, = cur.fetchall()
            ref = db.decode(asset['object_ref'])
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(self.cid,))
            manifest = db.decode(cur.fetchone()['workspace'])
        path = self.root / 'artifact'
        self.store.get(ref,path)
        assert digest(path) == ref
        self.store.get(manifest['runs/run/run_state.json'], self.root/'final.json')
        saved = run_state.read(self.root/'final.json')
        target = saved['video_shots' if self.seconds else 'design_image_stage'][0]
        take = target['takes'][target['active_take_index']]
        assert target['status'] == 'completed' and take['asset_id'] == asset['id']
        assert take['media_job_id'] == self.jid and take['sha256'] == ref['sha256']
        stream, = json.loads(subprocess.check_output([
            'ffprobe','-v','error','-protocol_whitelist','file','-count_frames','-show_entries',
            'stream=width,height,codec_name,nb_read_frames,duration,avg_frame_rate','-of','json',str(path)],
            timeout=15,stderr=subprocess.DEVNULL,env={'PATH':os.defpath}))['streams']
        assert (stream['codec_name'],stream['width'],stream['height']) == (self.codec,self.width,self.height)
        if self.seconds:
            assert stream['avg_frame_rate'] == '24/1' and int(stream['nb_read_frames']) == self.seconds*24+1
            assert abs(float(stream['duration'])-self.seconds-1/24) < 1e-6
        persist(self.folder,'verified',stream=stream,artifact=ref,provider=observation,entries=entries,
                cost_pending=True,polls=self.polls,posts=self.sent,elapsed_ms=round(1000*(time.monotonic()-self.start)))
        self.verified = True
        return ref['size']

    def dedicated(self):
        self.cli.assert_not_called()
        assert self.sent == 1 and bool(self.polls) == bool(self.seconds)
        return dict(submit_count=self.sent,request_sent=self.polls+self.sent)

    def unique(self):
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 2',(self.cid,))
            job, = cur.fetchall()
            assert job['id'] == self.jid
            cur.execute('SELECT id FROM credit_orders WHERE owner_id=%s LIMIT 2',(self.uid,))
            order, = cur.fetchall()
        assert self.verified and order['id']
        return dict(result_count=1,submit_count=self.sent)

    def identity(self):
        with db.tx() as cur:
            cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2',(self.jid,))
            attempt, = cur.fetchall()
            assert attempt['state'] == 'completed' and (attempt['task_id'] or None) == self.task
        assert self.inspect() == ('completed',1,self.limit-self.amount,0)
        return dict(matched_count=1)


def run(name):
    source, folder, limit = authorize(name)
    order = Order()
    order.route_id, order.folder, order.limit = name, folder, limit
    sample, order.codec, order.width, order.height, order.seconds = CASES[name]
    order.start = time.monotonic()
    order.deadline = order.start + 600
    order.uid, order.cid, order.ident = db.ident(), db.ident(), secrets.token_hex(12)
    execution = db.ident()
    order.prefix = os.environ['XIAOBAI_BOS_PREFIX'] + '/probes/' + order.ident
    persist(folder,'intent',sample=sample,maximum_units=limit,route=name,execution=execution)
    selector = 'managed_' + name.replace('-','_')
    summary = lambda _: dict(result_category='verified',result_count=1)
    with DirectToolEvidence(selector,{'execution_id':execution,'conversation_id':order.cid}) as trace:
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,XIAOBAI_BOS_PREFIX=order.prefix))
            try:
                trace.call('run_generation.preview',lambda:order.prepare(stack,source),summary)
                trace.call('request_approval',order.approve,summary)
                trace.call('run_generation',order.enqueue_order,summary)
                trace.call('direct_dispatch.execute',order.dispatch,
                    lambda _:dict(result_category='completed',submit_count=order.sent,request_sent=order.polls+order.sent))
                trace.call('boss.readback',order.verify,lambda n:dict(result_category='verified',actual_bytes=n))
                trace.assertion('dedicated_tools_first',order.dedicated)
                trace.assertion('no_duplicate_side_effects',order.unique)
                trace.assertion('original_identity_preserved',order.identity)
            finally:
                failed = sys.exc_info()[0] is not None
                if not order.doCleanups() and not failed:
                    raise RuntimeError('isolated cleanup incomplete')
        assert order.removed == 4
        persist(folder,'cleaned',objects=order.removed)


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in CASES:
        raise SystemExit('Choose one installed direct route')
    try:
        run(sys.argv[1])
    except Exception as exc:
        frames = [(Path(f.filename).name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-6:]]
        print('Direct order stopped',type(exc).__name__,frames,file=sys.stderr)
        raise SystemExit(1) from None
