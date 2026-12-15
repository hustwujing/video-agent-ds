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
from run_real_material_shoot import cleanup,create_case,select_items,wait_job
from run_real_user_chaos_matrix import Client,database_rows,public_text
import owned_case_cleanup


TIMEOUT=int(os.getenv('XIAOBAI_REAL_USER_TIMEOUT','420'))


def emit(name,**evidence):
    value={'case':name,'passed':True,**evidence};print(json.dumps(value,ensure_ascii=False),flush=True);return value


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


def create_seed_case():
    case=create_case(select_items())
    # Keep exact identities observable even if local evidence persistence fails.
    print(json.dumps({'event':'real_case.seed_created',**{k:case[k] for k in ('uid','cid','tid')}},sort_keys=True),flush=True)
    return case


def prepare_huaqiang_case(case):
    # The caller owns case before any journal/disk operation can fail.
    case['_handoff']=SeedHandoff(case)
    print(json.dumps({'event':'real_case.seed_journal','conversation_id':case['cid'],
                      'path':str(case['_handoff'].path)},sort_keys=True),flush=True)
    store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        plan=run_cli(['plan-init','--blueprint','bp_huaqiang_maigua','--variant','original_dub_swap',
            '--slots-json','{"Slot_Buyer":"char_doubao","Slot_Seller":"char_dafeiyu"}',
            '--enable-audio','true','--aspect-ratio','16:9','--hook-title','V3 导演扩展真机'],workspace)
        state_path=workspace/'runs'/plan['run_id']/'run_state.json';state=json.loads(state_path.read_text())
        shot=next(item for item in state['video_shots'] if item['shot_id']=='shot_03')
        if not shot.get('source_clip_local') or not Path(shot['source_clip_local']).is_file():raise RuntimeError('shot_03 source is unavailable')
        # Use the immutable source clip as a deterministic generated-take fixture.
        # This tests exact references and orchestration without paid generation.
        shot['generated_local_path']=shot['source_clip_local'];shot['status']='completed'
        state_path.write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n')
        manifest=store.snapshot(workspace,portable=True)
    with db.tx() as cur:
        cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',
                    (db.encode(manifest),plan['run_id'],case['cid']))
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


def cleanup_seed_case(case):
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


def wait_conversation(case,*,require_job=True):
    deadline=time.monotonic()+TIMEOUT;seen=False;quiet=0
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute("SELECT status,kind FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id",(case['cid'],));jobs=cur.fetchall()
            cur.execute("SELECT status,source FROM turns WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id",(case['cid'],));turns=cur.fetchall()
        seen=seen or bool(jobs)
        active=any(row['status'] in {'queued','running'} for row in [*jobs,*turns])
        if (seen or not require_job) and not active:
            quiet+=1
            if quiet>=2:return turns,jobs
        else:quiet=0
        time.sleep(1)
    raise TimeoutError('V3 director extension case did not become idle')


def director_native_tool_first():
    client=Client().start('v3-native-tool-first')
    try:
        client.message('我想拍华强买瓜。请先检查素材馆，只告诉我有没有现成方案和大致结构；不要联网，不要建立方案，也不要提交任何生成。','native-'+db.ident()[:12])
        client.wait_idle(TIMEOUT);turns,jobs,_=database_rows(client);text=public_text(client.events())
        if turns[-1]['status']!='completed' or jobs:raise RuntimeError('local catalog question created background work')
        if '华强' not in text or not any(word in text for word in ('现成','方案','8','八')):raise RuntimeError('director did not return the local blueprint summary')
        evidence=dict(conversation_id=client.cid,jobs=0,visible_chars=len(text))
    finally:client.cleanup()
    return emit('director_native_tool_first',**evidence)


def director_extract_qc_continuation():
    case=None
    try:
        case=create_seed_case();case,run_id=prepare_huaqiang_case(case);finish_seed(case)
        with db.tx() as cur:
            request='qc-'+db.ident()[:12]
            db.enqueue(cur,case['cid'],'user:'+request,'user',{'text':'请从当前方案 shot_03 抽几帧做成联系表给我看。使用现成的镜头抽帧能力，不要写自定义代码。'})
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['extract_qc'] or jobs[0]['status']!='completed':raise RuntimeError('director did not use the native extract_qc tool: '+repr(jobs))
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' AND ref_type='job' AND ref_id=(SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='extract_qc' AND is_deleted=0 ORDER BY pk_id DESC LIMIT 1) ORDER BY seq DESC LIMIT 1",(case['cid'],case['cid']));completed=cur.fetchone()
            cur.execute("SELECT e.seq FROM conversation_events e JOIN turns t ON t.id=e.turn_id WHERE e.conversation_id=%s AND e.kind='assistant.message' AND t.source='media' AND e.seq>%s ORDER BY e.seq LIMIT 1",(case['cid'],completed['seq']));summary=cur.fetchone()
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(case['cid'],));checkpoint=db.decode(cur.fetchone()['checkpoint'])
            cur.execute("SELECT COUNT(*) n FROM assets WHERE conversation_id=%s AND media_type LIKE 'image/%%' AND is_deleted=0",(case['cid'],));images=cur.fetchone()['n']
        if not summary or not checkpoint or not images:raise RuntimeError('QC result did not resume and summarize the original session')
        evidence=dict(conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],images=images,media_callback=True)
    finally:cleanup_seed_case(case)
    return emit('director_extract_qc_continuation',**evidence)


def exact_reference_video_audit():
    case=None
    try:
        case=create_seed_case();case,run_id=prepare_huaqiang_case(case)
        result=media.submit(case['cid'],case['lease'],case['tid'],'video_read',run_id,
                            {'source':'shot_03','mode':'qc_audit','expected_character_count':2,'title':'精确参考图视频验收'})
        finish_seed(case);row=wait_job(result['job_id'],TIMEOUT)
        if row['status']!='completed':raise RuntimeError('video audit failed: '+json.dumps(row.get('result'),ensure_ascii=False)[:1000])
        # video_read always schedules a director receipt. Wait for that receipt
        # before deleting the owned test conversation and its queue projection.
        wait_conversation(case)
        report=row['result'] or {};errors=report.get('engine_errors') or []
        if any('Blocked local' in item or '参考图未附带' in item or "has no attribute 'get'" in item for item in errors):
            raise RuntimeError('exact reference audit rejected a valid package: '+repr(errors))
        if not str(report.get('engine') or '').endswith(':decision_rubric'):raise RuntimeError('decision rubric did not complete')
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq",(case['cid'],result['job_id']))
            stages=[(db.decode(item['payload']) or {}).get('stage') for item in cur.fetchall()]
        repeated={stage:stages.count(stage) for stage in ('video_preparing','video_analyzing','video_inference','video_reviewing') if stages.count(stage)>1}
        if repeated:raise RuntimeError('video audit repeated a full VLM phase cycle: '+repr(repeated))
        evidence=dict(conversation_id=case['cid'],job_id=result['job_id'],engine=report['engine'],engine_errors=len(errors),stages=stages)
    finally:cleanup_seed_case(case)
    return emit('exact_reference_video_audit',**evidence)


def director_agent_custom_work_continuation():
    case=None
    try:
        case=create_seed_case();case,run_id=prepare_huaqiang_case(case);finish_seed(case)
        with db.tx() as cur:
            request='edit-'+db.ident()[:12]
            db.enqueue(cur,case['cid'],'user:'+request,'user',{'text':
                '请让沙箱 Agent 核验自己的 Python 和 FFmpeg 环境并返回文字报告，无需处理文件。你只交代目标，由它自行实现。'})
        turns,jobs=wait_conversation(case)
        kinds=[row['kind'] for row in jobs]
        if kinds!=['agent_edit'] or jobs[0]['status']!='completed':raise RuntimeError('director did not delegate custom work to the sandbox Agent: '+repr(jobs))
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' AND ref_type='job' AND ref_id=(SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='agent_edit' AND is_deleted=0 ORDER BY pk_id DESC LIMIT 1) ORDER BY seq DESC LIMIT 1",(case['cid'],case['cid']));completed=cur.fetchone()
            cur.execute("SELECT e.seq FROM conversation_events e JOIN turns t ON t.id=e.turn_id WHERE e.conversation_id=%s AND e.kind='assistant.message' AND t.source='media' AND e.seq>%s ORDER BY e.seq LIMIT 1",(case['cid'],completed['seq']));summary=cur.fetchone()
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(case['cid'],));checkpoint=db.decode(cur.fetchone()['checkpoint'])
        if not summary or not checkpoint:raise RuntimeError('sandbox Agent did not resume the latest director session')
        evidence=dict(conversation_id=case['cid'],run_id=run_id,job_kind=kinds[0],media_callback=True)
    finally:cleanup_seed_case(case)
    return emit('director_agent_custom_work_continuation',**evidence)


CASES={fn.__name__:fn for fn in (director_native_tool_first,director_extract_qc_continuation,
    exact_reference_video_audit,director_agent_custom_work_continuation)}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--case',choices=sorted(CASES),required=True);args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('Set XIAOBAI_RUN_REAL_USER_CHAOS=1 for real DSH/VLM cases')
    if args.case=='director_native_tool_first':
        from user_case_journal import wall_deadline
        with wall_deadline(1800):CASES[args.case]()
    else:CASES[args.case]()


if __name__=='__main__':main()
