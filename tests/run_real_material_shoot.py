"""Paid real-machine material shoot: exact packages -> Plan -> provider -> playable video."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from shared import conversation_deletion,db,library_paths,materials,media,turns,workspace_projection,script_confirmation,generation_scope
from shared.objects import ObjectStore
from shared.settings import DATA
from material_shoot_direct import Unsupported, validate_quote, original_deliveries, source_clip_boundary, settings
from shared.business import run_cli


def require_enabled():
    if os.getenv('XIAOBAI_RUN_PAID_MATERIAL_SHOOT')!='1':
        raise RuntimeError('Set XIAOBAI_RUN_PAID_MATERIAL_SHOOT=1 only for an explicitly authorized paid generation run')
    from shared import direct_channel, direct_runtime
    direct_channel.configure(direct_runtime.load_catalog())


def select_items(wanted=None):
    wanted=wanted or (('shared','platform'),('shared','shared_assets'),('blueprint','bp_huaqiang_maigua'),
                      ('character','char_doubao'),('character','char_dafeiyu'))
    with db.tx() as cur:
        rows=[]
        for kind,identity in wanted:
            field='slug' if kind=='shared' else 'entity_id'
            cur.execute(f'SELECT id,current_version,kind,slug,entity_id FROM material_items WHERE kind=%s AND {field}=%s AND is_deleted=0',(kind,identity))
            row=cur.fetchone()
            if not row:raise RuntimeError('Required material package is unavailable: '+identity)
            rows.append(row)
    return rows


def create_case(items, *, original_identity=None):
    if original_identity is None:
        uid,cid,tid,lease=(db.ident() for _ in range(4));username='real-material-'+uid[:12]
    else:
        from legacy_paid_budget import identity
        original=identity(original_identity)
        uid,cid,tid,lease,username=(original[key] for key in ('uid','cid','tid','lease','username'))
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,username))
        cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until,director_turn_id) "
                    "VALUES(%s,%s,'真机素材拍摄验收',%s,%s,NOW(6)+INTERVAL 1 HOUR,%s)",(cid,uid,'session-'+cid,lease,tid))
        now=int(time.time()*1000)
        cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) "
                    "VALUES(%s,%s,%s,%s,'user',%s,'running',%s,%s)",(tid,cid,uid,'real-material:'+tid,db.encode({'text':'真实素材包单镜拍摄验收'}),tid,now))
        for item in items:
            if item['kind'] not in {'shared'}:materials.pin_current(cur,cid,'turn',tid,item['id'])
        materials.pin_runtime_dependencies(cur,cid,'turn',tid)
    return {'uid':uid,'cid':cid,'tid':tid,'lease':lease,'username':username}


def compile_plan(case):
    store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        plan=run_cli(['plan-init','--blueprint','bp_huaqiang_maigua','--variant','original_dub_swap',
            '--generation-settings-json',db.encode(settings(case)),
            '--slots-json','{"Slot_Buyer":"char_doubao","Slot_Seller":"char_dafeiyu"}',
            '--enable-audio','true','--aspect-ratio','16:9','--hook-title','豆包×大肥鱼·华强买瓜'],workspace)
        shot=next((item for item in plan['video_shots'] if item['shot_id']=='shot_03'),None)
        if not shot or not shot.get('source_clip_local') or not Path(shot['source_clip_local']).is_file():
            raise RuntimeError('Compiled hero shot did not resolve its source clip')
        manifest=store.snapshot(workspace,portable=True)
    with db.tx() as cur:
        cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s AND is_deleted=0',(db.encode(manifest),plan['run_id'],case['cid']))
        workspace_projection.replace(cur,case['cid'],manifest)
    return plan,manifest


def confirm_fixture_script(case,plan,manifest):
    """Explicit stage-test consent; live user-card tests exercise HTTP separately.

    Only the test-owned conversation and its exact current workspace may receive
    this fixture. Never infer consent from a historical plan or source flag.
    """
    def require_owned(cur):
        cur.execute('SELECT owner_id,workspace FROM conversations WHERE id=%s AND lease=%s '
                    'AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE',(case['cid'],case['lease']))
        row=cur.fetchone()
        if not row or row['owner_id']!=case['uid'] or db.fingerprint(db.decode(row['workspace']) or {})!=db.fingerprint(manifest):
            raise RuntimeError('Stage fixture no longer owns the exact plan workspace')
        cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0',(case['uid'],))
        account=cur.fetchone()
        if not account or account['username']!='real-material-'+case['uid'][:12]:
            raise RuntimeError('Creative consent fixture is restricted to its test account')
    with db.tx() as cur:require_owned(cur)
    prepared=script_confirmation.prepare(plan)
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        source=Path(folder)/'run_state.json'
        ObjectStore().get(manifest['runs/'+plan['run_id']+'/run_state.json'],source)
        generation=generation_scope.prepare(json.loads(source.read_text()),manifest)
    with db.tx() as cur:
        require_owned(cur)
        script_confirmation.sync(cur,case['cid'],prepared)
        generation_scope.sync(cur,case['cid'],generation)
        cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s '
                    'AND run_id=%s AND content_hash=%s AND is_deleted=0',
                    (case['cid'],prepared['run_id'],prepared['content_hash']))
        db.event(cur,case['cid'],'test.fixture_script_confirmed',
                 {'run_id':prepared['run_id'],'plan_version':prepared['content_hash']})
    return generation


def submit_direct(case, run_id, args):
    import sys
    from shared.settings import ROOT
    sys.path.insert(0, str(ROOT / 'dsh-worker'))
    from tools import Tools
    from direct_sales import prepare
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder, library_paths.pinned_task('turn',case['tid'],case['cid']):
        host = Tools({'id':case['cid'],'lease':case['lease']}, {'id':case['tid']}, Path(folder), store=ObjectStore())
        return prepare(host, run_id, args, submit=True)


def submit_when_admitted(case, run_id, args):
    """Wait only for explicit transaction rollback; keep the original approval."""
    from shared.admission import Overloaded
    deadline=time.monotonic()+300
    while True:
        try:
            return submit_direct(case, run_id, args)
        except Overloaded:
            # admission.check runs before media insertion/external effects, and
            # db.tx rolls back approval consumption with the rejected attempt.
            remaining=deadline-time.monotonic()
            if remaining<=0:raise
            time.sleep(min(5,remaining))


def generation_approval(case,plan,manifest,phase,shot_ids):
    """Use the actual compiler quote and pending approval; no fixture price guess."""
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
    from tools import Tools
    from shared.workspace import metadata
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder,library_paths.pinned_task('turn',case['tid'],case['cid']):
        workspace=Path(folder)/case['cid'];workspace.mkdir()
        store=ObjectStore();store.hydrate(metadata(manifest),workspace,portable=True)
        context=Tools({'id':case['cid'],'lease':case['lease']},{'id':case['tid']},workspace,store=store)
        context.manifest=manifest
        return context.approval(plan['run_id'],{'phase':phase,'shot_ids':shot_ids,'summary':'已授权的原素材拍摄验收'})


def seed_parent(cur,case):
    """Fence the original artificial owner/turn, never restore its lease."""
    from shared.errors import Cancelled
    parent=db.fence(cur,case['cid'],case['lease'])
    if parent['owner_id']!=case['uid'] or parent.get('director_turn_id')!=case['tid']:
        raise db.LeaseLost()
    if parent.get('director_cancel_requested'):
        raise Cancelled()
    return parent


def complete_seed(case):
    """Parent -> original turn CAS -> material refs, all in one transaction."""
    from shared.errors import Cancelled
    with db.tx() as cur:
        seed_parent(cur,case)
        cur.execute("UPDATE turns FORCE INDEX (uk_turn_id) SET status='completed' WHERE id=%s AND conversation_id=%s "
                    "AND owner_id=%s AND status='running' AND cancel_requested IS NULL AND is_deleted=0",
                    (case['tid'],case['cid'],case['uid']))
        if cur.rowcount!=1:
            raise Cancelled()
        materials.release(cur,'turn',case['tid'])


def submit(case,plan,manifest,shot_id='shot_03',*,replay=False,budget):
    from legacy_paid_budget import PaidInvocation
    if not isinstance(budget,PaidInvocation):raise ValueError('A durable cumulative paid invocation is required')
    shot_ids=[shot_id] if isinstance(shot_id,str) else list(shot_id)
    phase='smoke' if len(shot_ids)==1 else 'batch'
    if budget.report.get('active_case') == 'paid_upload_reshoot':
        from material_shoot_direct import check_reshoot_authorization
        check_reshoot_authorization(budget, case, plan, shot_ids)
    attempt=budget.begin(case,plan['run_id'],manifest,phase,shot_ids)
    confirm_fixture_script(case,plan,manifest)
    from neutral_paid import SCOPES, check_approval
    neutral = budget.report.get('active_case') in SCOPES
    if neutral:
        ids = dict(conversation_id=case['cid'], turn_id=case['tid'], request_id=budget.audit.run_id)
        approval = budget.audit.call(ids, 'generation_approval',
            lambda: generation_approval(case,plan,manifest,phase,shot_ids),
            lambda row: dict(result_category='direct_quote', result_count=len(row['quote']['items'])))
    else:
        approval=generation_approval(case,plan,manifest,phase,shot_ids)
    args={'phase':phase,'shot_ids':shot_ids,'approval_id':approval['approval_id']}
    validate_quote(approval['quote'], plan, shot_ids)
    budget.reserve(attempt,approval,args)
    with db.tx() as cur:
        cur.execute("""SELECT JSON_UNQUOTE(JSON_EXTRACT(scope,'$.quote_digest')) AS quote_digest
                       FROM approvals WHERE id=%s AND conversation_id=%s AND run_id=%s AND phase=%s
                       AND status='pending' AND is_deleted=0 LIMIT 1""",
                    (approval['approval_id'],case['cid'],plan['run_id'],phase))
        row = cur.fetchone()
    if not row or not row.get('quote_digest'):
        raise ValueError('Original direct quote digest is missing')
    digest = row['quote_digest']
    if neutral:
        check_approval(attempt, budget.fixture(case)['neutral'], digest)
    attempt['dedupe_key'] = db.fingerprint(['direct-admission-v1',case['uid'],case['cid'],plan['run_id'],args,digest])
    budget.save()
    from direct_fixture_credits import grant_for_case
    grant_for_case(case['uid'], attempt['reserved_credits'])
    with db.tx() as cur:
        from shared.errors import Cancelled
        seed_parent(cur,case)
        cur.execute("SELECT id FROM turns FORCE INDEX (uk_turn_id) WHERE id=%s AND conversation_id=%s AND owner_id=%s "
                    "AND status='running' AND cancel_requested IS NULL AND is_deleted=0 LIMIT 1 FOR UPDATE",
                    (case['tid'],case['cid'],case['uid']))
        if not cur.fetchone():raise Cancelled()
        cur.execute('SELECT scope,status FROM approvals WHERE id=%s AND conversation_id=%s '
                    'AND run_id=%s AND phase=%s AND is_deleted=0 LIMIT 1 FOR UPDATE',
                    (approval['approval_id'],case['cid'],plan['run_id'],phase))
        row=cur.fetchone()
        if not row or row['status']!='pending':raise ValueError('Original quoted approval is not pending')
        scope=db.decode(row['scope'])
        if (not scope.get('direct_batch') or scope.get('quote_digest')!=digest
                or scope.get('domain')!='video' or scope.get('shot_ids')!=shot_ids):
            raise ValueError('Original quote scope changed')
        generation_scope.require_current(cur,case['cid'],plan['run_id'],scope)
        cur.execute("UPDATE approvals SET status='approved' WHERE id=%s AND conversation_id=%s AND status='pending' AND is_deleted=0",
                    (approval['approval_id'],case['cid']))
        if cur.rowcount!=1:raise RuntimeError('Original approval lost its pending state')
    def original_submit():
        return submit_when_admitted(case,plan['run_id'],args)
    result=budget.audit.submit(case,'submit_when_admitted',original_submit) if budget.audit else original_submit()
    budget.submitted(attempt,result)
    if replay:
        attempt['duplicate_confirmation_intent']=True;budget.save()
        def repeat_confirmation():
            return submit_direct(case, plan['run_id'], args)
        duplicate=budget.audit.submit(case,'submit_direct',repeat_confirmation) if budget.audit else repeat_confirmation()
        if duplicate['job_id']!=result['job_id']:raise RuntimeError('Duplicate confirmation created another media job')
        attempt['duplicate_job_id']=duplicate['job_id'];budget.save()
    complete_seed(case)
    return result['job_id']


def wait_job(jid,timeout):
    deadline=time.monotonic()+timeout;last=None
    while time.monotonic()<deadline:
        with db.tx() as cur:
            cur.execute('SELECT status,phase,COALESCE(OCTET_LENGTH(result),0) AS result_bytes, '
                        'CASE WHEN OCTET_LENGTH(result)<=262144 THEN result ELSE NULL END AS result '
                        'FROM media_jobs FORCE INDEX (uk_media_id) WHERE id=%s AND is_deleted=0 LIMIT 1',(jid,));row=cur.fetchone()
        if not row:raise RuntimeError('Original media job is missing or archived; no replay')
        size=row['result_bytes']
        if type(size) is not int or not 0<=size<=256*1024:
            raise RuntimeError('Original media job result exceeds 256 KiB; retain original identity')
        state=(row['status'],row['phase'])
        if state!=last:print(json.dumps({'job_id':jid,'status':state[0],'phase':state[1]},ensure_ascii=False),flush=True);last=state
        if row['status'] in {'completed','failed','cancelled'}:
            row['result']=db.decode(row['result']) if row['result'] is not None else None;return row
        time.sleep(3)
    raise TimeoutError('Real material shoot did not reach a terminal state')


def verify(case,jid,result,*,expected_entities=(),minimum_packages=1,portrait=None,budget):
    if result['status']!='completed':raise RuntimeError('Real material shoot failed: '+json.dumps(result['result'],ensure_ascii=False)[:2000])
    with db.tx() as cur:
        cur.execute("SELECT item_id,item_version,is_deleted FROM material_task_refs FORCE INDEX (uk_material_task_ref) "
                    "WHERE ref_type='media' AND task_id=%s ORDER BY item_id,item_version LIMIT 65",(jid,));refs=cur.fetchall()
        if len(refs)>64:raise RuntimeError('Original media package count exceeds 64')
        item_ids=tuple(sorted({row['item_id'] for row in refs}))
        items=[]
        if item_ids:
            cur.execute('SELECT id,kind,entity_id FROM material_items FORCE INDEX (PRIMARY) WHERE id IN %s LIMIT 65',(item_ids,))
            items=cur.fetchall()
        indexed={row['id']:row for row in items}
        if len(items)>64 or len(indexed)!=len(items) or set(indexed)!=set(item_ids):
            raise RuntimeError('Original media package identity is missing or duplicated')
        packages=[{'kind':indexed[row['item_id']]['kind'],'entity_id':indexed[row['item_id']]['entity_id'],
                   'item_version':row['item_version']} for row in refs if not row['is_deleted']]
    (asset,receipt), = original_deliveries(budget, case, jid, result['result'])
    kinds={row['kind'] for row in packages};entities={row['entity_id'] for row in packages if row.get('entity_id')}
    if 'blueprint' not in kinds or 'character' not in kinds or len(packages)<minimum_packages:raise RuntimeError('Media task did not inherit the required exact package set')
    if not set(expected_entities)<=entities:raise RuntimeError('Media task exact package set is missing: '+repr(sorted(set(expected_entities)-entities)))
    ffprobe=shutil.which('ffprobe')
    if not ffprobe:raise RuntimeError('ffprobe is required for the paid real-machine case')
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
        from legacy_paid_budget import download_video
        target=Path(folder)/'result.mp4';content=download_video(db.decode(asset['object_ref']),target,budget=budget)
        probe=subprocess.run([ffprobe,'-v','error','-select_streams','v:0','-count_packets','-show_entries',
            'stream=width,height,nb_read_packets:format=duration','-of','json',str(target)],capture_output=True,text=True,timeout=30,check=True)
        info=json.loads(probe.stdout);stream=(info.get('streams') or [{}])[0];duration=float((info.get('format') or {}).get('duration') or 0)
        if duration<=0 or int(stream.get('width') or 0)<=0 or int(stream.get('height') or 0)<=0 or int(stream.get('nb_read_packets') or 0)<=0:
            raise RuntimeError('Generated video is not decodable or has no frames')
        if portrait is True and int(stream['width'])>=int(stream['height']):raise RuntimeError('Expected a portrait V3 result')
        if portrait is False and int(stream['width'])<=int(stream['height']):raise RuntimeError('Expected a landscape V3 result')
    return {**receipt,'conversation_id':case['cid'],'asset_id':asset['id'],'asset_name':asset['name'],
            'duration_sec':duration,'width':int(stream['width']),'height':int(stream['height']),'video_packets':int(stream['nb_read_packets']),
            'content':content,'packages':packages,'provider_tasks':[receipt['task_id']]}


def begin_cleanup(case):
    if not case:return True
    # This fixture owns an artificial director lease. It never claims to test
    # director consumption; teardown must explicitly close its queued callbacks.
    # This bounded helper is not a cleanup entry point for user conversations.
    def deferred(reason):
        print(json.dumps({'event':'real_case.cleanup_deferred','conversation_id':case['cid'],
                          'reason':reason},ensure_ascii=False),flush=True)
        return False
    if case.get('username')!='real-material-'+case['uid'][:12]:return deferred('fixture_identity')
    with db.tx() as cur:
        cur.execute('SELECT is_deleted,lease,lease_until>NOW(6) AS lease_valid FROM conversations '
                    'WHERE id=%s AND owner_id=%s FOR UPDATE',(case['cid'],case['uid']))
        parent=cur.fetchone()
        cur.execute('SELECT id FROM accounts WHERE id=%s AND username=%s',(case['uid'],case['username']))
        if not parent or not cur.fetchone():return deferred('fixture_identity')
        if not parent['is_deleted']:
            if parent['lease']!=case['lease'] or not parent['lease_valid']:return deferred('director_lease_changed')
            cur.execute('SELECT id,status,phase FROM media_jobs WHERE conversation_id=%s AND is_deleted IN (0,1) ORDER BY pk_id LIMIT 65',(case['cid'],))
            jobs=cur.fetchall()
            if len(jobs)>64:return deferred('fixture_job_bound')
            if any(row['status'] in {'queued','running'} or row['phase']=='cleanup' for row in jobs):return deferred('media_unfinished')
            cur.execute("SELECT task_id FROM provider_attempts FORCE INDEX (ix_provider_conversation_state) "
                        "WHERE conversation_id=%s AND state IN ('submitting','accepted','unknown','collecting') LIMIT 1",(case['cid'],))
            if cur.fetchone():return deferred('provider_unresolved')
            from shared import discovery_models
            if discovery_models.unresolved_for_conversation(cur,case['cid']):return deferred('model_unresolved')
            if jobs:
                cur.execute("SELECT id FROM sandbox_allocation_attempts WHERE job_id IN %s AND state IN ('active','retiring') LIMIT 1",(tuple(row['id'] for row in jobs),))
                if cur.fetchone():return deferred('sandbox_unresolved')
            cur.execute("SELECT id,source,status FROM turns WHERE conversation_id=%s AND status IN ('queued','running') AND is_deleted=0 ORDER BY sequence_id LIMIT 65",(case['cid'],))
            pending=cur.fetchall()
            if len(pending)>64:return deferred('fixture_callback_bound')
            if any(row['status']!='queued' or row['source']!='media' for row in pending):return deferred('director_unfinished')
            for row in pending:
                if turns.cancel(cur,case['cid'],row['id'])!='cancelled':raise RuntimeError('Fixture callback did not close')
            db.event(cur,case['cid'],'test.fixture_cleanup',{'reason':'stage_fixture_teardown',
                     'cancelled_callback_ids':[row['id'] for row in pending]})
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting',lease=NULL,lease_until=NULL,director_turn_id=NULL "
                        "WHERE id=%s AND owner_id=%s AND lease=%s AND is_deleted=0",(case['cid'],case['uid'],case['lease']))
            if cur.rowcount!=1:raise RuntimeError('Fixture cleanup lost ownership')
            conversation_deletion.enqueue(cur,case['cid'])
    return True


def cleanup(case):
    import sys
    import owned_case_cleanup
    original_failure=sys.exc_info()[0] is not None
    if not case:return True
    try:
        begun=begin_cleanup(case)
        result=(owned_case_cleanup.finish(case,session_revoked=True) if begun else
                {'cleanup_complete':False,'conversation_id':case.get('cid'),'reason':'fixture_not_terminal'})
    except Exception as error:
        result={'cleanup_complete':False,'conversation_id':case.get('cid'),
                'reason':'cleanup_unknown','error_type':type(error).__name__}
    return owned_case_cleanup.report(result,original_failure=original_failure)


def main():
    from legacy_paid_budget import PaidInvocation,credit_limit,bounded_timeout,total_timeout
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path)
    parser.add_argument('--max-credits',type=credit_limit,required=True)
    parser.add_argument('--total-timeout',type=total_timeout)
    parser.add_argument('--timeout',type=bounded_timeout,default=os.getenv('XIAOBAI_REAL_PROVIDER_TIMEOUT','2400'))
    args=parser.parse_args();require_enabled();budget=PaidInvocation(args.output,args.max_credits);case=None
    try:
        with budget.deadline(args.total_timeout or args.timeout+1800):
            budget.report['active_case']='paid_material_shoot'
            source_clip_boundary()
            try:
                items=select_items();case=budget.create_case(items);plan,manifest=compile_plan(case)
                jid=submit(case,plan,manifest,budget=budget)
                result=wait_job(jid,args.timeout);report={'passed':True,**verify(case,jid,result,budget=budget)}
                budget.settle(jid,result['status'])
            finally:
                budget.cleanup(case)
            budget.result(report);budget.finish()
            print(json.dumps({'status':'passed',**report},ensure_ascii=False),flush=True)
    except Unsupported as error:
        budget.failure(error)
        raise SystemExit(1) from None
    except BaseException as error:
        budget.failure(error);raise


if __name__=='__main__':main()
