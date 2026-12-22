"""Real HTTP, export worker, BOSS and verified ZIP download.

All-library runs use a new generated library unless explicitly targeting the deployment.
Selected runs exercise the deployed library. Neither changes deployed materials.
"""
import argparse
from contextlib import nullcontext
import hashlib
import json
import os
import re
from pathlib import Path
import time
import sys
import urllib.request
import urllib.error
from urllib.parse import parse_qsl, urlsplit
import zipfile

from shared import db, material_exports as exports
from material_export_acceptance import (Journal, ExportEvidence, call_once, cleanup, preflight, log_argument, read_private, write_new, owned_snapshot, http_deadline)
from shared.process import run as run_process
from shared.material_export_delivery import private_export
from shared.objects import ObjectStore, boss_public_origin
from shared.storage_budget import require_data_path
from shared.runtime_config import value
from run_real_user_chaos_matrix import Client


def export_base():
    # Both clients use the same ingress prefix so CookieJar enforces the deployed cookie path.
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_location(location, key, ref):
    """Check the exact authority, bucket and immutable key before leaving the API."""
    bucket = os.getenv('XIAOBAI_BOS_BUCKET')
    if not bucket or not private_export(key, ref):
        raise AssertionError('Missing private archive authority')
    expected = boss_public_origin() + '/' + bucket + '/' + ObjectStore.key(ref)
    if (len(location) > 8192 or '#' in location or not location.isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in location)
            or location.partition('?')[0] != expected):
        raise AssertionError('Unexpected BOSS redirect destination')
    try:
        pairs = parse_qsl(location.partition('?')[2], keep_blank_values=True,
                          strict_parsing=True, max_num_fields=16)
    except ValueError:
        raise AssertionError('Malformed BOSS signature parameters') from None
    query = dict(pairs)
    if (len(query) != len(pairs) or query.get('X-Amz-Algorithm') != 'AWS4-HMAC-SHA256'
            or not query.get('X-Amz-Credential')
            or query.get('X-Amz-SignedHeaders') != 'host'
            or not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z', query.get('X-Amz-Date', ''))
            or not re.fullmatch(r'[a-f0-9]{64}', query.get('X-Amz-Signature', ''))
            or not re.fullmatch(r'[1-9][0-9]{0,5}', query.get('X-Amz-Expires', ''))
            or int(query['X-Amz-Expires']) > value('DOWNLOAD_URL_TTL_SECONDS')):
        raise AssertionError('Invalid private BOSS signing contract')


def open_archive(client, key, ref, *, method='GET', partial=False):
    """Send the session only to the API, then read a single presigned BOSS object."""
    if not re.fullmatch('[a-f0-9]{32}', key) or method not in ('GET', 'HEAD'):
        raise ValueError('Invalid archive request')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                        urllib.request.HTTPCookieProcessor(client.cookies), NoRedirect())
    headers = {'Range': 'bytes=0-3'} if partial else {}
    url = client.export_base + '/api/library/exports/' + key + '/download'
    try:
        response = opener.open(urllib.request.Request(url, method=method, headers=headers), timeout=60)
    except urllib.error.HTTPError as error:
        if error.code != 307:
            raise
        with error:
            locations = error.headers.get_all('Location') or []
            if (len(locations) != 1 or 'no-store' not in error.headers.get('Cache-Control', '')
                    or error.headers.get('Referrer-Policy') != 'no-referrer'):
                raise AssertionError('Missing private BOSS redirect protections') from None
            location = locations[0]
    else:
        response.close()
        raise AssertionError('Expected private BOSS 307')
    validate_location(location, key, ref)
    remote = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    return remote.open(urllib.request.Request(location, method=method, headers=headers), timeout=60)


def _read_archive(client, key, remote, *, destination=None):
    stage = 'Initial archive GET' if destination is not None else 'Private full GET'
    expected = remote['size']
    if type(expected) is not int or not 0 < expected <= value('LIBRARY_EXPORT_MAX_BYTES') + 512 * 1024**2:
        raise ValueError(f'{stage}: invalid archive size before download')
    digest = hashlib.sha256()
    count = 0
    started = time.monotonic()
    phase, status, declared = 'headers', None, None
    headers_ms = first_block_ms = last_block_ms = None
    try:
        with (http_deadline(1800),
              destination.open('xb') if destination is not None else nullcontext() as output,
              open_archive(client, key, remote) as response):
            headers_ms = int((time.monotonic() - started) * 1000)
            status = response.status
            length = response.headers.get('Content-Length')
            if length and len(length) <= 20 and length.isascii() and length.isdigit():
                declared = int(length)
            if status != 200:
                raise AssertionError(f'{stage}: unexpected HTTP {status}')
            phase = 'body'
            while block := response.read(min(1024**2, expected - count + 1)):
                last_block_ms = int((time.monotonic() - started) * 1000)
                if first_block_ms is None:
                    first_block_ms = last_block_ms
                count += len(block)
                if count > expected:
                    break  # One overflow sentinel, no unbounded reads.
                digest.update(block)
                if output is not None:
                    output.write(block)
        phase = 'verify'
        verify_bytes(stage, remote, count, digest.hexdigest())
    except Exception as error:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if isinstance(error, urllib.error.HTTPError):
            status = error.code
        error.add_note(json.dumps({
            'stage': 'initial_archive_get' if destination is not None else 'owned_archive_get',
            'phase': phase, 'status': status,
            'declared_bytes': declared, 'expected_bytes': expected, 'received_bytes': count,
            'headers_ms': headers_ms, 'first_block_ms': first_block_ms, 'last_block_ms': last_block_ms,
            'elapsed_ms': elapsed_ms, 'average_bytes_per_second': count * 1000 // max(1, elapsed_ms),
        }, sort_keys=True))
        raise
    return count, digest.hexdigest()


def verify_private_archive(client, key, remote):
    return _read_archive(client, key, remote)[0]


def download_initial_archive(client, uid, key, initial, destination, limit):
    if type(initial['size']) is not int or not 0 < initial['size'] <= limit:
        raise ValueError('Initial archive GET: invalid archive size before download')
    size, digest = _read_archive(client, key, initial, destination=destination)
    owned = exports.get(uid, key)
    confirmed = db.decode(owned['result_ref'])
    if not private_export(key, confirmed) or confirmed != initial:
        raise AssertionError('Initial archive GET: original task reference changed')
    return owned, size, digest


def check_delivery(client,uid,key,evidence):
    with db.tx() as cur:
        cur.execute('SELECT state,verified,local_ref,local_pending,discard,lease FROM material_export_transfers '
                    'WHERE job_key=%s AND is_deleted=0',(key,))
        transfer=cur.fetchone()
    if (not transfer or transfer['state']!='done' or transfer['verified']!=1
            or transfer['local_pending'] or transfer['discard'] or transfer['lease']):
        raise AssertionError('Unconfirmed private archive publication')
    ref=db.decode(transfer['local_ref'])
    if not private_export(key,ref) or exports.download(uid,key)!=ref:
        raise ValueError('Published private archive identity mismatch')
    _,detail=client.call('GET','/api/library/exports/'+key)
    if detail.get('download_url')!='./api/library/exports/'+key+'/download':
        raise AssertionError('Unexpected private archive URL')
    with http_deadline(30),open_archive(client,key,ref,method='HEAD') as head:
        assert head.status==200 and int(head.headers['Content-Length'])==ref['size']
    with http_deadline(30),open_archive(client,key,ref,partial=True) as part:
        assert part.status==206 and part.headers['Content-Range']==f"bytes 0-3/{ref['size']}"
        assert part.read(5)==b'PK\x03\x04'
    count=verify_private_archive(client,key,ref)
    evidence.private_verified(key,count)
    return {'boss_redirect_verified':True,'private_sha256_verified':True,'head_verified':True,'range_verified':True,'bytes':count}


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


def _run(scope, output, journal, evidence, library=None):
    report={'scope':scope,'passed':False,'business_passed':False,'cleanup_complete':False,
            'fidelity':'end_to_end_no_mock','process_status':'needs_review',
            'resource_bounds':journal.state['resource_bounds']}
    report['library_mode'] = 'isolated_generated' if library else 'deployed'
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
        deadline=time.monotonic()+(240 if library else 3900);states=[]
        while time.monotonic()<deadline:
            _,job=client.call('GET','/api/library/exports/'+job_key)
            if not states or states[-1]!=job['phase']:states.append(job['phase']);report['phases']=states;save()
            if job['status'] in {'completed','failed','cancelled'}:break
            time.sleep(5)
        else:raise TimeoutError('Live export did not become terminal before acceptance deadline')
        if job['status']!='completed':raise RuntimeError('Original export did not complete; original fixture retained')
        report.update(total=job['total'],processed=job['processed'],original_bytes=job['byte_count'],revision=job['revision']);save()
        initial=db.decode(exports.get(uid,job_key)['result_ref'])
        if not private_export(job_key,initial):
            raise AssertionError('Unexpected initial archive identity')
        report['initial_download_storage']='private_boss'
        archive_path = output.with_suffix('.zip')
        limit = report['resource_bounds']['archive_limit']
        owned, size, archive_digest = download_initial_archive(client, uid, job_key, initial, archive_path, limit)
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
            if library:
                from export_library_fixture import verify_manifest
                verify_manifest(library.items, heading, entries, job)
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
        report.update(archive_size=size,archive_sha256=archive_digest,verified_packages=len(entries),kinds=sorted(expected_kinds),idempotency=True,history_restored=True)
        archive_path.unlink();report['download_scratch_removed']=True
        report['delivery']=evidence.call('verify_original_private_delivery', lambda:check_delivery(client,uid,job_key,evidence),
            lambda result:{'result_category':'immutable_bytes_verified','actual_bytes':result['bytes']});save()
        if scope=='selected' or library:
            # Exercise the public static deployment and actual browser actions,
            # using only this owned account's short-lived session.
            browser_env=('HOME','PATH','LANG','LC_ALL','TMPDIR','NODE_PATH','CHROME_PATH',
                         'PLAYWRIGHT_BROWSERS_PATH','EXPORT_TEST_REQUIRE_ORDINARY_HTTP',
                         'SSL_CERT_FILE','NODE_EXTRA_CA_CERTS','LD_LIBRARY_PATH')
            environment={**{k:os.environ[k] for k in browser_env if k in os.environ},
                'EXPORT_TEST_READ_ONLY':'1' if library else '0',
                'EXPORT_TEST_PRIVATE_DIR':str(journal.directory),
                'EXPORT_TEST_MAX_BYTES':str(limit), 'EXPORT_TEST_BOSS_ORIGIN':boss_public_origin(), 'XIAOBAI_REAL_FRONTEND':client.export_base,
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
            browser=json.loads(result.stdout);browser_key=job_key if library else journal.browser_receipt()
            if browser['submit_count'] != (0 if library else 1):
                raise ValueError('Unexpected browser export submission count')
            if browser['job_id']!=browser_key:raise ValueError('Browser stdout differs from original durable receipt')
            browser_job=exports.get(uid,browser_key)
            browser_ref=db.decode(browser_job['result_ref'])
            verify_bytes('Browser download', browser_ref, browser['size'], browser['sha256'])
            report['live_browser']=browser
            if not library:
                report['browser_delivery']=evidence.call('verify_browser_private_delivery',
                    lambda:check_delivery(client,uid,browser_key,evidence),
                    lambda result:{'result_category':'immutable_bytes_verified','actual_bytes':result['bytes']})
        def assert_identity():
            with db.tx() as cur: jobs=owned_snapshot(journal,cur)
            return {'matched_count':len(jobs),'expected_count':2 if scope=='selected' else 1}
        evidence.assertion('original_identity_preserved',assert_identity)
        evidence.assertion('no_duplicate_side_effects',assert_identity)
        def assert_route():
            names=[call['name'] for call in evidence.calls]
            required={'register_owned_export_account','submit_original_export','replay_confirmed_export_request','verify_original_private_delivery'}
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
            report['cleanup']=cleaned
            if library and cleaned['cleanup_complete']:
                if not (evidence.worker_refs and evidence.revocation):
                    raise ValueError('Cannot release isolated objects without worker and revocation evidence')
                report['isolated_cleanup'] = evidence.call('release_owned_library_objects',
                    lambda: library.release(journal, report),
                    lambda result: {'result_category':'owned_objects_absent',
                                    'result_count':result['deleted_and_verified']})
            report['cleanup_complete']=cleaned['cleanup_complete']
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


def run(scope, output, logs, *, library=None, deployed_library=False):
    if (scope == 'all' and ((library is None) != deployed_library)
            or scope != 'all' and (library or deployed_library)):
        raise ValueError('All-library export requires an isolated library or explicit deployment choice')
    os.umask(0o077)
    output=Path(output).absolute()
    require_data_path(output.parent)
    output.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    bounds=preflight(scope,output)
    journal=Journal(output,scope,execution_id=library.work.name if library else None)
    journal.state['resource_bounds']=bounds
    with ExportEvidence('live_material_export_'+scope,journal,logs,isolated=bool(library)) as evidence:
        _run(scope,output,journal,evidence,library)


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--scope', choices=['all', 'selected'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--process-log', action='append', type=log_argument, default=[])
    parser.add_argument('--deployed-library', action='store_true',
                        help='Explicitly export the entire deployed library. Requires deployed service logs.')
    args = parser.parse_args(argv)
    args.isolated = args.scope == 'all' and not args.deployed_library
    if args.deployed_library and args.scope != 'all':
        parser.error('--deployed-library applies only to --scope all')
    if args.isolated and args.process_log:
        parser.error('Isolated all-library export must own its service logs')
    return args


if __name__=='__main__':
    args = options(sys.argv[1:])
    if os.getenv('XIAOBAI_RUN_REAL_MATERIAL_EXPORT')!='1':
        raise SystemExit('Set XIAOBAI_RUN_REAL_MATERIAL_EXPORT=1 for owned live export acceptance')
    if args.isolated:
        from export_library_lab import launch
        launch(args.output)
    else:
        run(args.scope,args.output,args.process_log,deployed_library=args.deployed_library)
