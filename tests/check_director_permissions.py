"""SQL approval observations remain fresh without reading whole approval scopes."""
from time import monotonic
import re

import check_real_machine_expansion as lab
from todos_context_evidence import context_calls
from shared import db,director_context
from working_memory import format_tasks


class DirectorPermissions(lab.RealMySQL):
    def setUp(self):
        self.uid,self.cid,self.tid,self.lease=self.conversation(lease=True)
        self.raw_turn(self.uid,self.cid,self.tid,status='running')
        with db.tx() as cur:cur.execute('UPDATE conversations SET active_run=%s WHERE id=%s',('owned-run',self.cid))

    def approval(self,status='pending',*,run='owned-run',cid=None):
        aid=db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) '
                "VALUES(%s,%s,%s,'smoke',%s,%s,'PRIVATE SUMMARY',%s)",
                (aid,cid or self.cid,run,aid,status,db.encode({'version':6,'domain':'video',
                    'shot_ids':['shot_01'],'target_hashes':{'shot_01':'a'*64},'private_field':'PRIVATE SCOPE'})))
        return aid

    def snapshot(self):return director_context.snapshot(self.cid,self.lease,deadline=monotonic()+10)

    @context_calls(1, direct=True)
    def test_authorization_observation_stays_private_through_chat_event(self):
        import runpy
        from types import SimpleNamespace
        aid=self.approval()
        reminder=format_tasks(self.snapshot(),{})
        self.assertIn(aid,reminder)
        self.assertNotIn('SQL',reminder)
        publish=runpy.run_path('dsh-worker/main.py')['adapt_events'](
            {'id':self.cid,'lease':self.lease},{'id':self.tid},lambda:None)
        for text in ('请确认片尾配乐。（工作记忆中有审批状态。仅供内部核对。）',
                     f'审批字段 approval_id={aid}。', '确认后再合成。'):
            publish(SimpleNamespace(method='session.event',payload={'event':{'type':'assistant/message',
                'data':{'content':[{'type':'text','text':text}]}}}))
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events FORCE INDEX(ix_event_kind) "
                        "WHERE conversation_id=%s AND kind='assistant.message' AND is_deleted=0 ORDER BY seq LIMIT 4",
                        (self.cid,))
            self.assertEqual([db.decode(r['payload'])['text'] for r in cur.fetchall()],
                             ['请确认片尾配乐。','确认后再合成。'])
            cur.execute('SELECT status FROM approvals WHERE id=%s AND conversation_id=%s AND is_deleted=0 LIMIT 1',
                        (aid,self.cid))
            self.assertEqual(cur.fetchone()['status'],'pending')

    @context_calls(3, direct=True)
    def test_snapshot_observes_pending_approved_consumed_and_never_regrants(self):
        aid=self.approval()
        text=format_tasks(self.snapshot(),{})
        self.assertIn(aid,text);self.assertIn('pending',text)
        with db.tx() as cur:cur.execute("UPDATE approvals SET status='approved' WHERE id=%s",(aid,))
        self.assertIn('approved',format_tasks(self.snapshot(),{}))
        job=db.ident()
        with db.tx() as cur:cur.execute("UPDATE approvals SET status='consumed',consumed_job_id=%s WHERE id=%s",(job,aid))
        text=format_tasks(self.snapshot(),{})
        self.assertIn('consumed',text);self.assertIn(job,text)
        self.assertNotIn('status=approved',text)
        self.assertNotIn('PRIVATE',text)

    @context_calls(2, direct=True)
    def test_rollback_and_foreign_run_are_not_observed(self):
        aid=self.approval('approved')
        foreign=self.approval('approved',run='other-run')
        _,other,_,_=self.conversation()
        other_id=self.approval('approved',cid=other)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                cur.execute("UPDATE approvals SET status='invalidated' WHERE id=%s",(aid,))
                raise RuntimeError('rollback')
        text=format_tasks(self.snapshot(),{})
        self.assertIn(aid,text);self.assertNotIn(foreign,text);self.assertNotIn(other_id,text)
        self.assertNotIn('invalidated',text)
        with db.tx() as cur:cur.execute('UPDATE conversations SET active_run=NULL WHERE id=%s',(self.cid,))
        self.assertEqual(self.snapshot()['approvals'],[])

    @context_calls(1, direct=True)
    def test_history_scan_and_projection_bytes_are_bounded(self):
        from shared.director_permissions import snapshot
        with db.tx() as cur:
            cur.executemany('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) '
                "VALUES(%s,%s,'owned-run','batch',%s,%s,'PRIVATE',%s)",
                [(db.ident(),self.cid,db.ident(),status,db.encode({'version':6,'domain':'video',
                    'shot_ids':['shot_'+str(i) for i in range(100)],
                    'target_hashes':{'shot_'+str(i):'a'*64 for i in range(100)},'unread':'x'*10000}))
                 for status,count in [('consumed',512),('invalidated',512),('pending',8),('approved',8)] for _ in range(count)])
        queries=[]
        class Recording:
            def __init__(self,cur):self.cur=cur
            def execute(self,sql,args):queries.append((sql,args));return self.cur.execute(sql,args)
            def fetchall(self):return self.cur.fetchall()
        with db.connect() as connection,connection.cursor() as cur:
            rows=snapshot(Recording(cur),self.cid,'owned-run')
            self.assertEqual(len(rows),12)
            self.assertEqual(len(queries),1)
            self.assertLess(len(db.encode(rows).encode()),16000)
            cur.execute('EXPLAIN ANALYZE '+queries[0][0],queries[0][1])
            plan=next(iter(cur.fetchone().values()))
            counts=re.findall(r'actual time=[^\n)]*?rows=([\d.e+-]+) loops=(\d+)',plan)
            self.assertTrue(counts,plan)
            self.assertTrue(all(float(rows)*int(loops)<=12 for rows,loops in counts),plan)
        text=format_tasks(self.snapshot(),{})
        self.assertIn('更多',text);self.assertNotIn('PRIVATE',text);self.assertNotIn('shot_99',text)


if __name__ == '__main__':
    import unittest
    unittest.main()
