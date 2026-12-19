"""Owned video uploaded through the deployed UI's BOSS protocol, one conversation per journey."""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
import urllib.parse
import urllib.request


PROMPT = ('我确认使用本条消息上传的唯一视频为原片。请交给视频解析子任务实际逐镜拆解，最多四镜，'
          '告诉我前后两段物体的颜色、位置变化和切换时刻。只分析原片，不联网、不立项、不生图、不生成视频。')
FOLLOWUP = {
    'analysis': None,
    'analysis_query': '请让刚才的解析任务只根据已归档分镜追问，画面中先后出现哪两种颜色的物体？'
                      '请给原镜头证据，不重新看片、不精查、不生成媒体。',
    'analysis_refine': '我明确授权原解析任务只精查原片第2秒到第6秒的窗口，重点确认物体的颜色和方位在哪一刻切换。'
                       '不要重新全片解析，不生成媒体。'}
DIGEST = re.compile('[a-f0-9]{64}')


def clip(directory):
    from shared.process import run
    path = directory / 'original.mp4'
    result = run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i','color=white:s=640x360:r=15:d=8',
                  '-vf', "drawbox=x=80:y=100:w=160:h=160:c=red:t=fill:enable='lt(t,4)',"
                         "drawbox=x=400:y=100:w=160:h=160:c=blue:t=fill:enable='gte(t,4)'",
                  '-an','-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(path)], timeout=20, output_limit=65536)
    if result.returncode or not 0 < path.stat().st_size <= 1048576:
        raise ValueError('Owned eight-second upload fixture preparation failed')
    return path.read_bytes()


def upload(flow, body):
    # No output directory reuse, automatic replay, Cookie forwarding, or signed URL persistence.
    from shared.objects import boss_public_origin
    from user_case_journal import wall_deadline
    origin = urllib.parse.urlsplit(boss_public_origin())
    if origin.scheme != 'https' or not origin.netloc:
        raise ValueError('BOSS upload origin required')
    path = flow.path + '/assets/uploads'
    receipt = {'name':'original.mp4','size':len(body),'sha256':hashlib.sha256(body).hexdigest(),
               'phase':'creating_upload'}
    flow.report['upload'] = receipt
    flow.save()
    intent = flow.request('POST', path, {'name':receipt['name'],'size':len(body)}, expected=(201,))
    target = urllib.parse.urlsplit(intent['url'])
    aid = intent['id']
    if (target.scheme != origin.scheme or target.netloc != origin.netloc or target.fragment
            or not re.fullmatch('[a-f0-9]{32}', aid) or not target.path.endswith('/direct/' + aid)):
        raise ValueError('Original upload ticket does not match BOSS target')
    receipt.update(phase='put_started', asset_id=aid)
    flow.save()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    request = urllib.request.Request(intent['url'], data=body, headers=intent['headers'], method='PUT')
    timeout = min(60, flow.deadline - time.monotonic())
    with wall_deadline(timeout):
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.status not in (200, 201, 204) or len(response.read(16385)) > 16384:
                raise ValueError('Upload result not confirmed')
    receipt.update(phase='verifying_upload')
    flow.save()
    asset = flow.request('POST', path + '/' + aid + '/complete', {}, expected=(200,))
    if asset['id'] != aid or asset['media_type'] != 'video/mp4':
        raise ValueError('Original upload receipt changed')
    receipt.update(phase='verified')
    flow.save()
    return aid


def analysis_rows(rows, cid, uid):
    rows('analyses', "SELECT task_id,conversation_id,revision,current_job_id,artifact_revision,"
         "source->>'$.asset_id' AS asset_id,source->>'$.object_ref.object_id' AS object_id,"
         "observed_source->>'$.object_ref.sha256' AS source_hash,artifact_ref->>'$.sha256' AS artifact_hash "
         "FROM video_analysis_tasks WHERE conversation_id=%s AND owner_id=%s AND is_deleted=0 ORDER BY id LIMIT 3",
         (cid, uid), 2)
    steps = rows('analysis_steps', "SELECT a.task_id,a.revision,a.conversation_id,a.job_id,a.action,"
         "a.artifact_ref->>'$.sha256' AS artifact_hash,a.result_ref->>'$.sha256' AS result_hash,"
         "j.payload->>'$._analysis.task_id' AS job_task,j.payload->>'$._analysis.revision' AS job_revision,"
         "j.payload->>'$._analysis.action' AS job_action,j.payload->>'$._analysis.slots' AS slots,"
         "j.payload->>'$._analysis.artifact_ref.sha256' AS parent_hash,"
         "j.payload->>'$._analysis.observed_source.object_ref.sha256' AS source_hash,"
         "j.payload->>'$._analysis.operation.start_sec' AS start_sec,"
         "j.payload->>'$._analysis.operation.end_sec' AS end_sec,"
         "JSON_CONTAINS_PATH(j.payload,'one','$._analysis.prepared') AS prepared,"
         "j.result->>'$.a2a_state' AS outcome FROM video_analysis_operations a "
         "LEFT JOIN media_jobs j ON j.id=a.job_id AND j.conversation_id=a.conversation_id AND j.is_deleted=0 "
         "WHERE a.conversation_id=%s AND a.is_deleted=0 ORDER BY a.id LIMIT 5", (cid,), 4)
    for step in steps:
        step['slots'] = json.loads(step['slots'] or '{}')
    rows('models', "SELECT conversation_id,job_id,request_key,call_key,kind,state,response IS NOT NULL AS received "
         "FROM discovery_model_attempts FORCE INDEX(idx_discovery_delete) WHERE conversation_id=%s "
         "AND is_deleted=0 ORDER BY id LIMIT 17", (cid,), 16)


def inspect_analysis(receipts, business, jobs, issues, missing, *, before_download=False):
    kind = receipts['kind']
    actions = ['create'] + ([kind.split('_')[1]] if FOLLOWUP[kind] else [])
    tasks, steps = receipts.get('analyses', []), receipts.get('analysis_steps', [])
    turns = [row.get('turn_id') for row in business.get('requests', [])]
    upload_record = business.get('upload', {})
    if len(tasks) != 1 or len(steps) != len(actions) or len(turns) != len(actions):
        missing.add('missing_original_analysis_steps')
        return
    task = tasks[0]
    models = receipts.get('models', [])
    if (task['asset_id'] != upload_record.get('asset_id') or task['object_id'] != task['asset_id']
            or task['source_hash'] != upload_record.get('sha256') or upload_record.get('phase') != 'verified'
            or task['revision'] != len(actions) or task['current_job_id'] != steps[-1]['job_id']
            or task['artifact_revision'] != (1 if 'query' in actions else len(actions))
            or task['artifact_hash'] != steps[-1]['artifact_hash']):
        issues.add('analysis_source_or_revision_mismatch')
    if (set(jobs) != {r['job_id'] for r in steps} or len(jobs) != len(actions)
            or len({r['request_key'] for r in models}) != len(models)
            or any(r['job_id'] not in jobs or r['kind'] != 'reference_analysis' or not r['received'] for r in models)):
        issues.add('unexpected_analysis_work')
    for index, (step, action) in enumerate(zip(steps, actions)):
        jid = step['job_id']
        job = jobs.get(jid, {})
        if (step['task_id'] != task['task_id'] or step['job_task'] != task['task_id']
                or step['job_revision'] != str(index+1) or step['revision'] != index+1
                or step['action'] != action or step['job_action'] != action
                or step['outcome'] != 'completed' or job.get('phase') != 'done'
                or job.get('kind') != 'reference_analyze' or job.get('turn_id') != turns[index]
                or step['source_hash'] != task['source_hash']
                or not all(DIGEST.fullmatch(step[key] or '') for key in ('result_hash','artifact_hash'))):
            issues.add('analysis_operation_identity_mismatch')
        calls = [r['call_key'] for r in models if r['job_id'] == jid]
        if (not 1 <= len(calls) <= (1 if action == 'query' else 4)
                or sorted(calls) != sorted(step['slots'].values())):
            missing.add('missing_bound_analysis_model_receipts')
        if bool(step['prepared']) != (action != 'query'):
            issues.add('analysis_prepare_route_mismatch')
        if index and (step['parent_hash'] != steps[0]['artifact_hash']
                      or (step['artifact_hash'] == step['parent_hash']) != (action == 'query')):
            issues.add('wrong_analysis_parent_or_replaced_archive')
        if action == 'refine' and (step['start_sec'] not in ('2','2.0') or step['end_sec'] not in ('6','6.0')):
            issues.add('unexpected_original_time_window')
    if not before_download and business.get('verified_results') != [step['result_hash'] for step in steps]:
        missing.add('missing_verified_analysis_artifacts')


def read_objects(flow, step):
    from shared import db, storyboard_storage, video_analysis
    from shared.objects import ObjectStore
    from shared.runtime_config import value
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SELECT a.artifact_ref,a.result_ref FROM video_analysis_operations a '
                    'JOIN conversations c ON c.id=a.conversation_id AND c.owner_id=%s AND c.is_deleted=0 '
                    'WHERE a.task_id=%s AND a.revision=%s AND a.job_id=%s AND a.conversation_id=%s AND a.is_deleted=0',
                    (flow.uid, step['task_id'], step['revision'], step['job_id'], flow.cid))
        row = cur.fetchone()
    if not row:
        raise ValueError('Original analysis objects no longer available')
    with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
        for key, limit in [('result','VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES'), ('artifact','VIDEO_ANALYSIS_ARTIFACT_BYTES')]:
            ref = db.decode(row[key + '_ref'])
            video_analysis.object_ref(ref, value(limit))
            if ref['sha256'] != step[key + '_hash']:
                raise ValueError('Original analysis object changed after snapshot')
            if key == 'artifact' and step['action'] == 'query':
                continue
            path = Path(folder) / (key + '.json')
            storyboard_storage.run(ObjectStore(), 'get', path, ref=ref, deadline=flow.deadline, purpose='video_analysis')
            obj = json.loads(path.read_bytes())
            verify_object(step, key, obj)


def verify_object(step, key, obj):
    if key == 'artifact':
        if (obj['analysis_task_id'] != step['task_id'] or obj['analysis_revision'] != step['revision']
                or obj['analysis_job_id'] != step['job_id'] or not obj.get('shots')):
            raise AssertionError('Wrong archived original shot breakdown')
        start, end = (2, 6) if step['action'] == 'refine' else (0, 8)
        observed = obj.get('observed_shots', [])
        if not 1 <= len(observed) <= 32 or not all(
                start <= shot['start_sec'] < shot['end_sec'] <= end + .25 for shot in observed):
            raise AssertionError('Missing or out-of-bounds original shot times')
        descriptions = [json.dumps(shot, ensure_ascii=False) for shot in observed]
        if (not any('红' in text and '左' in text and shot['start_sec'] < 4 and abs(shot['end_sec'] - 4) <= .75
                    for text, shot in zip(descriptions, observed))
                or not any('蓝' in text and '右' in text and shot['end_sec'] > 4 and abs(shot['start_sec'] - 4) <= .75
                           for text, shot in zip(descriptions, observed))):
            raise AssertionError('Original observations did not locate the red-to-blue cut at four seconds')
    elif obj.get('a2a_state') != 'completed':
        raise AssertionError('Original result is incomplete')
    elif step['action'] == 'query':
        answer = obj.get('answer', '')
        if not obj.get('evidence') or not ('红' in answer and '蓝' in answer and answer.index('红') < answer.index('蓝')):
            raise AssertionError('Archived evidence does not support the expected red-to-blue sequence')
    elif not obj.get('shots_preview'):
        raise AssertionError('Original analysis has no visible shots')
    if step['action'] == 'refine' and obj.get('analyzed_window') != [2,6]:
        raise AssertionError('Refinement did not preserve the original timeline')


def run_analysis(flow, snapshot):
    aid = upload(flow, clip(flow.directory))
    flow.submit(flow.path + '/messages', {'text':PROMPT, 'asset_ids':[aid]})
    for index in range(2 if FOLLOWUP[flow.kind] else 1):
        if index:
            flow.submit(flow.path + '/messages', {'text':FOLLOWUP[flow.kind]})
        flow.wait_idle()
        result = snapshot(flow.cid, flow.uid, flow.kind)
        if not index:
            result['kind'] = 'analysis'
        steps = result['analysis_steps']
        if len(steps) != index + 1:
            raise AssertionError('Unexpected number of original analysis operations')
        issues, missing = set(), set()
        jobs = {job['id']:job for job in result['jobs']}
        inspect_analysis(result, flow.report, jobs, issues, missing, before_download=True)
        if (issues or missing or result['providers'] or any(row['state'] != 'completed' for row in result['models'])
                or any(row['status'] != 'completed' for row in [*result['turns'], *result['jobs']])):
            raise AssertionError('Original analysis incomplete before next user input')
        read_objects(flow, steps[-1])
        flow.report.setdefault('verified_results', []).append(steps[-1]['result_hash'])
        flow.save()
    flow.report['business_passed'] = True
    flow.save()
