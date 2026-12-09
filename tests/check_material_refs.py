"""Real SQL reference lifecycles and statement snapshots; disposable DB only.

Uses temporary directories on the data disk, no models or external generation.
"""
import json,os,tempfile,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from shared import db,materials,library_paths as lp,media,turns
from shared.settings import DATA

LEGACY=("SELECT r.revision,COUNT(*) AS n FROM material_task_refs r LEFT JOIN turns t ON r.ref_type='turn' AND t.id=r.task_id "
        "LEFT JOIN media_jobs m ON r.ref_type='media' AND m.id=r.task_id "
        "LEFT JOIN approvals a ON r.ref_type='approval' AND a.id=r.task_id "
        "WHERE (t.status IN ('queued','running') OR m.status IN ('queued','running') OR a.status IN ('pending','approved')) GROUP BY r.revision ORDER BY r.revision DESC")

def reset():
    with db.tx() as cur:
        for table in ('material_task_refs','provider_attempts','sandbox_agent_updates','sandbox_agent_jobs','conversation_events','media_jobs','approvals','turns','conversations','owner_dispatch','accounts','media_admission'):
            cur.execute('DELETE FROM '+table)
        cur.execute("INSERT INTO media_admission VALUES('sandbox')")

def base():
    uid,cid=(db.ident() for _ in range(2))
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts VALUES(%s,%s,'unused')",(uid,'lifecycle-'+uid))
        cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,active_run,library_revision) VALUES(%s,%s,'ref lifecycle',%s,'{}','run',7)",(cid,uid,cid))
    return uid,cid

stages=[]
def check(stage,count,version=7):
    expected={version:count} if count else {}
    with db.tx() as cur:
        cur.execute(LEGACY)
        assert {row['revision']:row['n'] for row in cur.fetchall()}==expected,stage
        assert materials.active_references(cur)==expected,stage
        assert materials.has_active_reference(cur,version)==bool(count),stage
    stages.append({'stage':stage,'active_references':count})


def main():
    name=os.environ.get('XIAOBAI_DB_NAME','')
    if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Disposable database required')
    with db.tx() as cur:
        cur.execute('SELECT DATABASE() AS name');assert cur.fetchone()['name']==name
    stages.clear()
    with patch.dict(os.environ,{'XIAOBAI_REDIS_URL':'','XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}):
        reset();uid,cid=base()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='lifecycle-pin-') as folder:
            root=Path(folder);(root/'.release.json').write_text('{"revision":7}')
            with patch('shared.library_paths.borrow',side_effect=lambda version=None:lp.Pin(root)):
                with db.tx() as cur:root_turn=db.enqueue(cur,cid,'user:lifecycle','user',{'text':'reference lifecycle'})
                conversation,turn=turns.claim();assert turn['id']==root_turn
                with lp.pinned_task('turn',root_turn,cid) as pinned:assert lp.revision(pinned)==7
                check('root_running',1)
                aid=db.ident();scope={'workspace':db.fingerprint({}),'shot_ids':[]}
                with db.tx() as cur:
                    cur.execute("INSERT INTO approvals VALUES(%s,%s,'run','design','pending','approval',%s)",(aid,cid,db.encode(scope)))
                    materials.inherit(cur,'turn',root_turn,'approval',aid)
                    db.event(cur,cid,'approval.required',{'id':aid},root_turn)
                check('pending_approval_and_running_parent',2)
                turns.finish(conversation,turn);check('parent_complete_approval_pending',1)
                with db.tx() as cur:
                    cur.execute("UPDATE approvals SET status='approved' WHERE id=%s",(aid,))
                    action=db.enqueue(cur,cid,'approval:'+aid,'approval',{'id':aid,'status':'approved'})
                    cur.execute('UPDATE conversations SET library_revision=8 WHERE id=%s',(cid,))
                check('approved_and_queued_action',2)
                conversation,turn=turns.claim();assert turn['id']==action
                with lp.pinned_task('turn',action,cid) as pinned:
                    assert lp.revision(pinned)==7
                    with db.tx() as cur:
                        cur.execute("SELECT revision FROM material_task_refs WHERE ref_type='turn' AND task_id=%s",(action,));assert cur.fetchone()['revision']==7
                result=media.submit(cid,conversation['lease'],action,'run_generation','run',{'approval_id':aid,'phase':'design','shot_ids':[]})
                check('approval_consumed_media_queued_parent_running',2)
                turns.finish(conversation,turn);check('only_queued_media',1)
                job=media.claim('generation',admission=True);assert job['id']==result['job_id']
                check('media_running',1)
                media.pause(job,0,'await_provider');check('media_waiting_without_worker_lease',1)
                resumed=media.claim('generation',admission=False)
                assert media.finish(resumed,result={'ok':True})=='completed'
                check('media_complete_followup_queued_atomically',1)
                conversation,turn=turns.claim();assert turn['source']=='media'
                with lp.pinned_task('turn',turn['id'],cid) as pinned:assert lp.revision(pinned)==7
                turns.finish(conversation,turn);check('all_terminal',0)
                with db.tx() as cur:cur.execute('UPDATE conversations SET library_revision=7 WHERE id=%s',(cid,))
                for running_cancel in (False,True):
                    with db.tx() as cur:tid=db.enqueue(cur,cid,'user:cancel-'+str(running_cancel),'user',{'text':'cancel reference test'})
                    conversation,turn=turns.claim();assert turn['id']==tid
                    with lp.pinned_task('turn',tid,cid):pass
                    created=media.submit(cid,conversation['lease'],tid,'video_read','',{'asset_id':db.ident()})
                    turns.finish(conversation,turn);check('before_running_cancel' if running_cancel else 'before_queued_cancel',1)
                    job=media.claim('editing',admission=True) if running_cancel else None
                    with db.tx() as cur:media.cancel(cur,cid,created['job_id'])
                    if running_cancel:
                        check('running_cancel_requested_still_retains',1)
                        assert media.finish(job,result={'ok':True},clean=True)=='cancelled'
                    check('cancelled_media_followup_retains_'+str(running_cancel),1)
                    conversation,turn=turns.claim();assert turn['source']=='media';turns.finish(conversation,turn)
                    check('cancel_terminal_'+str(running_cancel),0)

        # Pagination, identical ids across types, unknown types and missing tasks.
        shared=db.ident();extra=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) VALUES (%s,%s,%s,'user','{}','queued',%s),(%s,%s,%s,'user','{}','running',%s)",(shared,cid,shared,uid,extra,cid,extra,uid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status) VALUES(%s,%s,%s,%s,'','video_read',%s,'{}','running')",(shared,cid,uid,shared,shared))
            cur.execute("INSERT INTO approvals VALUES(%s,%s,'run','design','approved','','{}')",(shared,cid))
            cur.executemany('INSERT INTO material_task_refs(ref_type,task_id,revision) VALUES(%s,%s,%s)',[('turn',shared,7),('turn',extra,7),('media',shared,9),('approval',shared,10),('unknown',shared,11),('turn',db.ident(),12)])
            cur.execute(LEGACY)
            assert {row['revision']:row['n'] for row in cur.fetchall()}=={7:2,9:1,10:1}
            assert materials.active_references(cur)=={7:2,9:1,10:1}
            for offset,version in enumerate((10,9,7)):
                assert materials.active_references(cur,limit=1,offset=offset)=={version:2 if version==7 else 1}
            assert materials.active_references(cur,limit=1,offset=3)=={}
            for version in (7,9,10,11,12):
                assert materials.has_active_reference(cur,version)==(version in (7,9,10))

        # Deterministic READ COMMITTED handoff: one UNION statement retains one read
        # view across its branches. Three separate reads in the same TX can miss both.
        reset();uid,cid=base();old,child=(db.ident() for _ in range(2))
        def prepare():
            with db.tx() as cur:
                cur.execute('DELETE FROM material_task_refs');cur.execute('DELETE FROM media_jobs');cur.execute('DELETE FROM turns')
                cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status) VALUES(%s,%s,%s,%s,'','video_read',%s,'{}','running')",(old,cid,uid,db.ident(),old))
                cur.execute("INSERT INTO material_task_refs(ref_type,task_id,revision) VALUES('media',%s,8)",(old,))
        def handoff():
            with db.tx() as cur:
                materials.lock_state(cur)
                cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s",(old,))
                cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'media','{}','queued',c.owner_id FROM conversations c WHERE c.id=%s",(child,cid,child,cid))
                materials.inherit(cur,'media',old,'turn',child)
        parts=materials._reference_branches();prepare()
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM ('+parts[0]+') first_branch');split=int(cur.fetchone()['n'])
            handoff()
            for part in parts[1:]:
                cur.execute('SELECT COUNT(*) AS n FROM ('+part+') later_branch');split+=int(cur.fetchone()['n'])
        assert split==0
        prepare();gate='qa-ref-gate-'+db.ident();signal='qa-ref-signal-'+db.ident()
        def single_read():
            with db.tx() as cur:
                execute=cur.execute;injected=[]
                def barrier(sql,args=None):
                    assert args is None and sql.count(' UNION ALL ')==2
                    injected.append(True)
                    # An extra version-0 row pauses the real production query
                    # after its first branch. Ignore that control row below.
                    sql=sql.replace(' UNION ALL ',
                        ' UNION ALL SELECT IF(GET_LOCK(%s,0)=1,GET_LOCK(%s,5),0)*0 AS revision UNION ALL ',1)
                    return execute(sql,(signal,gate))
                with patch.object(cur,'execute',barrier):result=materials.active_references(cur)
                assert len(injected)==1
                return result.get(8,0)
        def interleave(reader):
            with db.connect(autocommit=True) as controller,controller.cursor() as cur,ThreadPoolExecutor(max_workers=1) as pool:
                cur.execute('SELECT GET_LOCK(%s,1) AS ok',(gate,));assert cur.fetchone()['ok']==1
                future=pool.submit(reader)
                try:
                    deadline=time.monotonic()+4
                    while time.monotonic()<deadline:
                        cur.execute('SELECT IS_USED_LOCK(%s) AS owner',(signal,))
                        if cur.fetchone()['owner'] is not None:break
                        time.sleep(.01)
                    else:raise AssertionError('reader did not reach inter-branch barrier')
                    handoff()
                finally:cur.execute('SELECT RELEASE_LOCK(%s)',(gate,));cur.fetchone()
                return future.result(timeout=6)
        single=interleave(single_read)
        assert single==1,single
        prepare()
        def target_read():
            with db.tx() as cur:
                execute=cur.execute;injected=[]
                def barrier(sql,args=None):
                    assert sql.count(' UNION ALL ')==2 and args==(8,8,8)
                    injected.append(True)
                    # The control branch must return NO hit for EXISTS.
                    sql=sql.replace(' UNION ALL ',
                        ' UNION ALL (SELECT 1 FROM (SELECT IF(GET_LOCK(%s,0)=1,GET_LOCK(%s,5),0) AS released) gate_branch WHERE released<0) UNION ALL ',1)
                    return execute(sql,(8,signal,gate,8,8))
                with patch.object(cur,'execute',barrier):result=materials.has_active_reference(cur,8)
                assert len(injected)==1
                return result
        target_snapshot=interleave(target_read);assert target_snapshot
        report={'lifecycle_stages':stages,'cross_type_ids_and_pagination':'pass','split_same_tx_false_zero':split,'single_union_snapshot_preserved_count':single,'target_union_snapshot_preserved':target_snapshot}
        print(json.dumps(report))
        print('PASS: real task pin/inherit/approval/media/pause/finish/follow-up lifecycle; no model calls; deterministic SQL handoff snapshot')

if __name__=='__main__':main()
