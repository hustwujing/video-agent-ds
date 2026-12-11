"""Real SQL regression for bounded history hydration and durable worker wakeups."""

import os
import unittest
from unittest.mock import patch

from api import history
from shared import db, media_ready, workflow


class WorkerWakeupHistory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):
            raise RuntimeError('Disposable database required')

    def setUp(self):
        environment=patch.dict(os.environ,{'XIAOBAI_REDIS_URL':'','XIAOBAI_MEDIA_CLAIM_SECONDS':'2',
                                           'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        environment.start();self.addCleanup(environment.stop)
        with db.tx() as cur:
            for table in ('conversation_events','approvals','media_jobs','turns','conversations','accounts'):
                cur.execute('DELETE FROM '+table)
        self.uid=db.ident();self.cid=db.ident();self.tid=db.ident();self.aid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(self.uid,'wake-'+self.uid[:12]))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'wake history',%s)",(self.cid,self.uid,self.cid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','running')",(self.tid,self.cid,self.uid,self.tid))
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) VALUES(%s,%s,'run','generate',%s,'pending','fixture','{}')",(self.aid,self.cid,self.aid))
            db.event(cur,self.cid,'turn.queued',{'source':'user','text':'fixture'},self.tid)
            db.event(cur,self.cid,'approval.required',{'id':self.aid,'summary':'fixture'},self.tid)

    def test_history_reads_events_then_bounded_status_tables(self):
        self.assertNotIn('JOIN',history.SELECT.upper())
        page=history.window(self.cid,self.uid,tail=True)
        queued=next(row for row in page['events'] if row['kind']=='turn.queued')
        approval=next(row for row in page['events'] if row['kind']=='approval.required')
        self.assertEqual(queued['payload']['_turn_status'],'running')
        self.assertEqual(approval['payload']['_approval_status'],'pending')
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(self.tid,))
            cur.execute("UPDATE approvals SET status='approved' WHERE id=%s",(self.aid,))
        page=history.window(self.cid,self.uid,tail=True)
        queued=next(row for row in page['events'] if row['kind']=='turn.queued')
        approval=next(row for row in page['events'] if row['kind']=='approval.required')
        self.assertEqual(queued['payload']['_turn_status'],'completed')
        self.assertEqual(approval['payload']['_approval_status'],'approved')

    def test_empty_conversation_history_supports_tail_and_cursor_windows(self):
        cid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'empty',%s)",
                        (cid,self.uid,cid))
        for options in ({'tail':True},{'after':0},{'before':1}):
            with self.subTest(options=options):
                page=history.window(cid,self.uid,**options)
                self.assertEqual(page['events'],[])
                self.assertEqual(page['context'],[])
                self.assertEqual(page['cursor'],0)
                self.assertFalse(page['more'])

    def test_media_wakeup_publishes_only_after_commit(self):
        job=db.ident()
        with patch('shared.db.media_ready.publish') as publish:
            with db.tx() as cur:db.wake_media_after_commit(cur,job)
            publish.assert_called_once_with({job})
        with patch('shared.db.media_ready.publish') as publish:
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                with db.tx() as cur:
                    db.wake_media_after_commit(cur,job)
                    raise RuntimeError('rollback')
            publish.assert_not_called()

    def test_media_wakeup_has_mysql_fallback_and_stored_lineage_needs_no_sql(self):
        with patch('shared.media_ready.sleep') as sleep:
            waiter=media_ready.Waiter();self.assertFalse(waiter.wait());waiter.close()
            sleep.assert_called_once_with(2.0)
        class NoSQL:
            def execute(self,*_):raise AssertionError('stored lineage performed SQL')
        self.assertEqual(workflow.stored(NoSQL(),self.cid,self.tid,
                                         {'root_turn_id':self.tid,'root_queued_at':123}),
                         {'root_turn_id':self.tid,'root_queued_at':123})


if __name__=='__main__':unittest.main()
