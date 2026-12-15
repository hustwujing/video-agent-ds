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
import urllib.request
import urllib.error
import zipfile

from shared import db, material_exports as exports
from shared.process import run as run_process
from shared.objects import ObjectStore, boss_public_origin
from shared.errors import OperationError
from run_real_user_chaos_matrix import Client, BASE


def check_delivery(client,uid,key):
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
    try:ObjectStore().verify_size(local)
    except OperationError as error:assert error.failure.code=='stored_file_missing'
    else:raise AssertionError('Host export object still exists after cleanup')
    assert exports.download(uid,key)==remote
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(client.cookies),NoRedirect())
    for method in ('GET','HEAD'):
        request=urllib.request.Request(BASE+'/api/library/exports/'+key+'/download',method=method)
        try:opener.open(request,timeout=30)
        except urllib.error.HTTPError as response:
            assert response.code==302 and response.headers['Location'].startswith(boss_public_origin()+'/')
            assert response.headers['Cache-Control']=='private, no-store'
            target=response.headers['Location'];response.close()
            if method=='HEAD':
                with urllib.request.urlopen(urllib.request.Request(target,method='HEAD'),timeout=30) as head:
                    assert head.status==200 and int(head.headers['Content-Length'])==remote['size']
        else:raise AssertionError('Stable download entry did not redirect with 302')
    _,detail=client.call('GET','/api/library/exports/'+key)
    url=detail['download_url'];assert url.startswith(boss_public_origin()+'/')
    # A fresh unauthenticated client independently reads every BOSS byte. Never
    # forward the application session cookie or store signed URLs in reports.
    digest=hashlib.sha256();count=0;started=time.monotonic()
    with urllib.request.urlopen(url,timeout=60) as response:
        while block:=response.read(1024**2):
            count+=len(block);digest.update(block)
            if count>remote['size'] or time.monotonic()-started>1800:raise RuntimeError('BOSS acceptance exceeds bound')
    assert count==remote['size'] and digest.hexdigest()==remote['sha256']
    return {'boss_full_sha256_verified':True,'host_copy_removed':True,'old_link_status':302,'head_redirect_verified':True,'new_link_direct':True,'bytes':count}


def run(scope, output):
    report={'scope':scope,'passed':False,'fidelity':'end_to_end_no_mock'}
    client=Client();username='real-export-'+db.ident()[:12]
    key=db.ident();job_key=None;uid=None
    output.parent.mkdir(parents=True,exist_ok=True)
    def save():output.write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str)+'\n')
    try:
        client.call('POST','/api/register',{'username':username,'password':db.ident()})
        with db.tx() as cur:
            cur.execute('SELECT id FROM accounts WHERE username=%s AND is_deleted=0',(username,));uid=cur.fetchone()['id']
        report['owner_id']=uid
        # Single bounded query of current keys, choosing one per displayed kind
        # plus both foundational shared packages. Full export passes no IDs.
        selected=[]
        if scope=='selected':
            for kind in ('blueprint','character','squad','shared'):
                _,page=client.call('GET','/api/library/items?kind='+kind+'&page_size=2')
                if not page['items']:raise AssertionError('Live material kind missing: '+kind)
                selected.extend(row['id'] for row in page['items'][:2 if kind=='shared' else 1])
        body={'request_id':key,'scope':scope,'item_ids':selected}
        _,submitted=client.call('POST','/api/library/exports',body);job_key=submitted['id'];report['job_id']=job_key;save()
        _,replay=client.call('POST','/api/library/exports',body);assert replay['id']==job_key
        deadline=time.monotonic()+3900;states=[]
        while time.monotonic()<deadline:
            _,job=client.call('GET','/api/library/exports/'+job_key)
            if not states or states[-1]!=job['phase']:states.append(job['phase']);report['phases']=states;save()
            if job['status'] in {'completed','failed','cancelled'}:break
            time.sleep(5)
        else:raise TimeoutError('Live export did not become terminal before acceptance deadline')
        assert job['status']=='completed',job
        report.update(total=job['total'],processed=job['processed'],original_bytes=job['byte_count'],revision=job['revision']);save()
        initial=db.decode(exports.get(uid,job_key)['result_ref'])
        report['initial_download_storage']=initial.get('storage','host_s3')
        # CookieJar sends cookies only to their matching origin on redirects.
        request=urllib.request.Request(BASE+'/api/library/exports/'+job_key+'/download')
        archive_path=output.with_suffix('.zip');sha=hashlib.sha256();size=0;limit=int(os.getenv('XIAOBAI_LIBRARY_EXPORT_MAX_BYTES',str(20*1024**3)))+512*1024**2
        started=time.monotonic()
        with client.opener.open(request,timeout=60) as response,archive_path.open('wb') as file:
            while block:=response.read(1024**2):
                size+=len(block)
                if size>limit or time.monotonic()-started>1800:raise RuntimeError('Acceptance download budget exceeded')
                sha.update(block);file.write(block)
        # Compare delivered bytes to the task's committed immutable object hash.
        owned=exports.get(uid,job_key);ref=db.decode(owned['result_ref']);assert ref['size']==size and ref['sha256']==sha.hexdigest()
        expected_count=owned['total'];expected_kinds=set();seen=set();entries=[]
        with zipfile.ZipFile(archive_path) as archive:
            assert len(archive.infolist())==expected_count+1
            with archive.open('manifest.jsonl') as manifest:
                heading=json.loads(manifest.readline(16384));assert heading['revision']==owned['revision'] and heading['total']==expected_count
                for line in manifest:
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
                        while block:=member.read(1024**2):digest.update(block);length+=len(block)
                    assert digest.hexdigest()==original['sha256'] and length==original['size']
            assert expected_kinds=={'blueprint','character','squad','shared'}
        _,history=client.call('GET','/api/library/exports?page_size=1');assert history['items'][0]['id']==job_key and history['items'][0]['status']=='completed'
        report.update(archive_size=size,archive_sha256=sha.hexdigest(),verified_packages=len(entries),kinds=sorted(expected_kinds),idempotency=True,history_restored=True)
        archive_path.unlink();report['download_scratch_removed']=True
        report['delivery']=check_delivery(client,uid,job_key);save()
        if scope=='selected':
            # Exercise the public static deployment and actual browser actions,
            # using only this owned account's short-lived session.
            environment={**os.environ,'EXPORT_TEST_COOKIES':json.dumps([
                {'name':cookie.name,'value':cookie.value} for cookie in client.cookies]),
                'EXPORT_TEST_JOB':job_key,'EXPORT_TEST_SCREENSHOT':str(output.with_suffix('.png'))}
            result=run_process(['node',str(Path(__file__).with_name('real_material_exports_browser.cjs'))],
                               env=environment,timeout=300,output_limit=256*1024,on_stderr=lambda _:None)
            if result.returncode:raise RuntimeError('Live browser acceptance failed: '+result.stderr.decode(errors='replace')[-2000:])
            browser=json.loads(result.stdout);browser_job=exports.get(uid,browser['job_id'])
            browser_ref=db.decode(browser_job['result_ref'])
            assert browser_ref['size']==browser['size'] and browser_ref['sha256']==browser['sha256']
            report['live_browser']=browser
            report['browser_delivery']=check_delivery(client,uid,browser['job_id'])
        report['passed']=True
    finally:
        if uid:
            with db.tx() as cur:
                cur.execute("SELECT id,status FROM material_export_jobs WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 3",(uid,));jobs=cur.fetchall()
                if all(row['status'] in {'completed','failed','cancelled'} for row in jobs):
                    cur.execute('UPDATE material_export_jobs SET is_deleted=1 WHERE owner_id=%s AND is_deleted=0',(uid,))
                    cur.execute('UPDATE login_sessions SET is_deleted=1 WHERE owner_id=%s AND is_deleted=0',(uid,))
                    cur.execute('UPDATE accounts SET is_deleted=1 WHERE id=%s AND username=%s',(uid,username))
                    report['owned_fixture_archived']=True
                else:report['owned_fixture_archived']=False
        save()
    print(json.dumps({'case':'live_material_export_'+scope,'passed':report['passed'],'verified_packages':report.get('verified_packages'),'archive_bytes':report.get('archive_size')}))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--scope',choices=['all','selected'],required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_MATERIAL_EXPORT')!='1':raise SystemExit('Set XIAOBAI_RUN_REAL_MATERIAL_EXPORT=1 for owned live export acceptance')
    run(args.scope,args.output)
