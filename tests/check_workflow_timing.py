"""Real SQL transaction: one user request through approval, generation and follow-up.
No external calls, no committed fixture tasks, no live task can be claimed.
"""
from contextlib import contextmanager
import json
from unittest.mock import patch
from shared import db,turns,media,media_queue,workflow


class Rollback(Exception):pass


def main():
    uid,cid=(db.ident() for _ in range(2));original_turn_value=turns.value
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'workflow-'+uid[:10]))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'workflow fixture',%s)",(cid,uid,cid))
            execute=cur.execute
            def scoped(sql,args=None):
                if sql.endswith('FOR UPDATE OF c SKIP LOCKED'):
                    assert 'WHERE (c.lease_until' in sql
                    sql=sql.replace('WHERE (c.lease_until','WHERE c.id=%s AND (c.lease_until',1);args=(cid,*(args or ()))
                elif sql.endswith('FOR UPDATE OF j SKIP LOCKED'):
                    assert 'WHERE j.is_deleted=0 AND j.status IN' in sql
                    sql=sql.replace('WHERE j.is_deleted=0 AND j.status IN','WHERE j.conversation_id=%s AND j.is_deleted=0 AND j.status IN',1);args=(cid,*(args or ()))
                return execute(sql,args)
            @contextmanager
            def borrowed():yield cur
            with patch.object(cur,'execute',scoped),patch('shared.db.tx',borrowed),patch('shared.turns.tx',borrowed),patch('shared.turns.value',side_effect=lambda name:10000 if name=='CLUSTER_DIRECTOR_CONCURRENCY' else original_turn_value(name)):
                root=db.enqueue(cur,cid,'user:workflow-round','user',{'text':'workflow test'})
                cur.execute('SELECT SLEEP(.025)');cur.fetchone()
                conversation,turn=turns.claim()
                assert turn['id']==root and turn['root_turn_id']==root
                assert turn['queue_wait_ms']>=20,turn
                aid=db.ident()
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) VALUES(%s,%s,'run','design',%s,'pending','确认生成','{}')",(aid,cid,aid))
                db.event(cur,cid,'approval.required',{'id':aid,'summary':'确认生成','root_turn_id':root},root)
                turns.finish(conversation,turn)
                confirmation=workflow.approval_context(cur,cid,aid);assert confirmation['root_turn_id']==root and confirmation['confirmation_wait_ms'] is not None
                approved=db.enqueue(cur,cid,'approval:'+aid,'approval',{'id':aid,'status':'approved'})
                conversation,turn=turns.claim();assert turn['id']==approved and turn['root_turn_id']==root
                jid=db.ident()
                cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at) VALUES(%s,%s,%s,%s,'run','run_generation',%s,'{}',NOW(6))",(jid,cid,uid,approved,db.fingerprint(jid)))
                cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,))
                media_queue.enqueue(cur,cur.fetchone())
                db.event(cur,cid,'job.queued',{'job_id':jid,'kind':'run_generation'},approved)
                turns.finish(conversation,turn)
                cur.execute('SELECT SLEEP(.025)');cur.fetchone()
                job=media.claim('generation',admission=True);assert job['id']==jid and job['root_turn_id']==root
                assert job['queue_wait_ms']>=20
                queue_wait=job['queue_wait_ms'];processing_started=job['processing_started_at']
                media.started(job);media.started(job)
                cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND kind='job.started'",(cid,));assert cur.fetchone()['n']==1
                media.progress(job,'workspace_preparing');media.progress(job,'provider_accepted',item_id='shot_01')
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' ORDER BY seq DESC LIMIT 1",(cid,));first=db.decode(cur.fetchone()['payload'])
                assert first['display_phase']=='generating' and first['root_turn_id']==root
                since=first['phase_started_at']
                media.pause(job,0,'await_provider')
                resumed=media.claim('generation',admission=False);assert resumed['id']==jid
                assert resumed['queue_wait_ms']==queue_wait and resumed['processing_started_at']==processing_started
                media.progress(resumed,'workspace_preparing');media.progress(resumed,'provider_waiting',item_id='shot_02')
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' ORDER BY seq DESC LIMIT 1",(cid,));later=db.decode(cur.fetchone()['payload'])
                assert later['phase_started_at']==since and later['display_phase']=='generating'
                assert media.finish(resumed,result={'ok':True})=='completed'
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' ORDER BY seq DESC LIMIT 1",(cid,));completed=db.decode(cur.fetchone()['payload'])
                assert completed['root_turn_id']==root and completed['queue_wait_ms']==queue_wait
                assert completed['processing_elapsed_ms']>=0 and completed['workflow_elapsed_ms']>=completed['processing_elapsed_ms']
                conversation,follow=turns.claim();assert follow['source']=='media' and follow['root_turn_id']==root
                turns.finish(conversation,follow)
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='turn.completed' ORDER BY seq DESC LIMIT 1",(cid,));end=db.decode(cur.fetchone()['payload'])
                assert end['root_turn_id']==root and end['processing_elapsed_ms']>=0
            raise Rollback()
    except Rollback:pass
    print('PASS: SQL-measured system queue, approval linkage, media queue/start, exactly one start event, cross-worker phase and queue clocks, completed result and follow-up all link to original user turn; fixtures rolled back')


if __name__=='__main__':main()
