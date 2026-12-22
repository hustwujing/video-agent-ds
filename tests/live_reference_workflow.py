"""Read-only evidence for one real search, card selection and public-video analysis."""
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import tempfile
import time

DIGEST = re.compile('[a-f0-9]{64}')
IDENTITY = re.compile('[a-f0-9]{32}')
MAX_VIDEO = 24 * 1024**2
MAX_RECORD = 1024**2
VISUAL = re.compile(r'runs/_research/cache/(BV[A-Za-z0-9]{10})/\1_(?:p1_c([1-9][0-9]{0,19})(?:_full)?_preview\.mp4|c([1-9][0-9]{0,19})_videoshot\.jpg)')
JOB_FIELDS = (
    "payload->'$._analysis.source' AS original,payload->'$._analysis.observed_source' AS observed,"
    "payload->'$._analysis.prepared' AS prepared,payload->'$._analysis.operation' AS operation,"
    "payload->>'$._analysis.task_id' AS task_id,payload->>'$._analysis.revision' AS revision,"
    "payload->>'$._analysis.action' AS action,payload->'$._analysis.slots' AS slots,"
    "payload->>'$._analysis.model_call_limit' AS model_limit,result->>'$.a2a_state' AS outcome,"
)


def _object(raw):
    from shared import db
    ref = db.decode(raw)
    if (isinstance(ref, dict) and set(ref) == {'size','sha256'} and type(ref['size']) is int
            and ref['size'] > 0 and isinstance(ref['sha256'], str) and DIGEST.fullmatch(ref['sha256'])):
        return ref
    return None


def _source(row):
    from shared import db
    original = db.decode(row.pop('original')) or {}
    observed = db.decode(row.pop('observed')) or {}
    ref = original.get('ref_id', '')
    if (set(original) == {'ref_id','record_ref','record_path'} and re.fullmatch('ref_bv_BV[A-Za-z0-9]{10}', ref)
            and original['record_path'] == 'runs/_research/' + ref + '.json'):
        row['source_ref'] = ref
        row['record'] = _object(original['record_ref'])
    row['video'] = _object(observed.get('object_ref'))
    row['window'] = observed.get('window')


def _job(row):
    from shared import db
    _source(row)
    op = db.decode(row.pop('operation')) or {}
    row['confirmed'] = (op.get('action') == 'create' and op.get('ref_id') == row.get('ref_id')
                        and op.get('user_confirmed') is True and not op.get('asset_id')
                        and op.get('start_sec') is None and op.get('end_sec') is None)
    row['max_shots'] = op.get('max_shots', 4)
    row['slots'] = db.decode(row['slots']) or {}
    frozen = db.decode(row.pop('prepared')) or {}
    meta, files = frozen.get('metadata', {}), frozen.get('files', {})
    video, sprite = meta.get('video_path'), meta.get('sprite_path')
    path = video or sprite or ''
    match = VISUAL.fullmatch(path)
    if (match and bool(video) != bool(sprite) and bool(video) == bool(match[2])
            and set(files) == {path} and not meta.get('gallery_first_img')
            and meta.get('status') == 'prepared' and meta.get('platform') == 'bilibili'
            and meta.get('media_ownership') == 'external_reference_only'
            and meta.get('research_ref_id') == f"analysis_{row['task_id']}_r1"
            and meta.get('analyzed_window') == row['window']):
        row.update(visual=_object(files[path]), visual_path=path,
                   url_hash=sha256(meta['source_url'].encode()).hexdigest())


def reference_rows(rows, jobs, cid, uid):
    # Never retain prompts, candidate URLs or raw prepared metadata in the saved snapshot.
    for job in jobs:
        _job(job)
    rows('dispatches', 'SELECT conversation_id,ref_id,group_id,confirmation_gate_id,confirmation_revision,'
         'state,first_job_id FROM reference_analysis_dispatches FORCE INDEX(idx_reference_dispatch_page) '
         'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 2', (cid,), 1)
    tasks = rows('analyses', 'SELECT task_id,conversation_id,revision,current_job_id,artifact_revision,'
                 'source AS original,observed_source AS observed,artifact_ref AS artifact '
                 'FROM video_analysis_tasks FORCE INDEX(idx_video_analysis_conversation) WHERE conversation_id=%s AND owner_id=%s AND is_deleted=0 '
                 'ORDER BY id LIMIT 2', (cid, uid), 1)
    for row in tasks:
        _source(row)
        row['artifact'] = _object(row['artifact'])
    for row in rows('analysis_steps', 'SELECT task_id,conversation_id,revision,job_id,action,'
                    'artifact_ref AS artifact,result_ref AS result FROM video_analysis_operations FORCE INDEX(idx_video_analysis_operation_conversation) '
                    'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 2', (cid,), 1):
        row.update(artifact=_object(row['artifact']), result=_object(row['result']))
    rows('models', "SELECT conversation_id,job_id,request_key,call_key,kind,state,"
         "response IS NOT NULL AS received,IF(JSON_TYPE(response->'$.shots')='ARRAY', JSON_LENGTH(response,'$.shots'),0) AS shots "
         "FROM discovery_model_attempts FORCE INDEX(idx_discovery_delete) WHERE conversation_id=%s "
         "AND is_deleted=0 ORDER BY id LIMIT 17", (cid,), 16)


def inspect_reference(receipts, candidate, job, business, issues, missing, before_read):
    from shared import db
    tasks, steps = receipts.get('analyses', []), receipts.get('analysis_steps', [])
    if len(tasks) != 1 or len(steps) != 1:
        missing.add('missing_original_analysis_steps')
        return
    task, step = tasks[0], steps[0]
    task_id = task['task_id']
    if (not IDENTITY.fullmatch(task_id) or job.get('task_id') != task_id or step['task_id'] != task_id
            or task['current_job_id'] != candidate['analysis_job_id'] or step['job_id'] != task['current_job_id']
            or (task['revision'], task['artifact_revision'], step['revision'], job.get('revision')) != (1,1,1,'1')
            or step['action'] != 'create' or job.get('action') != 'create' or not job.get('confirmed')
            or job.get('outcome') != 'completed' or job.get('max_shots') not in (2,3,4)
            or not step.get('result') or not step.get('artifact') or task['artifact'] != step['artifact']):
        issues.add('reference_analysis_publication_mismatch')
    match = VISUAL.fullmatch(job.get('visual_path', ''))
    if (not match or not job.get('record') or not job.get('visual')
            or candidate['ref_id'] != job.get('source_ref') or 'ref_bv_' + match[1] != candidate['ref_id']
            or any(task.get(key) != job.get(key) for key in ('source_ref','record','video','window'))
            or job.get('video') != (job['visual'] if match[2] else None)
            or not DIGEST.fullmatch(job.get('url_hash', ''))
            or bool(job.get('window')) != bool(match[2])):
        issues.add('reference_visual_identity_mismatch')
    models = receipts.get('models', [])
    search = [m for m in models if m['job_id'] == candidate['discovery_job_id']]
    if (not any(m['kind'] == 'responses' for m in search)
            or any(m['kind'] not in ('responses','image_filter') or not m.get('received') for m in search)):
        missing.add('missing_bound_reference_search_models')
    calls = [m for m in models if m['job_id'] == candidate['analysis_job_id']]
    slots = job.get('slots', {})
    if (not 1 <= len(calls) <= 4 or job.get('model_limit') not in {str(i) for i in range(len(calls), 5)}
            or set(slots) != {str(i) for i in range(len(calls))}
            or any(not DIGEST.fullmatch(m['call_key']) or not IDENTITY.fullmatch(m['request_key'])
                   or m['kind'] != 'reference_analysis' or not m.get('received') or not 1 <= m['shots'] <= 32 for m in calls)
            or len({m['request_key'] for m in models}) != len(models)
            or len({m['call_key'] for m in calls}) != len(calls)
            or {m['call_key'] for m in calls} != set(slots.values())):
        missing.add('missing_bound_reference_analysis_models')
    if not before_read:
        proof = business.get('verified_reference', {})
        if (proof.get('snapshot') != db.fingerprint(receipts) or proof.get('visual') != ('video' if job.get('video') else 'keyframes')
                or type(proof.get('shots')) is not int
                or not 1 <= proof['shots'] <= 4
                or len(calls) == 1 and calls[0].get('shots') != proof.get('shots')):
            missing.add('missing_verified_reference_objects')


def _decode_frame(path, video, deadline):
    from shared.process import run
    left = min(10, deadline - time.monotonic())
    if left <= 0:
        raise TimeoutError('Reference verification deadline')
    result = run(['ffmpeg','-nostdin','-loglevel','error','-xerror','-threads','1','-protocol_whitelist','file',
                  '-f','mov' if video else 'mjpeg','-i',str(path),'-map','0:v:0','-frames:v','1',
                  '-vf','scale=2:2','-pix_fmt','rgb24','-threads','1','-f','rawvideo','pipe:1'],
                 timeout=left, output_limit=65536, on_stderr=lambda _: None)
    if result.returncode or len(result.stdout) != 12:
        raise ValueError('Frozen reference has no decodable visual input')


def _candidate(job, record):
    match = VISUAL.fullmatch(job['visual_path'])
    cid = int(match[2] or match[3])
    original_url = record.get('url')
    if (record.get('ref_id') != job['ref_id'] or record.get('kind') != 'video_candidate'
            or record.get('platform') != 'bilibili' or record.get('bvid') != match[1]
            or type(record.get('page_num')) is not int or record['page_num'] != 1
            or type(record.get('cid')) is not int or record['cid'] not in (0,cid)
            or ''.join(record.get('query','').split()) != '手势控舞短片'
            or original_url != f'https://www.bilibili.com/video/{match[1]}/'
            or sha256(original_url.encode()).hexdigest() != job['url_hash']):
        raise ValueError('Selected candidate and frozen visual source differ')
    return match


def verify_content(job, record, result, artifact):
    from shared.objects import WORKSPACE
    match = _candidate(job, record)
    if (artifact.get('source_url') != record['url']
            or result.get('a2a_state') != 'completed' or result.get('status') != 'analyzed_ready'
            or artifact.get('schema_version') != 'video_agent.reference_analysis/v1'
            or artifact.get('analysis_task_id') != job['task_id'] or artifact.get('analysis_revision') != 1
            or artifact.get('analysis_job_id') != job['id']
            or any(obj.get('research_ref_id') != f"analysis_{job['task_id']}_r1"
                   or obj.get('media_ownership') != 'external_reference_only'
                   or obj.get('platform') != 'bilibili' for obj in (result, artifact))):
        raise ValueError('Wrong original reference analysis archive')
    shots, facts, preview = artifact.get('shots'), artifact.get('observed_shots'), result.get('shots_preview')
    if (not all(isinstance(items, list) and 1 <= len(items) <= job['max_shots']
                and all(isinstance(s, dict) and s for s in items) for items in (shots, facts, preview))
            or not len(shots) == len(facts) == len(preview)
            or any(not any(isinstance(v,str) and v.strip() for k,v in s.items() if k != 'shot_id')
                   for s in facts)
            or any(not {'shot_id','title','duration_sec','motion_primitive','dialogue_suggestion'} <= p.keys()
                   or p['shot_id'] != f'shot_{i:02d}' or p != {k:s.get(k) for k in p}
                   for i,(p,s) in enumerate(zip(preview,shots),1))):
        raise ValueError('Missing or inconsistent original shots')
    path = WORKSPACE + '/' + job['visual_path']
    if match[2]:
        first, last = job['window']
        if (artifact.get('source_video_path') != path or first != 0 or not 0 < last < math.inf
                or any(type(s.get(k)) not in (int,float) for s in facts for k in ('start_sec','end_sec'))
                or any(not first <= s['start_sec'] < s['end_sec'] <= last + .25 for s in facts)):
            raise ValueError('Invalid original video evidence')
    elif (artifact.get('preview_image_path') != path or artifact.get('source_video_path')
          or any('start_sec' in s or 'end_sec' in s for s in facts)):
        raise ValueError('Invalid original keyframe evidence')
    return len(shots)


def verify_files(flow, receipts):
    from shared import db, storyboard_storage
    from shared.objects import ObjectStore, digest
    from shared.runtime_config import value
    job = next(j for j in receipts['jobs'] if j['kind'] == 'reference_analyze')
    step = receipts['analysis_steps'][0]
    with tempfile.TemporaryDirectory(dir=flow.directory) as folder:
        store = ObjectStore()
        def read(key, ref, limit):
            if not 0 < ref['size'] <= limit:
                raise ValueError('Reference evidence exceeds bound')
            path = Path(folder) / key
            storyboard_storage.run(store, 'get', path, ref=ref, deadline=flow.deadline,
                                   purpose='video_analysis_media' if key == 'visual' else 'video_analysis')
            if digest(path) != ref:
                raise ValueError('Reference evidence digest changed')
            if key == 'visual':
                _decode_frame(path, bool(job['video']), flow.deadline)
                return
            return json.loads(path.read_bytes())
        record = read('candidate', job['record'], MAX_RECORD)
        _candidate(job, record)
        read('visual', job['visual'], min(value('MAX_UPLOAD_BYTES'),MAX_VIDEO))
        result = read('result', step['result'], value('VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES'))
        artifact = read('artifact', step['artifact'], value('VIDEO_ANALYSIS_ARTIFACT_BYTES'))
        shots = verify_content(job, record, result, artifact)
        calls = [m for m in receipts['models'] if m['job_id'] == job['id']]
        if ((len(calls) == 1 and shots != calls[0]['shots'])
                or (len(calls) > 1 and len(artifact.get('segment_summaries', [])) != len(calls))):
            raise ValueError('Original model calls and analysis disagree')
    return {'snapshot':db.fingerprint(receipts), 'shots':shots, 'visual':'video' if job['video'] else 'keyframes'}
