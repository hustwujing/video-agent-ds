"""Real SQL: A submits media, B resumes chat, media completion waits for latest checkpoint."""
from contextlib import contextmanager
from unittest.mock import patch

from shared import db, media, media_queue, turns


def main():
    uid,cid,first,second,jid,lease=(db.ident() for _ in range(6))
    original_tx=db.tx
    original_value=turns.value
    # One test transaction keeps fixtures invisible to live Workers. Filter only
    # the claim candidate selection so this check cannot claim a user's turn.
    with original_tx() as cur:
        execute=cur.execute
        def fixture_execute(query,args=None):
            if query.endswith('FOR UPDATE OF c SKIP LOCKED'):
                assert 'WHERE (c.lease_until' in query
                query=query.replace('WHERE (c.lease_until','WHERE c.id=%s AND (c.lease_until',1)
                args=(cid,*(args or ()))
            return execute(query,args)
        @contextmanager
        def borrowed():yield cur
        with patch.object(cur,'execute',fixture_execute),patch('shared.db.tx',borrowed),patch('shared.turns.tx',borrowed), \
             patch('shared.turns.value',side_effect=lambda name:10000 if name=='CLUSTER_DIRECTOR_CONCURRENCY' else original_value(name)):
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'handoff-'+uid[:12]))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'handoff check',%s)",(cid,uid,cid))
            first=db.enqueue(cur,cid,'user:'+first,'user',{})
            a,turn_a=turns.claim()
            assert turn_a['id']==first
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,lease,lease_until) VALUES(%s,%s,%s,%s,'run','video_read',%s,'{}','running',%s,NOW(6)+INTERVAL 1 HOUR)",(jid,cid,uid,first,db.fingerprint(jid),lease))
            cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,))
            media_queue.enqueue(cur,cur.fetchone())
            turns.finish(a,turn_a,checkpoint={'saved_by':'A'})
            second=db.enqueue(cur,cid,'user:'+second,'user',{})
            b,turn_b=turns.claim()
            assert turn_b['id']==second and db.decode(b['checkpoint'])=={'saved_by':'A'}
            job={'id':jid,'conversation_id':cid,'lease':lease,'kind':'video_read','turn_id':first,'run_id':'run'}
            media.finish(job,result={'ok':True})
            assert turns.claim() is None,'media callback interrupted running chat B'
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(cid,))
            assert db.decode(cur.fetchone()['checkpoint'])=={'saved_by':'A'},'media completion overwrote checkpoint'
            turns.finish(b,turn_b,checkpoint={'saved_by':'B'})
            c,followup=turns.claim()
            assert db.decode(c['checkpoint'])=={'saved_by':'B'},'callback restored stale A checkpoint'
            payload=db.decode(followup['payload'])
            assert followup['source']=='media' and payload['job_id']==jid and payload['origin_turn_id']==first
            assert followup['sequence_id']>turn_b['sequence_id']
            try:media.finish(job,result={'ok':True})
            except db.LeaseLost:pass
            else:raise AssertionError('duplicate completion accepted')
            turns.finish(c,followup,checkpoint={'saved_by':'C'})
            # DSH sandbox work defaults to continuation. Completion is queued
            # behind any live chat and the next arbitrary Worker restores the
            # latest conversation checkpoint, never the submission checkpoint.
            latest='C'
            for outcome in ('completed','failed','cancelled'):
                sandbox={'id':db.ident(),'conversation_id':cid,'turn_id':first,'kind':'agent_edit',
                         'run_id':'','payload':db.encode({'continue_after':True})}
                media.publish(cur,sandbox,outcome,{'message':'fixture'},[])
                resumed,callback=turns.claim()
                assert callback['source']=='media' and db.decode(resumed['checkpoint'])=={'saved_by':latest}
                latest=outcome
                turns.finish(resumed,callback,checkpoint={'saved_by':latest})
            # Script success delivers directly unless continuation is requested.
            for continuation in (False,True):
                script={'id':db.ident(),'conversation_id':cid,'turn_id':first,'kind':'edit_script',
                        'run_id':'','payload':db.encode({'continue_after':continuation})}
                media.publish(cur,script,'completed',{},[])
                cur.execute("SELECT COUNT(*) AS n FROM turns WHERE conversation_id=%s AND dedupe_key=%s",(cid,'media:'+script['id']))
                assert cur.fetchone()['n']==int(continuation)
            for table in ('conversation_events','media_job_queue','media_jobs','turns'):
                column='job_id' if table=='media_job_queue' else 'conversation_id'
                args=(jid,) if column=='job_id' else (cid,)
                cur.execute('DELETE FROM '+table+' WHERE '+column+'=%s',args)
            cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
            cur.execute('DELETE FROM media_owner_queue WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM media_owner_usage WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM owner_dispatch WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM accounts WHERE id=%s',(uid,))
    print('PASS: A/B/C latest-checkpoint handoff, sandbox success/failure/cancel session continuation, duplicate completion rejection, script continuation policy')


if __name__=='__main__':main()
