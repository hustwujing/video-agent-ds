"""Real SQL atomic result cursors; disposable xiaobai_claim_check_* DB only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os,runpy,unittest
from types import SimpleNamespace
from unittest.mock import patch
import pymysql
from shared import db
import api.main as api

class HomepageCursor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Disposable database required')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name');assert cur.fetchone()['name']==name

    def setUp(self):
        settings=patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'0','XIAOBAI_REDIS_URL':''})
        settings.start();self.addCleanup(settings.stop)
        with db.tx() as cur:
            for table in ('material_task_refs','conversation_events','media_jobs','approvals','turns','conversations','owner_dispatch','accounts'):
                cur.execute('DELETE FROM '+table)
        self.uid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(self.uid,'cursor-'+self.uid))

    def conversation(self):
        cid=db.ident();lease=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until) VALUES(%s,%s,'cursor',%s,%s,NOW(6)+INTERVAL 1 HOUR)",(cid,self.uid,cid,lease))
        return cid,lease

    def turn(self,cid,source='user'):
        tid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,%s,'{}','running')",(tid,cid,self.uid,tid,source))
        return tid

    def snapshot(self,cid):
        with db.tx() as cur:
            cur.execute('SELECT next_seq,latest_media_seq FROM conversations WHERE id=%s',(cid,))
            return cur.fetchone()

    def test_exact_result_kinds_and_payload_cannot_forge_source(self):
        cid,_=self.conversation();user=self.turn(cid);media=self.turn(cid,'media');foreign=self.turn(self.conversation()[0],'media')
        expected=0
        for kind,tid,eligible in [('turn.queued',user,False),('turn.progress',user,False),('assistant.message',user,False),
                ('assistant.message',foreign,False),('assistant.message',db.ident(),False),('assistant.message',None,False),
                ('job.completed',None,True),('job.failed',db.ident(),True),('job.cancelled',user,True),
                ('assistant.message',media,True),('job.progress',media,False),('assistant.message',user,False)]:
            with db.tx() as cur:seq=db.event(cur,cid,kind,{'text':'test','source':'media'},tid)
            if eligible:expected=seq
            self.assertEqual(self.snapshot(cid)['latest_media_seq'],expected)

    def test_transaction_and_insert_failure_roll_back_both_cursors(self):
        cid,_=self.conversation()
        with db.tx() as cur:db.event(cur,cid,'job.completed',{})
        before=self.snapshot(cid)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                db.event(cur,cid,'job.failed',{});raise RuntimeError('rollback')
        self.assertEqual(self.snapshot(cid),before)
        with self.assertRaises(pymysql.IntegrityError):
            with db.tx() as cur:
                execute=cur.execute
                def fail(sql,args=None):
                    if sql.startswith('INSERT INTO conversation_events'):raise pymysql.IntegrityError(1062,'injected event failure')
                    return execute(sql,args)
                with patch.object(cur,'execute',fail):db.event(cur,cid,'job.cancelled',{})
        self.assertEqual(self.snapshot(cid),before)

    def test_concurrent_writers_keep_last_qualifying_committed_sequence(self):
        cid,_=self.conversation();user=self.turn(cid);media=self.turn(cid,'media');barrier=Barrier(8)
        def write(worker):
            barrier.wait(timeout=10);eligible=[]
            for offset in range(12):
                kind,tid,source=(('turn.progress',user,'user'),('assistant.message',user,'user'),
                                 ('job.completed',media,'media'),('assistant.message',media,'media'))[(worker+offset)%4]
                with db.tx() as cur:seq=db.event(cur,cid,kind,{},tid,turn_source=source)
                if kind=='job.completed' or (kind=='assistant.message' and source=='media'):eligible.append(seq)
            return eligible
        with ThreadPoolExecutor(max_workers=8) as pool:sequences=[seq for batch in pool.map(write,range(8)) for seq in batch]
        final=self.snapshot(cid);self.assertEqual(final['latest_media_seq'],max(sequences));self.assertEqual(final['next_seq'],97)
        with db.tx() as cur:cur.execute('SELECT COUNT(*) AS n FROM conversation_events WHERE conversation_id=%s',(cid,));self.assertEqual(cur.fetchone()['n'],96)

    def test_actual_director_callback_uses_fenced_source_without_extra_query(self):
        module=runpy.run_path('dsh-worker/main.py');adapt=module['adapt_events']
        public_text=module['public_assistant_text']
        correction=SimpleNamespace(suppress_assistant=True,background_job=None)
        submitted=SimpleNamespace(suppress_assistant=False,background_job='j'*32)
        final=SimpleNamespace(suppress_assistant=False,background_job=None)
        self.assertIsNone(public_text('任意语言和业务里的暂态纠错正文',correction))
        self.assertIsNone(public_text('任意异步任务受理后的重复正文',submitted))
        self.assertEqual(public_text('最终失败或正常回复必须保留',final),'最终失败或正常回复必须保留')
        self.assertIsNone(public_text('内部字段 pack_id 对应 `char_unseen_actor`。',final))
        self.assertEqual(public_text('内部运行号 run_unseen_01 已建立。现在给你讲拍摄思路。',final),'现在给你讲拍摄思路。')
        self.assertEqual(public_text('内部快照 `some_unseen_state` 尚未刷新。接下来按方案继续。',final),'接下来按方案继续。')
        self.assertEqual(public_text('第一句正常。/workspace/private/output.mp4 只供内部使用。最后一句也正常。',final),'第一句正常。最后一句也正常。')
        self.assertEqual(public_text('首镜已经生成，我正在检查画面。'),'首镜已经生成，我正在检查画面。')
        for source in ('user','media'):
            cid,lease=self.conversation();tid=self.turn(cid,source)
            notification=SimpleNamespace(method='session.event',payload={'event':{'type':'assistant/message','data':{'source':'media','content':[{'type':'text','text':'callback'}]}}})
            # Even stale/forged cached metadata is not the classification source.
            observer=adapt({'id':cid,'lease':lease},{'id':tid,'source':'media'},lambda:None)
            original=db.tx
            from contextlib import contextmanager
            statements=[]
            @contextmanager
            def recorded():
                with original() as cur:
                    execute=cur.execute
                    def record(sql,args=None):statements.append(sql);return execute(sql,args)
                    with patch.object(cur,'execute',record):yield cur
            with patch('shared.db.tx',recorded):observer(notification)
            self.assertFalse(any(sql.startswith('SELECT source FROM turns') for sql in statements))
            self.assertEqual(len(statements),5,'reuse the fenced source and existing event update')
            self.assertEqual(self.snapshot(cid)['latest_media_seq'],1 if source=='media' else 0)
        # A callback cannot use a turn from another conversation to advance it.
        cid,lease=self.conversation();foreign=self.turn(self.conversation()[0],'media')
        observer=adapt({'id':cid,'lease':lease},{'id':foreign,'source':'media'},lambda:None)
        with self.assertRaises(db.LeaseLost):observer(notification)
        self.assertEqual(self.snapshot(cid)['latest_media_seq'],0)

    def test_list_detail_and_pagination_share_result_cursor(self):
        ids=[]
        for number in range(5):
            cid,_=self.conversation();ids.append(cid);tid=self.turn(cid,'media' if number%2 else 'user')
            with db.tx() as cur:
                db.event(cur,cid,'assistant.message',{},tid)
                db.event(cur,cid,'turn.progress',{},tid)
        page=api.conversations(page=1,page_size=2,paged=True,cursor='',uid=self.uid);seen=[]
        while True:
            for item in page['items']:
                self.assertEqual(item['media_seq'],api.conversation_info(item['id'],uid=self.uid)['media_seq'])
                self.assertEqual(item['media_seq'],self.snapshot(item['id'])['latest_media_seq']);seen.append(item['id'])
            if not page['has_more']:break
            page=api.conversations(page=1,page_size=2,paged=True,cursor=page['next_cursor'],uid=self.uid)
        self.assertEqual(set(seen),set(ids));self.assertEqual(len(seen),len(ids))
        with db.tx() as cur:
            cur.execute('EXPLAIN SELECT c.id,c.latest_media_seq FROM conversations c WHERE c.owner_id=%s ORDER BY c.created_at DESC,c.id DESC LIMIT 25',(self.uid,))
            plan=cur.fetchall();self.assertEqual(len(plan),1);self.assertEqual(plan[0]['table'],'c')

if __name__=='__main__':unittest.main(verbosity=2)
