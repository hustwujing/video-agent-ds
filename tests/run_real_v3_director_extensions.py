"""No-mock V3 director routing, native QC and exact-reference video audit."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

from shared import db,library_paths,materials,media,workspace_projection
from shared.business import run_cli
from shared.objects import ObjectStore
from shared.settings import DATA
from run_real_material_shoot import cleanup,create_case,select_items
from director_seed_journal import SeedJournal
from user_case_journal import wall_deadline
from run_real_user_chaos_matrix import Client,database_rows,public_text
import owned_case_cleanup


TIMEOUT=int(os.getenv('XIAOBAI_REAL_USER_TIMEOUT','420'))


def emit(name,*,capture=None,**evidence):
    value={'case':name,'passed':True,**evidence}
    if capture:
        capture.finish_flow(value)
    print(json.dumps(value,ensure_ascii=False),flush=True)
    return value


class SeedHandoff:
    """Private immutable fixture identity, never authority to revive a lease."""
    NAMES={'identity','handoff-intent','handoff-complete','delete-intent','delete-receipt'}

    def __init__(self,case):
        if (not owned_case_cleanup.valid(case) or case['username']!='real-material-'+case['uid'][:12]
                or any(not isinstance(case.get(k),str) or not owned_case_cleanup.ID.fullmatch(case[k])
                       for k in ('tid','lease'))):
            raise ValueError('Invalid original seed identity')
        root=DATA/'real-machine-results';root.mkdir(parents=True,exist_ok=True)
        self.path=Path(tempfile.mkdtemp(prefix='v3-director-handoff-',dir=root))
        self.identity={k:case[k] for k in ('uid','cid','tid','lease','username')}
        self.save('identity',self.identity)
        self._sync(root)

    @staticmethod
    def _sync(path):
        fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)

    def save(self,name,value):
        if name not in self.NAMES:raise ValueError('Unknown handoff record')
        body=(json.dumps(value,ensure_ascii=False,sort_keys=True)+'\n').encode()
        if len(body)>4096:raise ValueError('Handoff record exceeds byte limit')
        fd=os.open(self.path/(name+'.json'),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'wb') as stream:
            stream.write(body);stream.flush();os.fsync(stream.fileno())
        self._sync(self.path)

    def load(self,name):
        if name not in self.NAMES:raise ValueError('Unknown handoff record')
        directory=self.path.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_mode&0o077:
            raise ValueError('Handoff directory is not private')
        fd=os.open(self.path/(name+'.json'),os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077 or info.st_size>4096:
                raise ValueError('Handoff record is not bounded private data')
            return json.loads(stream.read(4097))

    def verify(self,case):
        if self.load('identity')!={k:case.get(k) for k in self.identity}:
            raise ValueError('Original handoff identity changed')


def preallocate_seed_case():
    journal=SeedJournal();case={**journal.original,'_seed':journal}
    # Both identity journals precede SQL creation, including failures in fsync.
    case['_handoff']=SeedHandoff(case)
    print(json.dumps({'event':'real_case.seed_journal','conversation_id':case['cid'],
                      'path':str(journal.path)},sort_keys=True),flush=True)
    return case


def create_seed_case(case):
    journal=case['_seed'];journal.verify(case);items=select_items()
    journal.perform('create_fixture',{'identity':journal.original,'material_items':items},
                    lambda:create_case(items,original_identity=journal.original),lambda value:value)
    return case


def prepare_huaqiang_case(case):
    case['_seed'].verify(case)
    return case['_seed'].perform('prepare_workspace',{'blueprint':'bp_huaqiang_maigua',
        'variant':'original_dub_swap','slots':{'Slot_Buyer':'char_doubao','Slot_Seller':'char_dafeiyu'}},
        lambda:_prepare_huaqiang_case(case),lambda value:{'run_id':value[1]})


def seed_review_take(workspace, state, shot):
    """Stage the immutable shot as a review fixture, without creating a provider receipt."""
    import shutil
    from shared import direct_takes
    from shared.business import checked_id
    from shared.objects import digest

    source = Path(shot['source_clip_local'])
    if (shot.get('shot_id') != 'shot_03' or shot.get('takes') or not source.is_file()
            or source.suffix.lower() != '.mp4' or not 0 < source.stat().st_size <= 50_000_000):
        raise RuntimeError('Expected the bounded original third clip without any Takes')
    ref = digest(source)
    key, take = direct_takes._record(checked_id(state['run_id']), 'shot_03', 1, 'mp4', db.ident(),
                                     'fixture', 'fixture', '原片审片测试样本', ref)
    path = workspace / key
    path.parent.mkdir(parents=True, exist_ok=True)
    with source.open('rb') as src, path.open('xb') as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
    if digest(path) != ref:
        raise RuntimeError('The fixture changed during staging')
    # Portable snapshotting rewrites this path in both the selected Take and the shot.
    take['local_path'] = str(path)
    direct_takes._activate(shot, 'video', take)
    return key


def _prepare_huaqiang_case(case):
    store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        plan=run_cli(['plan-init','--blueprint','bp_huaqiang_maigua','--variant','original_dub_swap',
            '--slots-json','{"Slot_Buyer":"char_doubao","Slot_Seller":"char_dafeiyu"}',
            '--enable-audio','true','--aspect-ratio','16:9','--hook-title','V3 导演扩展真机'],workspace)
        state_path=workspace/'runs'/plan['run_id']/'run_state.json';state=json.loads(state_path.read_text())
        shot=next(item for item in state['video_shots'] if item['shot_id']=='shot_03')
        if not shot.get('source_clip_local') or not Path(shot['source_clip_local']).is_file():raise RuntimeError('shot_03 source is unavailable')
        key = seed_review_take(workspace, state, shot)
        state_path.write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n')
        manifest=store.snapshot(workspace,portable=True)
        from shared.workspace import video_names
        if video_names(workspace, manifest, state, 'shot_03') != {key}:
            raise RuntimeError('Review Take failed workspace verification')
    with db.tx() as cur:
        parent=db.fence(cur,case['cid'],case['lease'])
        if (parent['owner_id']!=case['uid'] or parent.get('director_turn_id')!=case['tid']
                or parent.get('director_cancel_requested')):raise RuntimeError('Original seed no longer owns workspace')
        cur.execute('SELECT status,cancel_requested FROM turns FORCE INDEX(uk_turn_id) '
                    'WHERE id=%s AND conversation_id=%s AND owner_id=%s AND is_deleted=0 LIMIT 1 FOR UPDATE',
                    (case['tid'],case['cid'],case['uid']))
        turn=cur.fetchone()
        if not turn or turn['status']!='running' or turn['cancel_requested'] is not None:
            raise RuntimeError('Original seed is cancelled or no longer running')
        cur.execute('UPDATE conversations FORCE INDEX(uk_conversation_id) SET workspace=%s,active_run=%s '
                    'WHERE id=%s AND owner_id=%s AND lease=%s AND lease_until>NOW(6) '
                    'AND director_turn_id=%s AND director_cancel_requested IS NULL AND is_deleted=0',
                    (db.encode(manifest),plan['run_id'],case['cid'],case['uid'],case['lease'],case['tid']))
        if cur.rowcount!=1:raise RuntimeError('Original workspace commit lost seed authority')
        workspace_projection.replace(cur,case['cid'],manifest)
    return case,plan['run_id']


def finish_seed(case):
    journal=case['_handoff'];journal.verify(case)
    journal.save('handoff-intent',{'uid':case['uid'],'cid':case['cid'],'tid':case['tid']})
    with db.tx() as cur:
        cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL '
                    'WHERE id=%s AND owner_id=%s AND lease=%s AND lease_until>NOW(6) '
                    'AND director_turn_id=%s AND director_cancel_requested IS NULL AND is_deleted=0',
                    (case['cid'],case['uid'],case['lease'],case['tid']))
        if cur.rowcount!=1:raise RuntimeError('Original seed lease no longer owns conversation')
        cur.execute("UPDATE turns FORCE INDEX(uk_turn_id) SET status='completed',mtime=NOW(6) WHERE id=%s AND conversation_id=%s "
                    "AND owner_id=%s AND status='running' AND cancel_requested IS NULL AND is_deleted=0",(case['tid'],case['cid'],case['uid']))
        if cur.rowcount!=1:raise RuntimeError('Original seed turn no longer running')
        materials.release(cur,'turn',case['tid'])
    journal.save('handoff-complete',{'tid':case['tid'],'seed_released':True})


def handoff_cleanup_state(case):
    """Read bounded original fixture facts. API deletion rechecks active work atomically."""
    from shared import discovery_models
    with db.tx() as cur:
        cur.execute('SELECT owner_id,is_deleted,lease,director_turn_id FROM conversations WHERE id=%s LIMIT 1',(case['cid'],))
        parent=cur.fetchone()
        if not parent or parent['owner_id']!=case['uid']:return 'fixture_identity'
        cur.execute('SELECT conversation_id,owner_id,status FROM turns WHERE id=%s LIMIT 1',(case['tid'],))
        seed=cur.fetchone()
        if not seed or seed['conversation_id']!=case['cid'] or seed['owner_id']!=case['uid'] or seed['status']!='completed':
            return 'seed_handoff_unconfirmed'
        if parent['lease'] or parent['director_turn_id']:return 'director_unfinished'
        if discovery_models.unresolved_for_conversation(cur,case['cid']):return 'model_unresolved'
        cur.execute("SELECT id,status,phase FROM media_jobs FORCE INDEX(ix_media_conversation) "
                    "WHERE conversation_id=%s ORDER BY is_deleted,run_id,status,id LIMIT 5",(case['cid'],))
        jobs=cur.fetchall()
        if len(jobs)>4:return 'fixture_job_bound'
        if any(row['status'] in {'queued','running'} or row['phase']=='cleanup' for row in jobs):return 'media_unfinished'
        if jobs:
            ids=tuple(row['id'] for row in jobs)
            cur.execute("SELECT id FROM sandbox_allocation_attempts FORCE INDEX(uk_allocation_attempt) "
                        "WHERE job_id IN %s AND state IN ('active','retiring') LIMIT 1",(ids,))
            if cur.fetchone():return 'sandbox_unresolved'
            cur.execute("SELECT id FROM model_gateway_requests FORCE INDEX(ix_gateway_job_state) "
                        "WHERE job_id IN %s AND state IN ('started','unknown') LIMIT 1",(ids,))
            if cur.fetchone():return 'sandbox_model_unresolved'
        # Exact fixture history cap, including archived requests; no all-user scan.
        cur.execute('SELECT state FROM director_model_requests FORCE INDEX(ix_director_model_delete) '
                    'WHERE conversation_id=%s ORDER BY is_deleted,id LIMIT 65',(case['cid'],))
        models=cur.fetchall()
        if len(models)>64:return 'fixture_model_bound'
        if any(row['state'] in {'started','unknown'} for row in models):return 'director_model_unresolved'
        return 'already_deleting' if parent['is_deleted'] else 'ready'


def _cleanup_seed_case(case):
    """Only these handed-off fixtures use the normal owner-scoped delete path."""
    if not case:return True
    original_failure=sys.exc_info()[0] is not None
    result={'cleanup_complete':False,'conversation_id':case.get('cid'),'owner_id':case.get('uid'),
            'seed_turn_id':case.get('tid'),'reason':'handoff_unknown'}
    if '_handoff' not in case:
        result['reason']='seed_journal_unavailable'
        return owned_case_cleanup.report(result,original_failure=original_failure)
    try:
        journal=case['_handoff'];journal.verify(case)
        try:intent=journal.load('handoff-intent')
        except FileNotFoundError:intent=None
        if intent is None:return cleanup(case)
        if intent!={k:case[k] for k in ('uid','cid','tid')}:raise ValueError('Handoff intent identity changed')
        state=handoff_cleanup_state(case)
        if state not in {'ready','already_deleting'}:result['reason']=state
        else:
            def request_delete():
                # A lost DELETE response is not permission to submit a new DELETE.
                journal.save('delete-intent',{'uid':case['uid'],'cid':case['cid'],'tid':case['tid']})
                from api.studio import delete_conversation
                from fastapi import HTTPException
                try:delete_conversation(case['cid'],case['uid']);status=200
                except HTTPException as error:status=error.status_code
                journal.save('delete-receipt',{'http_status':status})
                return status
            if state=='ready' and (journal.path/'delete-intent.json').exists():
                result['reason']='original_delete_unconfirmed'
            else:
                result=owned_case_cleanup.finish(case,request_delete=request_delete if state=='ready' else None,
                                                 session_revoked=True)
    except Exception as error:
        result.update(reason='cleanup_unknown',error_type=type(error).__name__)
    # No real HTTP session was created by create_case; retain everything on doubt.
    return owned_case_cleanup.report(result,original_failure=original_failure)


def cleanup_seed_case(case):
    journal=(case or {}).get('_seed')
    if journal is None:return _cleanup_seed_case(case)
    original_failure=sys.exc_info()[0] is not None
    try:
        journal.verify(case)
        if journal.blocked:raise RuntimeError('original_seed_operation_unconfirmed')
        with wall_deadline(min(300,journal.remaining())):
            result=_cleanup_seed_case(case)
        journal.cleaned(result)
        return result
    except owned_case_cleanup.CleanupIncomplete as error:
        try:
            journal.cleaned(False)
        except Exception as journal_error:
            raise error from journal_error
        raise
    except BaseException as error:
        result={'cleanup_complete':False,'conversation_id':case['cid'],'owner_id':case['uid'],
                'seed_turn_id':case['tid'],'reason':'original_seed_operation_unconfirmed' if journal.blocked else
                'seed_cleanup_unconfirmed','error_type':type(error).__name__}
        try:journal.cleaned(False)
        except BaseException:pass
        if not original_failure and not isinstance(error,Exception):raise
        return owned_case_cleanup.report(result,original_failure=original_failure)


def recorded_handoff(case):
    return case['_seed'].perform('handoff_seed',{key:case[key] for key in ('uid','cid','tid','lease')},
        lambda:finish_seed(case),lambda _:{'tid':case['tid'],'seed_released':True})


def enqueue_seed_user(case,prefix,text):
    request=prefix+'-'+db.ident()[:12];dedupe='user:'+request;payload={'text':text}
    def submit():
        with db.tx() as cur:return db.enqueue(cur,case['cid'],dedupe,'user',payload)
    return case['_seed'].perform('enqueue_user',{'cid':case['cid'],'dedupe_key':dedupe,'source':'user','payload':payload},
        submit,lambda tid:{'turn_id':tid})


def submit_seed_video(case,run_id):
    args={'source':'shot_03','mode':'qc_audit','expected_character_count':2,'title':'精确参考图视频验收'}
    original={'cid':case['cid'],'turn_id':case['tid'],'lease':case['lease'],'kind':'video_read','run_id':run_id,
              'args':args,'dedupe_key':db.fingerprint([case['tid'],'video_read',run_id,args])}
    return case['_seed'].perform('submit_video_read',original,
        lambda:media.submit(case['cid'],case['lease'],case['tid'],'video_read',run_id,args),lambda value:value)


def wait_conversation(case,*,require_job=True):
    deadline=time.monotonic()+min(TIMEOUT,case['_seed'].remaining());seen=False;quiet=0
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT pk_id,id,turn_id,status,kind,phase FROM media_jobs FORCE INDEX(ix_media_conversation) '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY run_id,status,id LIMIT 5',(case['cid'],));jobs=list(cur.fetchall())
            cur.execute('SELECT id,status,source FROM turns FORCE INDEX(ix_turn_conversation) '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 65',(case['cid'],));turns=list(cur.fetchall())
        if len(jobs)>4 or len(turns)>64:raise RuntimeError('Original seed history exceeds bounded fixture scope')
        jobs.sort(key=lambda item:item['pk_id'])
        seen=seen or bool(jobs)
        active=any(row['status'] in {'queued','running'} for row in [*jobs,*turns])
        # A terminal sandbox job can still hold its allocation after the director callback.
        if (seen or not require_job) and not active and all(row['phase'] != 'cleanup' for row in jobs):
            quiet+=1
            if quiet>=2:return turns,jobs
        else:quiet=0
        time.sleep(min(1,case['_seed'].remaining()))
    raise TimeoutError('V3 director extension case did not become idle')


def wait_seed_job(case,jid):
    deadline=time.monotonic()+min(TIMEOUT,case['_seed'].remaining())
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,turn_id,kind,status,OCTET_LENGTH(result) AS result_bytes,'
                        'CASE WHEN OCTET_LENGTH(result)<=262144 THEN result ELSE NULL END AS result '
                        'FROM media_jobs FORCE INDEX(uk_media_id) WHERE id=%s AND is_deleted=0 LIMIT 1',(jid,))
            row=cur.fetchone()
        if not row or (row['conversation_id'],row['turn_id'],row['kind'])!=(case['cid'],case['tid'],'video_read'):
            raise RuntimeError('Original video review identity no longer matches')
        if (row['result_bytes'] or 0)>262144:raise RuntimeError('Original video review result exceeds byte limit')
        row['result']=db.decode(row['result'])
        if row['status'] in {'completed','failed','cancelled'}:return row
        time.sleep(min(1,case['_seed'].remaining()))
    raise TimeoutError('Original video review did not reach terminal state')


def verify_audit_origin(case,job):
    journal=case['_seed']
    journal.verify(case)
    operations=journal.state['operations']
    if (journal.blocked or [item['operation'] for item in operations]!=
            ['create_fixture','prepare_workspace','submit_video_read','handoff_seed']
            or any(item['state']!='received' for item in operations)):
        raise RuntimeError('Original audit operation sequence is incomplete or ambiguous')
    _,workspace,submitted,handoff=operations
    args=submitted['arguments']
    if (not args.get('run_id') or args['run_id']!=workspace['receipt']['run_id']
            or (args['cid'],args['lease'],args['turn_id'],args['kind'])!=
               (case['cid'],case['lease'],case['tid'],'video_read')
            or (job['turn_id'],job['id'],job['kind'],job['status'])!=
               (case['tid'],submitted['receipt']['job_id'],'video_read','completed')
            or handoff['receipt']!={'tid':case['tid'],'seed_released':True}):
        raise RuntimeError('Video audit does not match original submission and handoff')


def callback_receipt(case,job,*,images=False,direct_audit=False):
    if direct_audit:
        verify_audit_origin(case,job)
    else:
        operation=next(item for item in case['_seed'].state['operations'] if item['operation']=='enqueue_user')
        if job['turn_id']!=operation['receipt']['turn_id']:raise RuntimeError('Media job belongs to another original turn')
    with db.tx() as cur:
        cur.execute('SELECT id,owner_id,source,status,origin_turn_id,'
                    "JSON_UNQUOTE(JSON_EXTRACT(payload,'$.job_id')) AS job_id "
                    'FROM turns FORCE INDEX(uk_turn_dedupe) WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0 LIMIT 1',
                    (case['cid'],'media:'+job['id']))
        callback=cur.fetchone()
        if (not callback or callback['owner_id']!=case['uid'] or callback['source']!='media' or callback['status']!='completed'
                or callback['origin_turn_id']!=job['turn_id'] or callback['job_id']!=job['id']):
            raise RuntimeError('Original media callback identity is missing or mismatched')
        cur.execute("SELECT seq,turn_id FROM conversation_events FORCE INDEX(ix_event_ref) WHERE conversation_id=%s "
                    "AND ref_type='job' AND ref_id=%s AND is_deleted=0 AND kind='job.completed' ORDER BY seq LIMIT 2",
                    (case['cid'],job['id']))
        completed=list(cur.fetchall())
        if len(completed)!=1 or completed[0]['turn_id']!=job['turn_id']:
            raise RuntimeError('Original media completion event is missing or duplicated')
        cur.execute("SELECT CASE WHEN JSON_TYPE(JSON_EXTRACT(payload,'$.text'))='STRING' "
                    "THEN CHAR_LENGTH(TRIM(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.text')))) ELSE 0 END AS chars "
                    "FROM conversation_events FORCE INDEX(ix_event_turn_kind) WHERE conversation_id=%s "
                    "AND turn_id=%s AND is_deleted=0 AND kind='assistant.message' AND seq>%s ORDER BY seq LIMIT 1",
                    (case['cid'],callback['id'],completed[0]['seq']))
        message=cur.fetchone()
        summary=message['chars'] if message else 0
        cur.execute('SELECT OCTET_LENGTH(checkpoint) AS checkpoint_bytes,'
                    'CASE WHEN OCTET_LENGTH(checkpoint)<=262144 THEN checkpoint ELSE NULL END AS checkpoint '
                    'FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0 LIMIT 1',(case['cid'],case['uid']))
        parent=cur.fetchone()
        if not parent or (parent['checkpoint_bytes'] or 0)>262144:raise RuntimeError('Original checkpoint is absent or exceeds byte bound')
        checkpoint=db.decode(parent['checkpoint']);image_count=0
        if images:
            cur.execute('SELECT id,media_type FROM assets FORCE INDEX(ix_asset_conversation_id) '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 65',(case['cid'],))
            assets=list(cur.fetchall())
            if len(assets)>64:raise RuntimeError('Original seed asset history exceeds fixture bound')
            image_count=sum(str(item['media_type']).startswith('image/') for item in assets)
    return summary,checkpoint,image_count


def review_stages(case,jid):
    with db.tx() as cur:
        cur.execute("SELECT LEFT(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.stage')),128) AS stage,"
                    "OCTET_LENGTH(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.stage'))) AS stage_bytes FROM conversation_events "
                    "FORCE INDEX(ix_event_ref) WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s "
                    "AND is_deleted=0 AND kind='job.progress' ORDER BY seq LIMIT 129",(case['cid'],jid))
        rows=list(cur.fetchall())
    if len(rows)>128 or any((item['stage_bytes'] or 0)>128 for item in rows):
        raise RuntimeError('Original review progress exceeds bounded fixture scope')
    return [item['stage'] for item in rows]


def director_native_tool_first(*,capture=None):
    client=Client().start('v3-native-tool-first')
    try:
        client.message('我想拍华强买瓜。请先检查素材馆，只告诉我有没有现成方案和大致结构；不要联网，不要建立方案，也不要提交任何生成。','native-'+db.ident()[:12])
        client.wait_idle(TIMEOUT);turns,jobs,_=database_rows(client);text=public_text(client.events())
        if turns[-1]['status']!='completed' or jobs:raise RuntimeError('local catalog question created background work')
        if '华强' not in text or not any(word in text for word in ('现成','方案','8','八')):raise RuntimeError('director did not return the local blueprint summary')
        evidence=dict(conversation_id=client.cid,jobs=0,visible_chars=len(text))
        if capture:capture.record(client.cid,turns,jobs,len(text))
    finally:cleaned=client.cleanup()
    return emit('director_native_tool_first',capture=capture,cleanup_complete=cleaned,**evidence)


def director_extract_qc_continuation(*,capture=None):
    case=None
    try:
        case=preallocate_seed_case();create_seed_case(case);case,run_id=prepare_huaqiang_case(case);recorded_handoff(case)
        enqueue_seed_user(case,'qc','请从当前方案 shot_03 抽几帧做成联系表给我看。使用现成的镜头抽帧能力，不要写自定义代码。')
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['extract_qc'] or jobs[0]['status']!='completed':raise RuntimeError('director did not use the native extract_qc tool: '+repr(jobs))
        summary,checkpoint,images=callback_receipt(case,jobs[0],images=True)
        if not summary or not checkpoint or not images:raise RuntimeError('QC result did not resume and summarize the original session')
        evidence=dict(conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],images=images,media_callback=True)
        if capture:
            capture.record(case['cid'],[r for r in turns if r['id']!=case['tid']],jobs,summary)
    finally:cleaned=cleanup_seed_case(case)
    return emit('director_extract_qc_continuation',capture=capture,cleanup_complete=cleaned,**evidence)


def exact_reference_video_audit(*,capture=None):
    case=None
    try:
        case=preallocate_seed_case();create_seed_case(case);case,run_id=prepare_huaqiang_case(case)
        result=submit_seed_video(case,run_id)
        recorded_handoff(case);row=wait_seed_job(case,result['job_id'])
        # video_read always schedules a director receipt. Wait for that receipt
        # before deleting the owned test conversation and its queue projection.
        turns,jobs=wait_conversation(case)
        if row['status']!='completed':raise RuntimeError('Original video audit terminal status: '+str(row['status']))
        report=row['result'] or {};errors=report.get('engine_errors') or []
        if (not isinstance(errors,list) or len(errors)>64 or any(not isinstance(item,str) or len(item)>2048 for item in errors)
                or not isinstance(report.get('engine'),str) or len(report['engine'])>128):
            raise RuntimeError('Original review report has invalid bounded engine fields')
        if any('Blocked local' in item or '参考图未附带' in item or "has no attribute 'get'" in item for item in errors):
            raise RuntimeError('exact reference audit rejected a valid package; engine_error_count='+str(len(errors)))
        if not str(report.get('engine') or '').endswith(':decision_rubric'):raise RuntimeError('decision rubric did not complete')
        stages=review_stages(case,result['job_id'])
        repeated={stage:stages.count(stage) for stage in ('video_preparing','video_analyzing','video_inference','video_reviewing') if stages.count(stage)>1}
        if repeated:raise RuntimeError('video audit repeated a full VLM phase cycle: '+repr(repeated))
        evidence=dict(conversation_id=case['cid'],job_id=result['job_id'],engine=report['engine'],engine_errors=len(errors),stages=stages)
        if capture:
            if len(jobs)!=1 or jobs[0]['id']!=result['job_id']:
                raise RuntimeError('Expected only the original video audit job')
            summary,_,_=callback_receipt(case,jobs[0],direct_audit=True)
            if not summary:raise RuntimeError('Missing visible response to the original video audit')
            capture.record(case['cid'],[r for r in turns if r['id']!=case['tid']],jobs,summary)
    finally:cleaned=cleanup_seed_case(case)
    return emit('exact_reference_video_audit',capture=capture,cleanup_complete=cleaned,**evidence)


def director_agent_custom_work_continuation(*,capture=None):
    case=None
    try:
        case=preallocate_seed_case();create_seed_case(case);case,run_id=prepare_huaqiang_case(case);recorded_handoff(case)
        enqueue_seed_user(case,'edit','请让沙箱 Agent 核验自己的 Python 和 FFmpeg 环境并返回文字报告，无需处理文件。你只交代目标，由它自行实现。')
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['agent_edit'] or jobs[0]['status']!='completed':raise RuntimeError('director did not delegate custom work to the sandbox Agent: '+repr(jobs))
        summary,checkpoint,_=callback_receipt(case,jobs[0])
        if not summary or not checkpoint:raise RuntimeError('sandbox Agent did not resume the latest director session')
        evidence=dict(conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],media_callback=True)
        if capture:
            capture.record(case,turns,jobs)
    finally:cleaned=cleanup_seed_case(case)
    return emit('director_agent_custom_work_continuation',capture=capture,cleanup_complete=cleaned,**evidence)


CASES={fn.__name__:fn for fn in (director_native_tool_first,director_extract_qc_continuation,
    exact_reference_video_audit,director_agent_custom_work_continuation)}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--case',choices=sorted(CASES),required=True)
    parser.add_argument('--process-log',action='append',default=[])
    parser.add_argument('--capture-dir',type=Path)
    args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('Set XIAOBAI_RUN_REAL_USER_CHAOS=1 for real DSH/VLM cases')
    capture=None
    if args.process_log or args.capture_dir:
        from director_flow_capture import DirectorCapture, ROUTES
        from real_edit_acceptance import log_argument
        from seeded_edit_capture import SELECTOR, SeededEditCapture
        if not args.process_log or not args.capture_dir or args.case not in (*ROUTES, SELECTOR):
            parser.error('Director evidence requires service logs, a new capture directory and a supported case')
        cls = SeededEditCapture if args.case == SELECTOR else DirectorCapture
        capture=cls([log_argument(raw) for raw in args.process_log],args.capture_dir,args.case)
        capture.preflight()
    try:
        with wall_deadline(1800):
            CASES[args.case](capture=capture) if capture else CASES[args.case]()
    finally:
        if capture and not capture.finished:
            try:capture.capture.finish(directory=capture.directory)
            except Exception as error:
                print(json.dumps({'event':'real_case.capture_failed','error_type':type(error).__name__}),flush=True)


if __name__=='__main__':main()
