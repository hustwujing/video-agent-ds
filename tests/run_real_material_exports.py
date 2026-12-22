"""No-mock deployed HTTP -> export worker -> object store -> verified ZIP download.

Creates one owned test account, reads existing library packages without changing
any material, and archives only its own terminal export records/account afterward.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time
import sys
import urllib.request
import urllib.error
import zipfile

from shared import db, material_exports as exports, telemetry
from material_export_acceptance import (Journal, ExportEvidence, call_once, cleanup, preflight, log_argument, read_private, write_new, owned_snapshot, http_deadline)
from shared.process import run as run_process
from shared.objects import ObjectStore, boss_public_origin
from shared.errors import OperationError
from shared.storage_budget import require_data_path
from shared.runtime_config import value
from run_real_user_chaos_matrix import Client


def export_base():
    # Both clients use the same ingress prefix so CookieJar enforces the deployed cookie path.
    from urllib.parse import urlsplit
    base = os.getenv('XIAOBAI_REAL_FRONTEND', 'http://127.0.0.1/updream-video-agent-ds').rstrip('/')
    parsed = urlsplit(base)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or (parsed.scheme == 'http' and parsed.hostname not in ('127.0.0.1', 'localhost', '::1'))):
        raise ValueError('Unsafe export acceptance origin')
    return base


def verify_bytes(stage, reference, count, sha256):
    expected = reference['size']
    if type(expected) is not int or expected < 0 or type(count) is not int or count < 0:
        raise ValueError(f'{stage}: invalid byte count')
    if count != expected:
        reason = 'short read' if count < expected else 'excess bytes'
        raise AssertionError(f'{stage}: {reason}, expected_bytes={expected} actual_bytes={count}')
    if sha256 != reference['sha256']:
        raise AssertionError(f'{stage}: SHA-256 mismatch at equal length, bytes={count}')


def verify_public_archive(url, remote):
    expected = remote['size']
    if type(expected) is not int or not 0 < expected <= value('LIBRARY_EXPORT_MAX_BYTES') + 512 * 1024**2:
        raise ValueError('BOSS full GET: invalid archive size before download')
    digest = hashlib.sha256()
    count = 0
    started = time.monotonic()
    phase, status, declared = 'headers', None, None
    headers_ms = first_block_ms = last_block_ms = None
    try:
        with http_deadline(1800), urllib.request.urlopen(url, timeout=60) as response:
            headers_ms = int((time.monotonic() - started) * 1000)
            status = response.status
            length = response.headers.get('Content-Length')
            if length and len(length) <= 20 and length.isascii() and length.isdigit():
                declared = int(length)
            if status != 200:
                raise AssertionError(f'BOSS full GET: unexpected HTTP {status}')
            phase = 'body'
            while block := response.read(min(1024**2, expected - count + 1)):
                last_block_ms = int((time.monotonic() - started) * 1000)
                if first_block_ms is None:
                    first_block_ms = last_block_ms
                count += len(block)
                if count > expected:
                    break  # One overflow sentinel, no unbounded reads.
                digest.update(block)
        phase = 'verify'
        verify_bytes('BOSS full GET', remote, count, digest.hexdigest())
    except Exception as error:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if isinstance(error, urllib.error.HTTPError):
            status = error.code
        error.add_note(json.dumps({
            'stage': 'public_archive_get', 'phase': phase, 'status': status,
            'declared_bytes': declared, 'expected_bytes': expected, 'received_bytes': count,
            'headers_ms': headers_ms, 'first_block_ms': first_block_ms, 'last_block_ms': last_block_ms,
            'elapsed_ms': elapsed_ms, 'average_bytes_per_second': count * 1000 // max(1, elapsed_ms),
        }, sort_keys=True))
        raise
    return count


def check_delivery(client,uid,key,probe):
    deadline=time.monotonic()+3900
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT state,verified,local_ref,boss_ref FROM material_export_transfers WHERE job_key=%s',(key,))
            transfer=cur.fetchone()
        if transfer['state']=='failed':raise AssertionError('Background delivery exhausted attempts')
        if transfer['state']=='done':break
        time.sleep(5)
    else:raise TimeoutError('BOSS handoff did not finish')
    assert transfer['verified']
    local=db.decode(transfer['local_ref']);remote=db.decode(transfer['boss_ref'])
    if (local.get('prefix') != 'material-exports/' + key or local.get('size') != remote.get('size')
            or local.get('sha256') != remote.get('sha256')):
        raise ValueError('Transfer identity changed before local removal probe')
    with telemetry.bind(injection_point=probe, job_id=key, reason='verified_transfer_host_copy_removed'):
        try:
            ObjectStore().verify_size(local)
        except OperationError as error:
            if error.failure.code != 'stored_file_missing':
                raise
        else:
            raise AssertionError('Host export object still exists after cleanup')
    assert exports.download(uid,key)==remote
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(client.cookies),NoRedirect())
    for method in ('GET','HEAD'):
        request=urllib.request.Request(client.export_base+'/api/library/exports/'+key+'/download',method=method)
        try:
            with http_deadline(30):opener.open(request,timeout=30)
        except urllib.error.HTTPError as response:
            assert response.code==302 and response.headers['Location'].startswith(boss_public_origin()+'/')
            assert response.headers['Cache-Control']=='private, no-store'
            target=response.headers['Location'];response.close()
            if method=='HEAD':
                with http_deadline(30),urllib.request.urlopen(urllib.request.Request(target,method='HEAD'),timeout=30) as head:
                    assert head.status==200 and int(head.headers['Content-Length'])==remote['size']
        else:raise AssertionError('Stable download entry did not redirect with 302')
    _,detail=client.call('GET','/api/library/exports/'+key)
    url=detail['download_url'];assert url.startswith(boss_public_origin()+'/')
    # A fresh unauthenticated client independently reads every BOSS byte. Never
    # forward the application session cookie or store signed URLs in reports.
    count = verify_public_archive(url, remote)
    return {'boss_full_sha256_verified':True,'host_copy_removed':True,'old_link_status':302,'head_redirect_verified':True,'new_link_direct':True,'bytes':count}


def browser_command(limit):
    if type(limit) is not int or not 0 < limit <= 2**40 + 512 * 1024**2:
        raise ValueError('Invalid browser file-size budget')
    code = ("import os,resource,sys; n=int(sys.argv[1]); "
            "resource.setrlimit(resource.RLIMIT_FSIZE,(n,n)); "
            "os.execvp('node',['node',sys.argv[2]])")
    return [sys.executable, '-c', code, str(limit), str(Path(__file__).with_name('real_material_exports_browser.cjs'))]


class ExportClient(Client):
    def call(self, method, path, value=None, *, expected=(200, 201, 202)):
        return call_once(self, method, path, value, expected=expected)


def _run(scope, output, journal, evidence):
    report={'scope':scope,'passed':False,'business_passed':False,'cleanup_complete':False,
            'fidelity':'end_to_end_no_mock','process_status':'needs_review',
            'resource_bounds':journal.state['resource_bounds']}
    client = ExportClient()
    client.export_base = export_base()
    username = journal.credentials['username']
    job_key=None;uid=None
    output.parent.mkdir(parents=True,exist_ok=True)
    def save():
        journal.state['report'] = report
        journal.save('report_snapshot')
    try:
        evidence.call('register_owned_export_account',
            lambda: client.call('POST','/api/register',journal.credentials),
            lambda result: {'result_category':'http_response','result_revision':result[0]})
        with db.tx() as cur:
            cur.execute('SELECT id FROM accounts WHERE username=%s AND is_deleted=0',(username,));uid=cur.fetchone()['id']
        report['owner_id']=uid
        journal.bind_owner(uid, client.cookies)
        # Single bounded query of current keys, choosing one per displayed kind
        # plus both foundational shared packages. Full export passes no IDs.
        selected=[]
        if scope=='selected':
            for kind in ('blueprint','character','squad','shared'):
                _,page=client.call('GET','/api/library/items?kind='+kind+'&page_size=2')
                if not page['items']:raise AssertionError('Live material kind missing: '+kind)
                selected.extend(row['id'] for row in page['items'][:2 if kind=='shared' else 1])
        body=journal.intent(scope, selected)
        _,submitted=evidence.call('submit_original_export', lambda:client.call('POST','/api/library/exports',body),
            lambda result:{'result_category':'http_response','result_revision':result[0]})
        job_key=submitted['id'];journal.accepted(job_key);report['job_id']=job_key;save()
        _,replay=evidence.call('replay_confirmed_export_request', lambda:client.call('POST','/api/library/exports',body),
            lambda result:{'result_category':'http_response','result_revision':result[0]})
        assert replay['id']==job_key
        evidence.phase('submission', 1)
        deadline=time.monotonic()+3900;states=[]
        while time.monotonic()<deadline:
            _,job=client.call('GET','/api/library/exports/'+job_key)
            if not states or states[-1]!=job['phase']:states.append(job['phase']);report['phases']=states;save()
            if job['status'] in {'completed','failed','cancelled'}:break
            time.sleep(5)
        else:raise TimeoutError('Live export did not become terminal before acceptance deadline')
        if job['status']!='completed':raise RuntimeError('Original export did not complete; original fixture retained')
        report.update(total=job['total'],processed=job['processed'],original_bytes=job['byte_count'],revision=job['revision']);save()
        initial=db.decode(exports.get(uid,job_key)['result_ref'])
        report['initial_download_storage']=initial.get('storage','host_s3')
        # CookieJar sends cookies only to their matching origin on redirects.
        request=urllib.request.Request(client.export_base+'/api/library/exports/'+job_key+'/download')
        archive_path=output.with_suffix('.zip');sha=hashlib.sha256();size=0;limit=report['resource_bounds']['archive_limit']
        started=time.monotonic()
        with http_deadline(1800),client.opener.open(request,timeout=60) as response,archive_path.open('xb') as file:
            while block:=response.read(1024**2):
                size+=len(block)
                if size>limit or time.monotonic()-started>1800:raise RuntimeError('Acceptance download budget exceeded')
                sha.update(block);file.write(block)
        # Compare delivered bytes to the task's committed immutable object hash.
        owned=exports.get(uid,job_key);ref=db.decode(owned['result_ref'])
        verify_bytes('Initial archive GET', ref, size, sha.hexdigest())
        expected_count=owned['total'];expected_kinds=set();seen=set();entries=[]
        with zipfile.ZipFile(archive_path) as archive:
            assert len(archive.infolist())==expected_count+1
            with archive.open('manifest.jsonl') as manifest:
                heading=json.loads(manifest.readline(16384));assert heading['revision']==owned['revision'] and heading['total']==expected_count
                while True:
                    line=manifest.readline(16385)
                    if not line:break
                    if len(line)>16384 or len(entries)>=100000:raise RuntimeError('Manifest exceeds verification bounds')
                    entry=json.loads(line);assert entry['id'] not in seen;seen.add(entry['id']);entries.append(entry);expected_kinds.add(entry['kind'])
            assert len(entries)==expected_count
            if scope=='selected':assert seen==set(selected)
            # Independent batch lookups validate each claimed item/version/ref;
            # no use of the export builder's snapshot or archive-name functions.
            for first in range(0,len(entries),64):
                batch=entries[first:first+64]
                with db.tx() as cur:
                    cur.execute('SELECT id,item_key FROM material_items WHERE item_key IN ('+','.join(['%s']*len(batch))+')',[entry['id'] for entry in batch])
                    ids={row['item_key']:row['id'] for row in cur.fetchall()};assert len(ids)==len(batch)
                    cur.execute('SELECT item_id,item_version,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+','.join(['(%s,%s)']*len(batch))+')',
                                [part for entry in batch for part in (ids[entry['id']],entry['version'])])
                    versions={(row['item_id'],row['item_version']):db.decode(row['descriptor']) for row in cur.fetchall()}
                for entry in batch:
                    original=versions[(ids[entry['id']],entry['version'])]['package_ref'];assert original['size']==entry['size'] and original['sha256']==entry['sha256']
                    digest=hashlib.sha256();length=0
                    with archive.open(entry['path']) as member:
                        while block:=member.read(1024**2):
                            length+=len(block)
                            if length>original['size']:raise ValueError('Archive member exceeds original immutable size')
                            digest.update(block)
                    verify_bytes('Archive member', original, length, digest.hexdigest())
                if first+64<len(entries):time.sleep(value('LIBRARY_EXPORT_BATCH_PAUSE_MS')/1000)
            assert expected_kinds=={'blueprint','character','squad','shared'}
        _,history=client.call('GET','/api/library/exports?page_size=1');assert history['items'][0]['id']==job_key and history['items'][0]['status']=='completed'
        report.update(archive_size=size,archive_sha256=sha.hexdigest(),verified_packages=len(entries),kinds=sorted(expected_kinds),idempotency=True,history_restored=True)
        archive_path.unlink();report['download_scratch_removed']=True
        report['delivery']=evidence.call('verify_original_boss_delivery', lambda:check_delivery(client,uid,job_key,'original_host_copy_removed'),
            lambda result:{'result_category':'immutable_bytes_verified','actual_bytes':result['bytes']});save()
        if scope=='selected':
            # Exercise the public static deployment and actual browser actions,
            # using only this owned account's short-lived session.
            environment={**os.environ,'EXPORT_TEST_PRIVATE_DIR':str(journal.directory),
                'EXPORT_TEST_MAX_BYTES':str(limit), 'XIAOBAI_REAL_FRONTEND':client.export_base,
                'EXPORT_TEST_JOB':job_key,'EXPORT_TEST_SCREENSHOT':str(output.with_suffix('.png'))}
            result=evidence.call('browser_original_export_and_download',
                lambda:run_process(browser_command(limit),
                    env=environment,timeout=300,output_limit=256*1024,on_stderr=lambda _:None),
                lambda result:{'result_category':'browser_exit','result_revision':max(0,result.returncode),
                               'result_count':int(result.returncode==0)})
            # Persist bounded raw browser streams privately; never expose credentials or signed URLs.
            for name,content in [('browser.stdout',result.stdout),('browser.stderr',result.stderr)]:
                if len(content)>256*1024:raise ValueError('Browser output exceeds bound')
                with (journal.directory/name).open('xb') as stream:stream.write(content)
            if result.returncode:raise RuntimeError('Live browser acceptance failed; original private streams retained')
            browser=json.loads(result.stdout);browser_key=journal.browser_receipt()
            if browser['job_id']!=browser_key:raise ValueError('Browser stdout differs from original durable receipt')
            browser_job=exports.get(uid,browser_key)
            browser_ref=db.decode(browser_job['result_ref'])
            verify_bytes('Browser download', browser_ref, browser['size'], browser['sha256'])
            report['live_browser']=browser
            report['browser_delivery']=evidence.call('verify_browser_boss_delivery',
                lambda:check_delivery(client,uid,browser_key,'browser_host_copy_removed'),
                lambda result:{'result_category':'immutable_bytes_verified','actual_bytes':result['bytes']})
        def assert_identity():
            with db.tx() as cur: jobs=owned_snapshot(journal,cur)
            return {'matched_count':len(jobs),'expected_count':2 if scope=='selected' else 1}
        evidence.assertion('original_identity_preserved',assert_identity)
        evidence.assertion('no_duplicate_side_effects',assert_identity)
        def assert_route():
            names=[call['name'] for call in evidence.calls]
            required={'register_owned_export_account','submit_original_export','replay_confirmed_export_request','verify_original_boss_delivery'}
            assert required<=set(names)
            assert names.count('submit_original_export')==1
            assert names.count('replay_confirmed_export_request')==1
            return {'matched_count':len(required),'submit_count':1}
        evidence.assertion('dedicated_tools_first',assert_route)
        evidence.phase('delivery', len(journal.state['requests']))
        report['business_passed']=True
        save()
        evidence.preserve_business_logs()
        journal.state['business_passed']=True
    finally:
        original_error=sys.exc_info()[1]
        secondary_error=None
        try:
            cleaned=evidence.call('cleanup_original_export_fixture', lambda:evidence.cleanup_fixture(client),
                lambda result:{'result_category':result['status'],'result_count':int(result['cleanup_complete'])})
            report['cleanup']=cleaned;report['cleanup_complete']=cleaned['cleanup_complete']
            report['passed']=report['business_passed'] and report['cleanup_complete']
            if report['passed']:
                evidence.phase('cleanup', cleaned['job_count'])
                if evidence.worker_refs and evidence.revocation:
                    report['process_status']='awaiting_independent_review'
        except Exception as error:
            secondary_error=error
        try:
            save()
            write_new(output,report)
        except Exception as error:
            secondary_error=secondary_error or error
        if secondary_error is not None and original_error is None:
            raise secondary_error
        if original_error is None and report['business_passed'] and not report['cleanup_complete']:
            raise RuntimeError('Original export fixture cleanup incomplete; retained for review')
    print(json.dumps({'case':'live_material_export_'+scope,'passed':report['passed'],'verified_packages':report.get('verified_packages'),'archive_bytes':report.get('archive_size')}))


def run(scope, output, logs):
    os.umask(0o077)
    output=Path(output).absolute()
    require_data_path(output.parent)
    output.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    bounds=preflight(scope,output)
    journal=Journal(output,scope);journal.state['resource_bounds']=bounds
    with ExportEvidence('live_material_export_'+scope,journal,logs) as evidence:
        _run(scope,output,journal,evidence)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--scope',choices=['all','selected'],required=True);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--process-log',action='append',type=log_argument,default=[]);args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_MATERIAL_EXPORT')!='1':raise SystemExit('Set XIAOBAI_RUN_REAL_MATERIAL_EXPORT=1 for owned live export acceptance')
    run(args.scope,args.output,args.process_log)
