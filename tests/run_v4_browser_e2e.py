"""Real login/API/SQL/Redis/nginx/Chromium/CLI; controlled director and owned files.

All records, processes and object bytes belong to this disposable test. This
is not evidence of live model decisions, cloud BOSS or paid generation.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import sys
import time

from run_ultimate_100k import ROOT, atomic, port, request, server_process, until
from check_catalog_selection import CatalogSelection
from check_v4_preview_tools import PreviewTools
from check_v4_script_tools import ScriptTools
from distributed_lab import owned_files
from shared import accounts, db, library_paths, materials, script_confirmation, turns
from shared.objects import ObjectStore
from shared.catalog_selection import require_tokens
from shared.lease import heartbeat
from scripts.real_machine_hooks import DirectToolEvidence


def seed_replacement(fixture):
    pack = 'char_replacement'
    CatalogSelection.material(fixture, (fixture.cid, fixture.uid, fixture.tid, fixture.lease), pack)
    folder = fixture.templates / 'characters' / pack
    folder.mkdir()
    manifest = json.loads((fixture.art.parent / 'manifest.json').read_text())
    manifest.update(pack_id=pack, canonical_name='替换角色')
    (folder / 'manifest.json').write_text(json.dumps(manifest))
    image = fixture.style_art.read_bytes()
    assert image != fixture.art.read_bytes()
    (folder / 'art.png').write_bytes(image)
    return image


def publish_materials(fixture):
    for slug in ('char_test', 'char_replacement', 'platform', 'shared_assets'):
        shared = slug in ('platform', 'shared_assets')
        kind = 'shared' if shared else 'character'
        folder = fixture.templates / slug if shared else fixture.templates / 'characters' / slug
        archive = fixture.folder / (slug + '.zip')
        descriptor = materials.package_folder(folder, archive, kind=kind, slug=slug)
        ref = fixture.store.put(archive)
        descriptor['package_ref'] = ref
        with db.tx() as cur:
            if shared:
                cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,"
                            "metadata,package_ref,file_index,file_count,size_bytes,revision) "
                            "VALUES(%s,'shared',%s,%s,%s,'','[]','ready',%s,%s,'[]',0,0,1)",
                            (db.ident(), slug, slug, descriptor['title'], db.encode(descriptor['metadata']), db.encode(ref)))
                cur.execute("INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) "
                            "VALUES(%s,%s,1)", (fixture.cid, cur.lastrowid))
            cur.execute("SELECT m.id FROM material_items m JOIN conversation_material_refs r ON m.id=r.item_id "
                        "WHERE r.conversation_id=%s AND r.item_version=1 AND m.kind=%s AND m.slug=%s "
                        "AND m.is_deleted=0 AND r.is_deleted=0 LIMIT 2", (fixture.cid, kind, slug))
            item, = cur.fetchall()
            cur.execute("UPDATE material_items SET package_ref=%s,file_index=%s,file_count=%s,size_bytes=%s "
                        "WHERE id=%s", (db.encode(ref), db.encode(descriptor['file_index']),
                                       descriptor['file_count'], descriptor['size_bytes'], item['id']))
            cur.execute("INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,"
                        "content_sha256) VALUES(%s,1,1,%s,%s)", (item['id'], db.encode(descriptor), ref['sha256']))


def verify_traffic(work):
    # Inspect the original child logs after the final access check and API shutdown.
    unexpected = []
    rejected = []
    views = replies = deletions = 0
    digests = {}
    for name in ('api.log', 'nginx/error.log', 'nginx.log', 'browser.log', 'redis.log'):
        path = work / name
        with path.open('rb') as stream:
            data = stream.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise AssertionError('Child log exceeds inspection bound')
        digests[name] = hashlib.sha256(data).hexdigest()
        for line in data.decode().splitlines():
            if any(word in line for word in ('Traceback (most recent call last)', 'ERROR:', '[error]', '[crit]')):
                unexpected.append(name)
            if name != 'api.log' or not line.startswith('{'):
                continue
            item = json.loads(line)
            if item.get('error_type') or item.get('error_code') or item.get('event', '').endswith(('.failed', '.error')):
                unexpected.append(name)
            if item.get('event') != 'http.server.end':
                continue
            route, status = item.get('route'), item['status']
            if status >= 400:
                if route != '/api/conversations/{cid}/interactions/{gate_id}/media/{option_id}/{index}' or item['method'] != 'GET':
                    unexpected.append(name)
                rejected.append(status)
            if route == '/api/conversations/{cid}' and item['method'] == 'DELETE' and status == 200:
                deletions += 1
            if route == '/api/conversations/{cid}/runs/{rid}/view' and status == 200:
                views += 1
            if route == '/api/conversations/{cid}/interactions/{gate_id}/responses' and status == 202:
                replies += 1
    assert not unexpected, ('Unexpected child errors', len(unexpected))
    assert deletions == 1, deletions
    assert rejected == [409, 404] and views > 0 and replies == 5, (rejected, views, replies)
    atomic(work/'traffic.json', {'sha256': digests, 'rejections': rejected, 'deletions': deletions, 'views': views, 'responses': replies})
    return {'result_count': views, 'submit_count': replies}


def exercise(work, evidence):
    for directory in ('tmp',):
        (work/directory).mkdir(mode=0o700)
    report = {'status':'running', 'scope':__doc__, 'steps':[]}
    atomic(work / 'report.json', report)
    print(json.dumps({'event':'v4.browser.start','output':str(work)}), flush=True)
    processes = []; fixture = None; database = False
    previous = dict(os.environ)
    try:
        PreviewTools.setUpClass(); database = True
        fixture = PreviewTools(); fixture.prepare_preview()
        ScriptTools.seed(fixture)
        replacement = seed_replacement(fixture)
        environment = {key:value for key,value in os.environ.items()
                       if key in {'PATH','LANG','LC_ALL','TZ','CHROME_PATH','NODE_PATH'} or key.startswith('XIAOBAI_DB_')}
        redis_port, api_port, ingress_port = port(), port(), port()
        environment.update(PYTHONPATH=str(ROOT), XIAOBAI_DATA=str(work), XIAOBAI_LIBRARY_SYNC_ENABLED='0',
            XIAOBAI_REDIS_URL=f'redis://127.0.0.1:{redis_port}/0', XIAOBAI_REDIS_PREFIX='v4-browser:'+work.name+':',
            XIAOBAI_SECURE_COOKIE='0', XIAOBAI_COOKIE_PATH='/',
            XIAOBAI_SANDBOX_MODEL_DEEPSEEK='controlled', XIAOBAI_SANDBOX_HARNESSES='deepseek',
            V4_BROWSER_WORK=str(work), XIAOBAI_TEST_OBJECT_ROOT=str(work))
        environment.setdefault('NODE_PATH', str(ROOT / '.data/browser-test/node_modules'))
        environment.setdefault('CHROME_PATH', '/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')
        os.environ.update(environment)
        # Only the API child is a service. The fixture writer and its preview
        # subprocess share an isolated file tree with tests.owned_api.
        environment['XIAOBAI_SERVICE'] = 'api'
        for key in list(os.environ):
            if key.startswith('XIAOBAI_BOS_'): del os.environ[key]
        remote = ObjectStore()
        # Transfer only this fixture's immutable objects, preserving their keys.
        for path in fixture.store.local.glob('**/*'):
            if path.is_file(): remote.put(path)
        fixture.store = remote
        publish_materials(fixture)
        password, salt = secrets.token_hex(16), secrets.token_bytes(16)
        username = 'browser-' + fixture.uid
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s,password_hash=%s WHERE id=%s',
                        (username, salt.hex()+':'+accounts.password_hash(password,salt), fixture.uid))
        processes.append(server_process(['redis-server','--bind','127.0.0.1','--port',str(redis_port),
            '--save','','--appendonly','no','--maxmemory','64mb','--maxmemory-policy','noeviction'], environment, work/'redis.log'))
        redis_process = processes[-1]
        import redis
        cache = redis.Redis.from_url(environment['XIAOBAI_REDIS_URL'], socket_timeout=1, socket_connect_timeout=1)
        def redis_ready():
            try: return redis_process.poll() is None and cache.ping() and cache.info('server')['process_id'] == redis_process.pid
            except redis.RedisError: return False
        try:
            until(redis_ready, 10, 'owned Redis startup')
        finally:
            cache.close()
        # Creating a card publishes its event, so the owned Redis must already
        # be ready; setup must not manufacture a dependency failure.
        def card_result(card):
            return {'result_category': card['gate_type'], 'result_revision': card['revision']}

        first = evidence.call('ask_user', lambda: fixture.create_preview_card('char:char_test', allow_refresh=True,
                                                               allow_custom=True, allow_upload=True), card_result)
        # The seed turn is fixture setup, not a queue claim. Every subsequent
        # continuation is claimed and finished through the production protocol.
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (fixture.tid,))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s', (fixture.cid,))
        processes.append(server_process([sys.executable,'-m','tests.owned_api','api.main:app','--host','127.0.0.1',
            '--port',str(api_port),'--no-access-log','--limit-concurrency','64'], environment, work/'api.log'))
        def ready():
            try: return json.loads(request(f'http://127.0.0.1:{api_port}','/healthz'))['status']=='ok'
            except (OSError, ValueError): return False
        until(ready, 20, 'API startup')
        nginx = work / 'nginx'; nginx.mkdir()
        config = nginx / 'nginx.conf'
        config.write_text(f'''user root;
worker_processes 1;
pid {nginx}/nginx.pid;
error_log {nginx}/error.log warn;
events {{ worker_connections 128; }}
http {{ include /etc/nginx/mime.types; access_log off;
 client_body_temp_path {nginx}/body;
 server {{ listen 127.0.0.1:{ingress_port}; root {ROOT}/frontend; index index.html;
  client_max_body_size 8m;
  location /api/ {{ proxy_pass http://127.0.0.1:{api_port}; proxy_set_header Host $http_host; proxy_buffering off; proxy_read_timeout 60s; }}
  location / {{ try_files $uri $uri/ =404; }}
 }}
}}
''')
        processes.append(server_process(['nginx','-p',str(nginx),'-c',str(config),'-g','daemon off;'], environment, work/'nginx.log'))
        base = f'http://127.0.0.1:{ingress_port}'
        def static_ready():
            try: return b'<html' in request(base,'/')
            except OSError: return False
        until(static_ready, 10, 'Nginx startup')
        atomic(work/'fixture.json', {'base':base,'cid':fixture.cid,'username':username,'password':password,
                                    'first':first, 'image_hex':fixture.art.read_bytes().hex(),
                                    'replacement_hex':replacement.hex()})
        browser = server_process(['node',str(ROOT/'tests/check_v4_browser_e2e.cjs')], environment, work/'browser.log')
        processes.append(browser)
        for phase in ('refresh','select','custom','edit','confirm'):
            def submitted():
                if browser.poll() is not None: raise AssertionError('Browser exited: '+(work/'browser.log').read_text()[-3000:])
                return (work/('submitted-'+phase+'.json')).is_file()
            until(submitted, 45, 'browser '+phase)
            conversation, turn = until(turns.claim, 10, 'claim '+phase)
            assert conversation['id'] == fixture.cid and turn['source'] == 'interaction'
            with heartbeat('conversations', fixture.cid, conversation['lease']) as check_lease:
                atomic(work/('claimed-'+phase+'.json'), {'turn_id':turn['id']})
                until(lambda:(check_lease() is None and (work/('stream-'+phase+'.json')).exists()), 70, 'SSE subscription '+phase)
                payload = db.decode(turn['payload'])
                fixture.tid, fixture.lease = turn['id'], conversation['lease']
                with library_paths.bound(fixture.templates):
                    tool = fixture.tool('step-'+phase)
                    if phase == 'refresh':
                        # Refresh response increments revision before the new choices.
                        result = evidence.call('ask_user', lambda: fixture.create_preview_card(
                            'char:char_replacement', allow_refresh=True, allow_custom=True,
                            allow_upload=True, refresh_of=first['id'], expected_revision=2), card_result)
                    elif phase == 'select':
                        with db.tx() as cur:
                            db.fence(cur, fixture.cid, fixture.lease)
                            require_tokens(cur, fixture.cid, ['char:char_replacement'])
                        result = evidence.call('ask_user', lambda: tool.ask_user({
                            'gate_type': 'clarify_choice', 'title': '补充任意文件',
                            'options': [{'id': 'a', 'label': '按现有资料继续'}],
                            'allow_custom': True, 'allow_upload': True}), card_result)
                    elif phase == 'custom':
                        assert payload['attachments'][0]['name'].endswith('configuration.bin'), payload
                        result = evidence.call('ask_user', lambda: tool.ask_user({
                            'gate_type': 'script_confirm', 'title': '确认剧本', 'run_id': fixture.run}), card_result)
                    elif phase == 'edit':
                        result = evidence.call('interaction_edit', lambda: tool.interaction_edit(payload), card_result)
                        assert result['script_doc']['title'] == '雨后重逢'
                        with db.tx() as cur: assert not script_confirmation.read(cur,fixture.cid,fixture.run)['script_confirmed']
                    else:
                        with db.tx() as cur: assert script_confirmation.read(cur,fixture.cid,fixture.run)['script_confirmed']
                        result = {'confirmed':True}
                assert turns.finish(conversation,turn) == 'completed'
            report['steps'].append({'phase':phase,'turn_id':turn['id'],'status':'passed'})
            atomic(work/('finished-'+phase+'.json'), result)
        browser.wait(timeout=45)
        assert browser.returncode == 0, (work/'browser.log').read_text()[-4000:]
        with db.tx() as cur:
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status IN ('queued','running') LIMIT 1", (fixture.cid,))
            assert cur.fetchone() is None
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (fixture.cid,))
            assert cur.fetchone() is None, 'Browser confirmation unexpectedly generated media'
            cur.execute('SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0')
            assert cur.fetchone()['running_count'] == 0
            cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (fixture.cid,))
            submissions = len(cur.fetchall())
            assert submissions == 0
        report.update(status='checking', browser=json.loads((work/'browser-report.json').read_text()),
                      external_paid_submissions=submissions)
    except BaseException as error:
        report.update(status='failed', error_type=type(error).__name__, error=str(error)[-3000:])
        raise
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGTERM)
                try: process.wait(timeout=5)
                except __import__('subprocess').TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL); process.wait(timeout=5)
        if fixture: fixture.doCleanups()
        if database: PreviewTools.tearDownClass()
        os.environ.clear(); os.environ.update(previous)
        report['owned_processes_stopped'] = all(process.poll() is not None for process in processes)
        atomic(work/'report.json',report)
    def verify_identity():
        turns_seen = {row['turn_id'] for row in report['steps']}
        assert len(turns_seen) == 5
        with (work/'finished-refresh.json').open() as stream:
            refreshed = json.load(stream)
        assert refreshed['id'] == first['id'] and refreshed['revision'] == first['revision'] + 1
        return {'matched_count': len(turns_seen)}

    def verify_cleanup():
        assert report['owned_processes_stopped'] and report['external_paid_submissions'] == 0
        return {'resource_count': len(processes), 'submit_count': report['external_paid_submissions']}

    try:
        evidence.assertion('dedicated_tools_first', lambda: verify_traffic(work))
        evidence.assertion('original_identity_preserved', verify_identity)
        evidence.assertion('no_duplicate_side_effects', verify_cleanup)
    except BaseException as error:
        report.update(status='failed', error_type=type(error).__name__)
        raise
    else:
        report['status'] = 'passed'
    finally:
        atomic(work/'report.json', report)
    print(json.dumps({'event':'v4.browser.pass','steps':len(report['steps']),'output':str(work)}),flush=True)


def run():
    work = ROOT / '.data/v4/browser-e2e' / secrets.token_hex(12)
    with DirectToolEvidence('login_preview_refresh_upload_script_confirmation_owner_isolation',
                            {'execution_id': work.name}) as evidence:
        work.mkdir(parents=True, mode=0o700)
        with owned_files(work):
            exercise(work, evidence)


if __name__ == '__main__':
    run()
