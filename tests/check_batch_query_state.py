"""Real SQL authorization, director control and scoped deletion; isolated DB only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import importlib.util,json,os,sys,time,unittest
from pathlib import Path
from threading import Barrier,Event
from unittest.mock import patch
from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
from shared import conversation_deletion,db,media,media_queue,turns,sandbox_agents,sandbox_authority,model_requests
from shared.settings import ROOT
from api.studio import delete_conversation
sys.path[:0]=[str(ROOT/'edit-worker'),str(ROOT/'experiments/video-agent')]

spec=importlib.util.spec_from_file_location('batch_test_gateway',ROOT/'model-gateway/main.py')
gateway=importlib.util.module_from_spec(spec);spec.loader.exec_module(gateway)

def reserve(*args,**kwargs):
    try:
        result=model_requests.reserve(*args,**kwargs,harness='deepseek',request_hash=sha256(db.ident().encode()).hexdigest())
    except model_requests.Rejected as error:raise HTTPException(error.status,error.code) from None
    return result['reserved_tokens'],result['allowed_output']

class BatchQueryState(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Disposable database required')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name');assert cur.fetchone()['name']==name

    def setUp(self):
        settings=patch.dict(os.environ,{'XIAOBAI_REDIS_URL':'','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        settings.start();self.addCleanup(settings.stop)
        with db.tx() as cur:
            for table in ('media_job_queue','media_owner_queue','media_owner_usage'):
                cur.execute('DELETE FROM '+table)
            cur.execute('UPDATE media_queue_usage SET running_count=0')
            cur.execute('UPDATE media_resource_usage SET active_count=0')
            for table in ('material_task_refs','provider_attempts','tool_receipts','model_gateway_requests','sandbox_agent_updates','sandbox_agent_jobs','sandbox_allocation_attempts','conversation_events','media_jobs','approvals','turns','conversations','owner_dispatch','accounts','media_admission'):
                cur.execute('DELETE FROM '+table)
            cur.execute("INSERT INTO media_admission(resource) VALUES('sandbox')")
        self.uid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(self.uid,'batch-'+self.uid))

    def conversation(self):
        cid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'batch',%s,'{}')",(cid,self.uid,cid))
        return cid

    def sandbox(self,*,requests=70):
        cid=self.conversation();jid,tid,lease,execution=(db.ident() for _ in range(4))
        token=jid+'.'+execution+'.'+os.urandom(32).hex();payload={'harness':'deepseek','model':'fixture','instruction':'fixture','result_mode':'text','expected_artifacts':[]}
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')",(tid,cid,self.uid,tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,sandbox_id,execution_deadline,lease,lease_until,created_at) VALUES(%s,%s,%s,%s,'','agent_edit',%s,%s,'running','executing','fixture-sandbox',UNIX_TIMESTAMP()+3600,%s,NOW(6)+INTERVAL 1 HOUR,NOW(6))",(jid,cid,self.uid,tid,jid,db.encode(payload),lease))
            cur.execute("INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,sandbox_id,state,expires_at) VALUES(%s,0,%s,'fixture-sandbox','active',UNIX_TIMESTAMP()+3600)",(jid,db.ident()))
            cur.execute('INSERT INTO sandbox_agent_jobs(job_id,conversation_id,requests_left,tokens_left) VALUES(%s,%s,%s,100000)',(jid,cid,requests))
            cur.execute('UPDATE media_jobs SET sandbox_bucket=%s WHERE id=%s',
                        (media_queue.select_media(cur, 'sandbox', self.uid), jid))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s FOR UPDATE',(jid,));row=cur.fetchone()
            media_queue.enqueue(cur,row)
            sandbox_authority.bind(cur,row,{'execution_id':execution,'capability':token,**payload},0)
        return {'id':jid,'conversation_id':cid,'turn_id':tid,'lease':lease,'kind':'agent_edit','run_id':'','payload':db.encode(payload)},token,execution

    def test_gateway_single_table_scope_budget_and_settlement(self):
        job,token,execution=self.sandbox();identity=gateway.grant(token,'deepseek');self.assertEqual(identity[-1],'fixture')
        reservation=model_requests.reserve(*identity[:3],10,100,harness='deepseek',request_hash='a'*64)
        model_requests.finish(reservation['request_id'],state='completed',actual_tokens=15)
        with db.tx() as cur:
            cur.execute('SELECT requests_left,tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone(),{'requests_left':69,'tokens_left':99985})
        with self.assertRaises(HTTPException) as wrong:gateway.grant(token,'claude')
        self.assertEqual(wrong.exception.status_code,401)
        self.assertEqual(reserve(*identity[:3],10,100,count_only=True),(0,100))

    def test_cancel_between_grant_and_reserve_revokes_without_charging(self):
        job,token,_=self.sandbox();identity=gateway.grant(token,'deepseek')
        with db.tx() as cur:media.cancel(cur,job['conversation_id'],job['id'])
        for operation in (lambda:gateway.grant(token,'deepseek'),lambda:reserve(*identity[:3],10,100)):
            with self.assertRaises(HTTPException) as denied:operation()
            self.assertEqual(denied.exception.status_code,401)
        with db.tx() as cur:
            cur.execute('SELECT requests_left,tokens_left,capability_hash FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'requests_left':70,'tokens_left':100000,'capability_hash':None})

    def test_finished_and_superseded_execution_cannot_reuse_token(self):
        job,token,execution=self.sandbox();identity=gateway.grant(token,'deepseek');reserve(*identity[:3],10,100)
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_agent_jobs SET execution_id=NULL,execution_revision=1,capability_hash=NULL WHERE job_id=%s',(job['id'],))
        with self.assertRaises(HTTPException):gateway.grant(token,'deepseek')
        newer=db.ident();newtoken=job['id']+'.'+newer+'.'+os.urandom(32).hex()
        with db.tx() as cur:
            row=media.owned(cur,job,lock=True);payload=db.decode(row['payload'])
            sandbox_authority.bind(cur,row,{'execution_id':newer,'capability':newtoken,**payload},1)
        gateway.grant(newtoken,'deepseek')
        with db.tx() as cur:
            cur.execute('SELECT requests_left FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['requests_left'],69)
        self.assertEqual(media.finish(job,result={'ok':True,'text':'fixture'},clean=True),'completed')
        with self.assertRaises(HTTPException):gateway.grant(newtoken,'deepseek')

    def test_sandbox_failure_diagnostic_is_private_and_retry_progress_is_public(self):
        job,_,_=self.sandbox()
        events=[
            {'sequence':1,'revision':0,'kind':'issue','issue':{'code':'script_command_failed','exit_code':1,
                'stderr_tail':'ffmpeg: bad option','stderr_tail_sha256':'a'*64}},
            {'sequence':2,'revision':0,'kind':'retry','attempt':1,'max_attempts':5,'code':'script_command_failed'},
        ]
        sandbox_agents.commit_events(job,events)
        with db.tx() as cur:
            cur.execute('SELECT last_issue,event_cursor FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));state=cur.fetchone()
            cur.execute("SELECT kind,payload FROM conversation_events WHERE conversation_id=%s AND ref_id=%s AND is_deleted=0 ORDER BY seq",(job['conversation_id'],job['id']));public=cur.fetchall()
        diagnostic=db.decode(state['last_issue']);self.assertEqual(state['event_cursor'],2)
        self.assertEqual(diagnostic['stderr_tail'],'ffmpeg: bad option')
        self.assertEqual([row['kind'] for row in public],['job.issue','job.progress'])
        self.assertNotIn('stderr',db.encode(db.decode(public[0]['payload'])))
        self.assertIn('正在自动重试',db.decode(public[1]['payload'])['message'])

    def test_file_delivery_text_is_private_but_text_result_remains_public(self):
        files,_,_=self.sandbox()
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s',(db.encode({'result_mode':'files','expected_artifacts':['result.mp4']}),files['id']))
        sandbox_agents.commit_events(files,[{'sequence':1,'revision':0,'kind':'text','text':'/workspace/edit/private technical report'},
            {'sequence':2,'revision':0,'kind':'stage','stage':'agent_checking'}])
        text,_,_=self.sandbox()
        sandbox_agents.commit_events(text,[{'sequence':1,'revision':0,'kind':'text','text':'user requested body'},
            {'sequence':2,'revision':0,'kind':'stage','stage':'agent_checking'}])
        with db.tx() as cur:
            cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND kind='job.text' AND is_deleted=0",(files['conversation_id'],));self.assertEqual(cur.fetchone()['n'],0)
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.text' AND is_deleted=0",(text['conversation_id'],));body=db.decode(cur.fetchone()['payload'])
        self.assertEqual(body['text'],'user requested body')

    def test_deadline_change_and_sandbox_loss_revoke_visibility(self):
        import aliyun
        job,token,_=self.sandbox();aliyun.owned(job['id'],job['lease'],{'execution_deadline':int(time.time())-1})
        with self.assertRaises(HTTPException):gateway.grant(token,'deepseek')
        aliyun.owned(job['id'],job['lease'],{'execution_deadline':int(time.time())+3600});gateway.grant(token,'deepseek')
        aliyun.owned(job['id'],job['lease'],{'sandbox_id':None})
        with self.assertRaises(HTTPException):gateway.grant(token,'deepseek')

    def test_budget_competition_and_no_parent_row_lock(self):
        job,token,_=self.sandbox(requests=3);identity=gateway.grant(token,'deepseek');barrier=Barrier(8)
        def compete(_):
            barrier.wait(timeout=10)
            try:reserve(*identity[:3],10,100,count_only=True);return 200
            except HTTPException as error:return error.status_code
        with ThreadPoolExecutor(max_workers=8) as pool:result=list(pool.map(compete,range(8)))
        self.assertEqual(result.count(200),3);self.assertEqual(result.count(429),5)
        with db.tx() as cur:cur.execute('UPDATE sandbox_agent_jobs SET requests_left=1 WHERE job_id=%s',(job['id'],))
        with db.connect() as parent,parent.cursor() as cur,ThreadPoolExecutor(max_workers=1) as pool:
            cur.execute('SELECT id FROM media_jobs WHERE id=%s FOR UPDATE',(job['id'],))
            try:self.assertEqual(pool.submit(reserve,*identity[:3],10,100).result(timeout=2),(110,100))
            finally:parent.rollback()

    def test_authority_rollback_and_worker_lease_are_separate(self):
        job,token,_=self.sandbox()
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:media.cancel(cur,job['conversation_id'],job['id']);raise RuntimeError('rollback')
        gateway.grant(token,'deepseek')
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL WHERE id=%s',(job['id'],))
        gateway.grant(token,'deepseek')
        resumed=media.claim('editing',admission=False);self.assertEqual(resumed['id'],job['id'])
        gateway.grant(token,'deepseek')

    def test_issuance_rejects_tampered_scope_and_rolls_back(self):
        job,token,_=self.sandbox()
        with db.tx() as cur:cur.execute('UPDATE sandbox_agent_jobs SET execution_id=NULL,capability_hash=NULL WHERE job_id=%s',(job['id'],))
        execution=db.ident();cap=job['id']+'.'+execution+'.'+os.urandom(32).hex()
        with self.assertRaises(ValueError):
            with db.tx() as cur:
                row=media.owned(cur,job,lock=True)
                sandbox_authority.bind(cur,row,{'execution_id':execution,'capability':cap,'harness':'claude','model':'foreign'},0)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                row=media.owned(cur,job,lock=True)
                sandbox_authority.bind(cur,row,{'execution_id':execution,'capability':cap,'harness':'deepseek','model':'fixture'},0)
                raise RuntimeError('rollback')
        with self.assertRaises(HTTPException):gateway.grant(cap,'deepseek')

    def test_director_cancel_snapshot_does_not_cancel_queued_sibling(self):
        cid=self.conversation()
        with db.tx() as cur:
            first=db.enqueue(cur,cid,'user:firstmsg','user',{'text':'first'})
            second=db.enqueue(cur,cid,'user:secondmsg','user',{'text':'second'})
        conversation,turn=turns.claim();self.assertEqual(turn['id'],first)
        with db.tx() as cur:
            self.assertTrue(turns.control_state(cur,cid,first)['active'])
            turns.cancel(cur,cid,second);self.assertFalse(turns.control_state(cur,cid,first)['cancel_requested'])
            turns.cancel(cur,cid,first);self.assertTrue(turns.control_state(cur,cid,first)['cancel_requested'])
        self.assertEqual(turns.finish(conversation,turn),'cancelled')
        with db.tx() as cur:self.assertIsNone(turns.control_state(cur,cid,first))

    def test_control_cancel_rollback_and_expired_lease(self):
        cid=self.conversation()
        with db.tx() as cur:tid=db.enqueue(cur,cid,'user:rollback','user',{'text':'test'})
        conversation,turn=turns.claim()
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:turns.cancel(cur,cid,tid);raise RuntimeError('rollback')
        with db.tx() as cur:
            self.assertFalse(turns.control_state(cur,cid,tid)['cancel_requested'])
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(cid,))
            cur.execute('UPDATE director_conversation_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE conversation_id=%s AND state=\'running\'',(cid,))
        with db.tx() as cur:self.assertFalse(turns.control_state(cur,cid,tid)['active'])
        self.assertIsNone(turns.claim())
        with db.tx() as cur:self.assertIsNone(turns.control_state(cur,cid,tid))

    def test_scoped_delete_keeps_other_conversation_and_unknown_orphans(self):
        jobs=[self.sandbox()[0] for _ in range(2)]
        for job in jobs:
            media.finish(job,result={'ok':True},clean=True)
            with db.tx() as cur:
                cur.execute('INSERT INTO tool_receipts(turn_id,call_key,result,conversation_id) VALUES(%s,%s,\'{}\',%s)',(job['turn_id'],db.ident(),job['conversation_id']))
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id) VALUES(%s,%s,'video','shot',%s)",(job['id'],db.ident(),job['conversation_id']))
                cur.execute("INSERT INTO sandbox_agent_updates(job_id,revision,turn_id,payload,conversation_id) VALUES(%s,1,%s,'{}',%s)",(job['id'],job['turn_id'],job['conversation_id']))
        orphan=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO tool_receipts(turn_id,call_key,result) VALUES(%s,'orphan','{}')",(orphan,))
        with self.assertRaises(HTTPException) as denied:delete_conversation(jobs[0]['conversation_id'],db.ident())
        self.assertEqual(denied.exception.status_code,404)
        with self.assertRaises(HTTPException) as pending:delete_conversation(jobs[0]['conversation_id'],self.uid)
        self.assertEqual(pending.exception.status_code,409)
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='rejected' WHERE conversation_id=%s",(jobs[0]['conversation_id'],))
        delete_conversation(jobs[0]['conversation_id'],self.uid)
        for _ in range(50):
            if not conversation_deletion.process_one():break
        else:self.fail('Bounded conversation deletion did not finish')
        with db.tx() as cur:
            for table in ('tool_receipts','provider_attempts','sandbox_agent_jobs','sandbox_agent_updates'):
                cur.execute('SELECT COUNT(*) AS total,SUM(is_deleted=0) AS live FROM '+table+' WHERE conversation_id=%s',(jobs[0]['conversation_id'],));self.assertEqual(cur.fetchone(),{'total':1,'live':0})
                cur.execute('SELECT COUNT(*) AS total,SUM(is_deleted=0) AS live FROM '+table+' WHERE conversation_id=%s',(jobs[1]['conversation_id'],));self.assertEqual(cur.fetchone(),{'total':1,'live':1})
            cur.execute('SELECT COUNT(*) AS n FROM tool_receipts WHERE turn_id=%s',(orphan,));self.assertEqual(cur.fetchone()['n'],1)

    def test_http_invalid_model_uncharged_and_stream_settlement(self):
        job,token,_=self.sandbox()
        async def fake_send(client,request,**kwargs):
            body='data: {"type":"message_start","message":{"usage":{"input_tokens":10}}}\n\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\ndata: {"type":"message_stop"}\n\n'
            return httpx.Response(200,content=body,headers={'content-type':'text/event-stream'})
        with patch.dict(os.environ,{'XIAOBAI_GATEWAY_DEEPSEEK_UPSTREAM':'http://mock/v1','XIAOBAI_GATEWAY_DEEPSEEK_KEY':'fixture'}),patch('httpx.AsyncClient.send',fake_send),TestClient(gateway.app) as client:
            path='/v1/models/deepseek/v1/messages';headers={'x-api-key':token}
            self.assertEqual(client.post(path,headers=headers,json={'model':'foreign','max_tokens':100}).status_code,403)
            self.assertEqual(client.post(path,headers=headers,json={'model':'fixture','max_tokens':100}).status_code,200)
        with db.tx() as cur:
            cur.execute('SELECT requests_left,tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone(),{'requests_left':69,'tokens_left':99985})

    def test_http_cancel_while_body_is_read_never_calls_upstream(self):
        job,token,_=self.sandbox();reading=Event();cancelled=Event()
        def cancel():
            self.assertTrue(reading.wait(3))
            with db.tx() as cur:media.cancel(cur,job['conversation_id'],job['id'])
            cancelled.set()
        def body():
            reading.set();self.assertTrue(cancelled.wait(3))
            yield b'{"model":"fixture","max_tokens":100}'
        async def forbidden(*args,**kwargs):raise AssertionError('cancelled request reached upstream')
        with patch.dict(os.environ,{'XIAOBAI_GATEWAY_DEEPSEEK_UPSTREAM':'http://mock/v1','XIAOBAI_GATEWAY_DEEPSEEK_KEY':'fixture'}),patch('httpx.AsyncClient.send',forbidden),ThreadPoolExecutor(max_workers=1) as pool,TestClient(gateway.app) as client:
            future=pool.submit(cancel)
            response=client.post('/v1/models/deepseek/v1/messages',headers={'x-api-key':token},content=body())
            future.result(timeout=3);self.assertEqual(response.status_code,401)
        with db.tx() as cur:
            cur.execute('SELECT requests_left FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['requests_left'],70)

if __name__=='__main__':unittest.main(verbosity=2)
