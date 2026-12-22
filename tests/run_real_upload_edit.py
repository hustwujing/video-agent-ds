"""Real HTTP upload -> director -> cloud sandbox -> downloadable file acceptance.

Uses one owned account and synthetic files; requires explicit targeted-run enablement.
No mocks and no resubmission of an existing user task.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request
import zipfile

from scripts.real_machine_acceptance import REVIEW_REQUIRED_EXIT
from shared import db
from shared.storage_budget import require_data_path
from real_edit_acceptance import EditCapture, log_argument, runner_claim, sql_snapshot
from run_real_user_chaos_matrix import BASE, Client
from owned_edit_artifacts import ArtifactArchive, needs_original_artifact_recovery


def samples():
    pixels = bytes(channel for y in range(96) for x in range(160)
                   for channel in ((16, 80, 192) if 40 <= x <= 119 and 24 <= y <= 71
                                   or (x, y) == (7, 5) else
                                   (245, 245, 245) if (x, y) == (145, 13) else (255, 255, 255)))
    png = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                          '-s', '160x96', '-i', 'pipe:0', '-frames:v', '1', '-threads', '1',
                          '-f', 'image2pipe', '-c:v', 'png', 'pipe:1'],
                         input=pixels, capture_output=True, check=True, timeout=15).stdout
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as output: output.writestr('record.txt', 'independent archive')
    return {'形状.png': png, '说明.txt': '原始记录：北极星\n'.encode(),
            '测量.bin': bytes(range(256)), '资料.zip': archive.getvalue(),
            '无扩展名': b'opaque\x00\xffpayload', '空文件.dat': b''}


def rows(cid):
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('START TRANSACTION READ ONLY')
        cur.execute('SELECT id,status,source FROM turns WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 17', (cid,))
        turns = list(cur.fetchall())
        cur.execute('SELECT id,kind,status,phase,sandbox_id FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 9', (cid,))
        jobs = list(cur.fetchall())
        cur.execute('SELECT pk_id,state FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (cid,))
        provider = cur.fetchall()
        connection.rollback()
    if len(turns) == 17 or len(jobs) == 9: raise RuntimeError('Acceptance fixture exceeded task bounds')
    return turns, jobs, provider


def download(client, aid, reference=None):
    from live_attachment import exchange, signed_target
    from shared.objects import ObjectStore
    from user_case_journal import wall_deadline

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    request = urllib.request.Request(BASE+f'/api/conversations/{client.cid}/assets/{aid}')
    request.add_unredirected_header('Cookie', '; '.join(c.name+'='+c.value for c in client.cookies))
    limit = 1024**2
    with wall_deadline(min(60, client.remaining())):
        try:
            response = urllib.request.build_opener(NoRedirect()).open(request, timeout=30)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            if reference is None and response.status == 200:
                # Isolated loopback contract only. Real cases require a signed redirect.
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise RuntimeError('Acceptance artifact exceeded byte bound')
                return raw
            if response.status != 307 or reference is None:
                raise RuntimeError('Expected an authenticated BOSS redirect')
            location = response.headers.get('Location')
        target, query = signed_target(location)
        if (target.path != '/' + os.environ['XIAOBAI_BOS_BUCKET'] + '/' + ObjectStore.key(reference)
                or query.get('X-Amz-SignedHeaders') != ['host']):
            raise RuntimeError('Wrong managed object for the original delivery')
        return exchange(location, 'GET', None, limit)


def verify_files(expected, archive_bytes, cutout):
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        if set(archive.namelist()) != set(expected) or len(archive.infolist()) != len(expected):
            raise RuntimeError('Archive does not contain exactly the selected inputs')
        for name, raw in expected.items():
            if archive.getinfo(name).file_size != len(raw) or archive.read(name) != raw:
                raise RuntimeError('Uploaded bytes changed during transfer/delivery')
    probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                            '-show_entries', 'stream=width,height,pix_fmt', '-of', 'json', 'pipe:0'],
                           input=cutout, capture_output=True, check=True, timeout=15)
    streams = json.loads(probe.stdout)['streams']
    if streams != [{'width':92, 'height':60, 'pix_fmt':'rgba'}]:
        raise RuntimeError('Cutout must crop actual content with exactly six pixels on every side')
    pixels = subprocess.run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-frames:v', '1',
                             '-threads', '1', '-f', 'rawvideo', '-pix_fmt', 'rgba', 'pipe:1'],
                            input=cutout, capture_output=True, check=True, timeout=15).stdout
    if len(pixels) != 92 * 60 * 4:
        raise RuntimeError('Unexpected decoded image length')
    for y in range(60):
        for x in range(92):
            pixel = pixels[(y * 92 + x) * 4:(y * 92 + x + 1) * 4]
            foreground = 6 <= x < 86 and 6 <= y < 54
            if (foreground and pixel != bytes((16, 80, 192, 255))) or (not foreground and pixel[3] != 0):
                raise RuntimeError('Cutout has changed foreground, residual specks, or incorrect transparent margins')


def editing_job(jobs, specs, scenario):
    edits = []
    inspections = []
    for job in jobs:
        spec = specs[job['id']]
        if job['kind'] == 'agent_edit' and spec.get('result_mode') == 'files':
            edits.append(job)
        elif scenario == 'video' and (job['kind'] == 'video_read' or (
                job['kind'] == 'agent_edit' and spec.get('result_mode') == 'text'
                and spec.get('expected_artifacts') == [])):
            inspections.append(job)
        else:
            raise RuntimeError('Acceptance contains work outside editing and text-only inspection')
    if len(edits) != 1:
        raise RuntimeError('Acceptance requires exactly one file-producing sandbox edit')
    return edits[0], inspections


def original_outputs(assets, event_rows, job_id, names):
    completed = [db.decode(row['payload']) for row in event_rows if row['kind'] == 'job.completed']
    if len(completed) != 1:
        raise RuntimeError('Expected one original completion asset mapping')
    receipt = completed[0]
    published = receipt.get('assets')
    if (receipt.get('job_id') != job_id or receipt.get('kind') != 'agent_edit'
            or receipt.get('status') != 'completed' or not isinstance(published, list)
            or len(published) != len(names) or len({row['id'] for row in published}) != len(names)):
        raise RuntimeError('Original completion asset identity mismatch')
    authoritative = {row['id']: row for row in assets}
    outputs = {}
    for name in names:
        matching = [row for row in published if row.get('name', '').endswith('-' + name)]
        if len(matching) != 1:
            raise RuntimeError('Missing or ambiguous original completion artifact')
        item = authoritative.get(matching[0]['id'])
        if item is None or item['name'] != matching[0]['name']:
            raise RuntimeError('Published asset does not match the original stored asset')
        outputs[name] = item
    return outputs


def verify(client, expected, scenario, expected_harness, expected_template, artifact_archive=None):
    turns, jobs, provider = rows(client.cid)
    if provider or any(row['status'] != 'completed' for row in turns+jobs):
        raise RuntimeError('Acceptance contains failed, pending or generation work')
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('START TRANSACTION READ ONLY')
        cur.execute('SELECT id,payload FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 9', (client.cid,))
        specs = {row['id']: db.decode(row['payload']) for row in cur.fetchall()}
        edit, inspections = editing_job(jobs, specs, scenario)
        jid = edit['id']
        spec = specs[jid]
        if spec['harness'] != expected_harness or (expected_template and spec['sandbox_template'] != expected_template):
            raise RuntimeError('The admitted edit used an unexpected Harness/template')
        cur.execute('SELECT id,name,object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 17', (client.cid,))
        assets = cur.fetchall()
        cur.execute("SELECT state FROM sandbox_allocation_attempts WHERE job_id IN (" +
                    ",".join(["%s"] * len(jobs)) + ") ORDER BY id LIMIT 41",
                    tuple(row["id"] for row in jobs))
        allocations = cur.fetchall()
        cur.execute("SELECT kind,payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind IN ('job.completed','job.failed','job.cleanup.completed') AND is_deleted=0 LIMIT 9", (client.cid, jid))
        event_rows = list(cur.fetchall())
        events = [row['kind'] for row in event_rows]
        cur.execute('SELECT job_id,last_issue FROM sandbox_agent_jobs WHERE job_id IN (' +
                    ','.join(['%s'] * len(jobs)) + ') LIMIT 9', tuple(row['id'] for row in jobs))
        script_issues = {row['job_id']: int((db.decode(row['last_issue']) or {}).get('issue_count', 0))
                         for row in cur.fetchall()}
        connection.rollback()
    if len(assets) == 17 or len(allocations) == 41 or len(event_rows) == 9:
        raise RuntimeError('Acceptance exceeded artifact/allocation/event bounds')
    outputs = original_outputs(assets, event_rows, jid,
                               ('result.mp4',) if scenario=='video' else ('checked-inputs.zip', 'cutout.png'))
    delivered = {}
    for name, item in outputs.items():
        reference = db.decode(item['object_ref'])
        raw = download(client, item['id'], reference)
        if artifact_archive is not None:
            artifact_archive.save('output', name, raw, conversation_id=client.cid,
                                  asset_id=item['id'], job_id=jid)
        if reference.get('size') != len(raw) or reference.get('sha256') != hashlib.sha256(raw).hexdigest():
            raise RuntimeError('Downloaded bytes do not match the original output object')
        delivered[name] = raw
    if artifact_archive is not None:
        artifact_archive.confirm_outputs(tuple(outputs))
    if scenario=='video':
        from real_video_edit import verify as verify_video
        video_checks = verify_video(delivered['result.mp4'])
    else:
        verify_files(expected, delivered['checked-inputs.zip'], delivered['cutout.png'])
    if not allocations or any(row['state'] != 'retired' for row in allocations):
        raise RuntimeError('Acceptance sandbox cleanup remains pending')
    if events.count('job.completed') != 1 or 'job.failed' in events:
        raise RuntimeError('Acceptance completion event is missing or duplicated')
    return {'job_id':jid, 'template':spec['sandbox_template'], 'input_count':len(expected), 'verified_file_types':['mp4'] if scenario=='video' else ['png','text','binary','zip','no_extension','empty'],
            'outputs':{name:row['id'] for name,row in outputs.items()},
            'input_hashes':{name:hashlib.sha256(raw).hexdigest() for name,raw in expected.items()},
            'sandbox_allocations':len(allocations), 'sandbox_retired':True, 'provider_submissions':0,
            'video_checks' if scenario=='video' else 'image_checks':video_checks if scenario=='video' else {'size':[92,60],'margins':[6,6,6,6],'foreground_pixels':3840,
                            'all_output_pixels_verified':True,'residual_nonzero_alpha_pixels':0},
            'completed_events':events.count('job.completed'),
            'script_issue_counts':script_issues,
            'video_inspections':len(inspections)}


def edit_verdict(report, review, claim):
    """Preserve delivery evidence while keeping process and cleanup failures blocking."""
    receipt = runner_claim(claim)
    clean = report.get('cleanup') == 'owned_account_archived_and_conversation_deletion_accepted'
    if not clean or report.get('business_passed') is not True:
        return receipt, 1
    if (review.get('status') == 'needs_review' and review.get('reasons') == ['unattributed_process_errors']
            and review.get('owned_error_count') == 0):
        receipt.update(process_verdict='needs_review', business_passed=True, cleanup_complete=True)
        return receipt, REVIEW_REQUIRED_EXIT
    return receipt, 0 if review.get('status') == 'passed' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--harness', choices=('deepseek', 'claude', 'codex'), default='deepseek')
    parser.add_argument('--scenario', choices=('image','video'), default='image')
    parser.add_argument('--expected-template', help='Assert the template frozen into the admitted job')
    parser.add_argument('--require-clean-script', action='store_true',
                        help='Fail even a completed task if any script/model execution issue was retained')
    parser.add_argument('--process-log', action='append', default=[], type=log_argument,
                        help='Repeat api|dsh|media|gateway=PATH for every deployed instance; missing evidence cannot pass')
    args = parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_UPLOAD_EDIT') != '1':
        raise RuntimeError('Targeted real upload/sandbox/model acceptance must be authorized')
    if not 30 <= args.timeout <= 900: raise ValueError('timeout must be 30..900 seconds')
    target = args.output.resolve(); require_data_path(target); target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists(): raise ValueError('Use a new output path; original acceptance evidence is immutable')
    report = {'case':'real_upload_edit_delivery'+('' if args.harness=='deepseek' else '_'+args.harness), 'passed':False, 'cleanup':'pending', 'harness':args.harness}
    client = Client()
    if args.scenario=='video':
        from real_video_edit import samples as video_samples
        expected = video_samples(); report['case']='real_video_edit_'+args.harness
    else: expected = samples()
    artifact_archive = ArtifactArchive(target.with_suffix('.artifacts'))
    for name, raw in expected.items():
        artifact_archive.save('input', name, raw)
    report['artifact_evidence'] = artifact_archive.summary()
    capture = EditCapture(args.process_log, target.with_suffix('.process'), report['case'])
    try:
        capture.preflight()
    except RuntimeError as error:
        report.update(process_evidence={'status': 'needs_review', 'reasons': ['service_capture_preflight_failed']},
                      cleanup='not_started', error=str(error)[:500])
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
        print(json.dumps(report, ensure_ascii=False), flush=True)
        raise
    exit_code = 1
    receipt = {'conversation_id': ''}; receipt_error = None
    def save(): target.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
    try:
        client.start('真实视频剪辑验收' if args.scenario=='video' else '直传任意文件与图片编辑验收')
        report['conversation_id'] = client.cid; save()
        asset_ids = []
        for name, raw in expected.items():
            asset_id = client.upload(name, raw)
            asset_ids.append(asset_id)
            artifact_archive.bind_input(name, client.cid, asset_id)
            time.sleep(1)
        with db.connect() as connection, connection.cursor() as cur:
            cur.execute('SELECT object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 7', (client.cid,))
            refs = [db.decode(row['object_ref']) for row in cur.fetchall()]
        if len(refs) != len(expected) or any('sha256' in ref or 'etag' not in ref for ref in refs):
            raise RuntimeError('Acceptance did not enter through direct-upload ETag references')
        prompt = ('请立即用一个通用沙箱任务处理这六个附件，不要生成图片或视频，不要另建方案。'
                  '交付两个文件：checked-inputs.zip 和 cutout.png。'
                  'ZIP 内原样保存全部六个附件，文件名依次保留形状.png、说明.txt、测量.bin、资料.zip、无扩展名、空文件.dat，'
                  '去掉上传系统加的编号前缀，不解压资料.zip，不修改任何输入字节。'
                  '对形状.png 用 Python/Pillow 把白色背景变透明，删除全部孤立小杂点（包括近白色低对比杂点），'
                  '只保留蓝色矩形，矩形颜色、像素尺寸与不透明度保持原样。按清理后的真实内容边界裁切，'
                  '上下左右精确各留6像素全透明边距，输出 RGBA 的 cutout.png。'
                  '保存后重新打开所有交付文件，逐项验证上述要求，不能仅检查四角透明就认为去杂点和裁切也通过。'
                  '文件处理不需要外部生成模型；用现有沙箱 Python 完成，全部完成后给出两个可下载文件。')
        if args.scenario=='video':
            from real_video_edit import PROMPT
            prompt = PROMPT
        client.call('POST', f'/api/conversations/{client.cid}/messages',
                    {'text':prompt, 'request_id':'upload-edit-'+db.ident(), 'asset_ids':asset_ids,
                     'sandbox_harness':args.harness}, expected=(202,))
        deadline = time.monotonic()+args.timeout; last = None
        while time.monotonic() < deadline:
            turns, jobs, provider = rows(client.cid)
            current = [(row['kind'], row['status'], row['phase']) for row in jobs]
            if current != last:
                print(json.dumps({'event':'real_upload_edit.progress', 'jobs':current}), flush=True); last = current
                report['jobs'] = jobs; save()
            if provider: raise RuntimeError('Unexpected generation request in file-only acceptance')
            if any(row['status'] in {'failed','cancelled'} for row in turns+jobs):
                raise RuntimeError('Real upload/edit workflow reached an unexpected failure')
            if turns and jobs and all(row['status']=='completed' for row in turns+jobs) and all(row['phase']!='cleanup' for row in jobs):
                report.update(verify(client, expected, args.scenario, args.harness, args.expected_template, artifact_archive))
                if args.require_clean_script and (not report['script_issue_counts'] or any(report['script_issue_counts'].values())):
                    raise RuntimeError('Completed acceptance retained execution issues; original work will not be replayed')
                report['business_passed'] = True; break
            time.sleep(2)
        else: raise TimeoutError('Real upload/edit acceptance exceeded its deadline; original task retained')
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error)[:500]); raise
    finally:
        try:
            if client.cid:
                try:
                    receipt = sql_snapshot(client.cid)
                except Exception as audit_error:
                    receipt = {'conversation_id': client.cid}
                    receipt_error = type(audit_error).__name__
                turns, jobs, provider = rows(client.cid)
                if provider or any(row['status'] in {'queued','running'} for row in turns+jobs) or any(row['phase']=='cleanup' for row in jobs):
                    report['cleanup'] = 'deferred_original_work_retained'
                elif needs_original_artifact_recovery(jobs, artifact_archive):
                    report['cleanup'] = 'deferred_original_artifact_evidence_incomplete'
                else:
                    status, _ = client.call('DELETE', f'/api/conversations/{client.cid}', expected=(200,404,409))
                    if status in (200,404):
                        with db.tx() as cur:
                            cur.execute('UPDATE login_sessions SET is_deleted=1 WHERE owner_id=%s', (client.uid,))
                            cur.execute('UPDATE accounts SET is_deleted=1 WHERE id=%s', (client.uid,))
                        report['cleanup'] = 'owned_account_archived_and_conversation_deletion_accepted'
                    else: report['cleanup'] = 'deferred'
        except Exception as cleanup_error:
            report['cleanup'] = 'failed_original_work_retained'
            report['cleanup_error'] = type(cleanup_error).__name__
            if report.get('business_passed'):
                report['business_passed'] = False
                raise
        finally:
            report['artifact_evidence'] = artifact_archive.summary()
            try:
                review, claim = capture.finish(receipt, report, snapshot_error=receipt_error)
                report['process_evidence'] = review
                report['acceptance'], exit_code = edit_verdict(report, review, claim)
                report['passed'] = exit_code == 0
            except Exception as audit_error:
                report['passed'] = False
                report['process_evidence'] = {'status': 'needs_review',
                                              'reasons': ['process_collection_failed'],
                                              'error_type': type(audit_error).__name__}
            save()
            # The runner consumes the business result separately from its own
            # collection and process exit. The saved report keeps the full verdict.
            print(json.dumps(dict(report, passed=report.get('business_passed') is True,
                                  suite_passed=report['passed']), ensure_ascii=False), flush=True)
    if exit_code == REVIEW_REQUIRED_EXIT:
        raise SystemExit(exit_code)
    if not report['passed']:
        raise RuntimeError('Real edit process gate did not pass; retain original evidence and do not replay')


if __name__ == '__main__': main()
