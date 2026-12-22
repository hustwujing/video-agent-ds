"""Owned loopback/real files/SQLite predicates; no MySQL, cloud or services."""
import ast
from collections import deque
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import user_case_journal as journal
import run_real_user_chaos_matrix as entry
import run_real_v3_director_extensions as director


class HelpPath(unittest.TestCase):
    def test_single_model_turn_without_tool_has_exact_service_edges(self):
        from user_help_acceptance import verify_path
        from copy import deepcopy
        roles = {'api':'api','director':'dsh'}
        data = [dict(event=event, line=i, source_id='director' if i else 'api',
                     sha256=str(i), identities=dict(conversation_id='owned', turn_id='turn'))
                for i,event in enumerate(['http.end','turn.start','model.http.start','model.http.end','turn.end'])]
        for row in data[2:4]:
            row['identities']['model_request_id']='request'
        data[3]['outcome']='completed'
        data[4]['status']='completed'
        self.assertEqual(verify_path(data,roles,'owned','turn'),['1','2','3','4'])
        mismatch = deepcopy(data)
        mismatch[3]['identities']['model_request_id']='other'
        for rows in (data[1:], data[:-1], data[:2]+data[3:], data+data[2:4], mismatch,
                     data+[dict(data[2],event='mcp.start')], data+[dict(data[2],event='job.start')]):
            with self.assertRaises(ValueError):
                verify_path(rows,roles,'owned','turn')


class UserCaseJournal(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.enterContext(patch.object(journal,'DATA',self.root))
        self.enterContext(patch.object(entry.db,'tx',side_effect=AssertionError('no MySQL')))
        self.output=io.StringIO();self.enterContext(redirect_stdout(self.output))
        self.calls=[];self.responses=deque()
        outer=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def handle_call(self):
                raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
                outer.calls.append((self.command,self.path,raw))
                state=json.loads(outer.client.journal.path.read_text()) if outer.client.journal else None
                if self.command!='GET':
                    outer.assertIsNotNone(state);outer.assertEqual(state['requests'][-1]['state'],'intent')
                    outer.assertEqual(state['requests'][-1]['attempts'],1 if len(outer.calls)==1 else state['requests'][-1]['attempts'])
                status,payload,mode=outer.responses.popleft()
                body=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
                self.send_response(status)
                if mode=='limit':
                    self.send_header('X-Request-ID','a'*32)
                    self.send_header('X-Trace-ID','b'*32)
                    self.send_header('Retry-After','3')
                if mode=='redirect':self.send_header('Location','/api/other')
                self.send_header('Content-Type','application/json');self.end_headers()
                try:
                    if mode=='slow':
                        for ch in body:
                            self.wfile.write(bytes([ch]));self.wfile.flush();time.sleep(.04)
                    else:self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass
            do_POST=do_GET=do_PUT=do_DELETE=handle_call
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler);self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.01},daemon=True);self.thread.start()
        self.addCleanup(self.stop_server)
        self.enterContext(patch.object(entry,'BASE','http://127.0.0.1:'+str(self.server.server_port)))
        self.client=entry.Client();self.client.cid='a'*32

    def stop_server(self):
        self.server.shutdown();self.server.server_close();self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def reply(self,status=202,payload=None,mode='normal'):
        self.responses.append((status,{'turn_id':'b'*32} if payload is None else payload,mode))

    def test_burst_preserves_initial_requests_and_respects_per_process_rate(self):
        with patch.dict(os.environ, XIAOBAI_API_INSTANCE_COUNT='2', XIAOBAI_CLUSTER_SUBMIT_RPS='11',
                        XIAOBAI_CLUSTER_SUBMIT_RATE_BURST='9'):
            self.assertEqual(entry.submission_delays(11), [0]*5 + [.2]*6)
            self.assertEqual(entry.submission_delays(2), [0,0])
            with self.assertRaises(ValueError):
                entry.submission_delays(102)

    def test_rejected_message_keeps_server_ids_without_retry(self):
        self.reply(429,{'detail':'当前账号任务较多，请等待已有任务完成','waiting':True},'limit')
        self.client.message('owned synthetic','original-request',expected=(202,429))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.client.rejection,dict(trace='b'*32,request='a'*32,retry='3',status=429))
        self.assertIsNone(self.client.last_turn_id)

    def test_exact_message_intent_before_actual_post_and_private_receipt(self):
        self.reply();self.client.message('owned synthetic','original-request')
        state=json.loads(self.client.journal.path.read_text());record=state['requests'][0]
        self.assertEqual(json.loads(record['body'])['request_id'],'original-request')
        self.assertEqual(record['receipt']['turn_id'],'b'*32);self.assertEqual(record['state'],'received')
        self.assertEqual(self.client.journal.path.stat().st_mode&0o777,0o600)
        self.assertEqual(self.client.journal.directory.stat().st_mode&0o777,0o700)
        self.assertEqual(state['identity']['last_turn_id'],'b'*32)
        self.assertNotIn('owned synthetic',self.output.getvalue());self.assertEqual(len(self.calls),1)

    def test_unknown_500_is_one_post_and_forbids_new_message_and_cleanup(self):
        self.reply(500,{'detail':'not a public receipt'})
        with self.assertRaises(RuntimeError):self.client.message('owned','same')
        with self.assertRaises(RuntimeError):self.client.message('owned','different')
        with patch.object(entry.owned_case_cleanup,'finish') as cleanup:
            with self.assertRaises(entry.owned_case_cleanup.CleanupIncomplete):self.client.cleanup()
            cleanup.assert_not_called()
        self.assertEqual(len(self.calls),1);self.assertTrue(self.client.journal.blocked)
        state=json.loads(self.client.journal.path.read_text())
        self.assertEqual(state['requests'][0]['state'],'unknown');self.assertFalse(state['cleanup_complete'])

    def test_malformed_and_redirect_mutation_remain_unknown_without_followup(self):
        for mode,status,body in [('normal',202,b'{bad'),('redirect',302,{})]:
            with self.subTest(mode=mode):
                self.client=entry.Client();before=len(self.calls);self.reply(status,body,mode)
                with self.assertRaises((ValueError,RuntimeError)):self.client.call('POST','/api/conversations',{})
                self.assertTrue(self.client.journal.blocked);self.assertEqual(len(self.calls),before+1)

    def test_response_limit_and_slow_drip_obey_total_deadline(self):
        self.reply(202,b'"'+b'x'*(journal.MAX_BODY+5)+b'"')
        with self.assertRaisesRegex(ValueError,'two MiB'):self.client.call('POST','/api/conversations',{})
        self.assertTrue(self.client.journal.blocked)
        self.client=entry.Client();self.client.deadline=time.monotonic()+.15
        self.reply(202,{'turn_id':'z'*100},'slow');started=time.monotonic()
        with self.assertRaises(TimeoutError):self.client.call('POST','/api/conversations',{})
        self.assertLess(time.monotonic()-started,1);self.assertTrue(self.client.journal.blocked)

    def test_known_admission_wait_preserves_exact_request_and_count_bound(self):
        self.reply(503,{'waiting':True});self.reply()
        with patch.object(entry.time,'sleep'):self.client.message('owned','fixed')
        self.assertEqual(len(self.calls),2);self.assertEqual(self.calls[0],self.calls[1])
        self.assertEqual(len(self.client.journal.state['requests']),1)
        self.assertEqual(self.client.journal.state['requests'][0]['attempts'],2)
        self.assertFalse(self.client.journal.blocked)

    def test_expected_conflict_is_known_rejection_and_does_not_break_original_case(self):
        self.reply(409,{'detail':'original conflict'});status,_=self.client.message('owned','same',expected=(409,))
        self.assertEqual(status,409);self.assertFalse(self.client.journal.blocked)
        self.reply();self.client.message('owned','next');self.assertEqual(len(self.calls),2)

    def test_disk_failure_before_send_and_after_response_never_replays(self):
        self.client.ensure_journal()
        with patch.object(self.client.journal,'_sync',side_effect=OSError('controlled disk')):
            with self.assertRaises(OSError):self.client.message('owned','intent')
        self.assertFalse(self.calls)
        self.client=entry.Client();self.reply();j=self.client.ensure_journal();original=j.save
        def save():
            if j.state['requests'] and j.state['requests'][-1]['state']=='received':raise OSError('receipt disk')
            return original()
        with patch.object(j,'save',side_effect=save):
            with self.assertRaises(OSError):self.client.message('owned','receipt')
        self.assertEqual(len(self.calls),1);self.assertTrue(j.blocked)
        with self.assertRaises(RuntimeError):self.client.message('owned','again')
        self.assertEqual(len(self.calls),1)

    def test_registration_unknown_preserves_credentials_before_start_return(self):
        self.reply(500,{});self.client=entry.Client()
        with self.assertRaises(RuntimeError):self.client.start('owned')
        state=json.loads(self.client.journal.path.read_text())
        self.assertTrue(state['identity']['username'].startswith('real-user-'))
        self.assertEqual(json.loads(state['requests'][0]['body'])['password'],state['identity']['password'])
        self.assertNotIn(state['identity']['password'],self.output.getvalue())
        entry.db.tx.assert_not_called()

    def test_upload_posts_once_with_digest_only_and_records_asset(self):
        import hashlib
        import live_attachment as direct
        body = b'private-fixture\xff'
        aid = 'd'*32
        url = (direct.BOSS_PUBLIC + '/fixture/uploads/direct/' + 'a'*32 +
               '?partNumber=1&uploadId=owned&X-Amz-SignedHeaders=content-length%3Bhost' +
               '&X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=' + 'c'*64)
        self.reply(201, dict(id=aid, part_size=direct.PART, expires_at=int(time.time())+120,
                             parts=[dict(part_number=1,size=len(body),headers={},url=url)]))
        self.reply(201, dict(id=aid, name=aid+'-owned.bin'))
        with patch.object(direct, 'exchange') as send:
            self.assertEqual(self.client.upload('owned.bin',body), aid)
            send.assert_called_once_with(url, 'PUT', body, 4096)
        raw = self.client.journal.path.read_text()
        state = json.loads(raw)
        base = '/api/conversations/' + self.client.cid + '/assets/'
        self.assertEqual([path for method,path,payload in self.calls], [base+'prepare', base+'commit'])
        self.assertEqual([json.loads(payload) for _,_,payload in self.calls],
                         [dict(name='owned.bin',size=len(body)), dict(id=aid)])
        self.assertEqual([row['receipt'] for row in state['requests']], [{'id':aid}]*2)
        self.assertEqual(state['uploads'][0]['sha256'], hashlib.sha256(body).hexdigest())
        self.assertEqual(state['uploads'][0]['phase'], 'verified')
        for value in ('private-fixture', 'X-Amz', 'uploadId', direct.BOSS_PUBLIC):
            self.assertNotIn(value, raw)

    def test_journal_budget_exhaustion_and_changed_identity_stop_before_send(self):
        j=self.client.ensure_journal();j.identity(uid='a'*32)
        with self.assertRaises(ValueError):j.identity(uid='b'*32)
        j.state['requests']=[{}]*journal.MAX_RECORDS
        with self.assertRaises(ValueError):self.client.message('owned','over-bound')
        self.assertFalse(self.calls)

    def test_sql_lists_have_overflow_sentinels_and_preserve_original_pk_order(self):
        cur=Mock();cur.fetchall.side_effect=[[{'id':'t'}],[{'pk_id':2,'id':'b','result_bytes':2,'result':'{}'}, {'pk_id':1,'id':'a','result_bytes':None,'result':None}]]
        cur.fetchone.return_value={'active_run':None}
        @contextmanager
        def tx():yield cur
        with patch.object(entry.db,'tx',tx):turns,jobs,parent=entry.database_rows(self.client)
        self.assertEqual([r['id'] for r in jobs],['a','b'])
        sqls=[c.args[0] for c in cur.execute.call_args_list]
        self.assertIn('LIMIT 65',sqls[0]);self.assertIn('LIMIT 33',sqls[1]);self.assertIn('ORDER BY run_id,status,id',sqls[1])
        cur.fetchall.side_effect=[[{}]*65,[]]
        with patch.object(entry.db,'tx',tx),self.assertRaises(ValueError):entry.database_rows(self.client)

    def test_no_media_tasks_accepts_actual_driver_empty_tuple(self):
        from pymysql.cursors import DictCursor
        cursor=DictCursor(None);cursor._rows=();cursor._executed='controlled empty result'
        empty=cursor.fetchall()
        self.assertIsInstance(empty,tuple)
        cur=Mock();cur.fetchall.side_effect=[[{'id':'t','status':'completed'}],empty]
        cur.fetchone.return_value={'active_run':None,'checkpoint':'original'}
        @contextmanager
        def tx():yield cur
        with patch.object(entry.db,'tx',tx):turns,jobs,parent=entry.database_rows(self.client)
        self.assertEqual(turns,[{'id':'t','status':'completed'}]);self.assertEqual(jobs,[])
        self.assertEqual(parent['checkpoint'],'original');self.assertEqual(cur.execute.call_count,3)

    def test_nested_deadline_restores_prior_timer_and_does_not_extend_it(self):
        started=time.monotonic()
        with self.assertRaises(TimeoutError):
            with journal.wall_deadline(.05):
                with journal.wall_deadline(1):time.sleep(.2)
        self.assertLess(time.monotonic()-started,.5);self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0],0)

    def test_native_success_receipt_is_absent_when_cleanup_fails(self):
        client=Mock();client.cid='a'*32;client.cleanup.side_effect=RuntimeError('controlled cleanup')
        with patch.object(director,'Client',return_value=client),patch.object(director,'database_rows',return_value=([{'status':'completed'}],[],{})), \
                patch.object(director,'public_text',return_value='华强现成方案'),patch.object(director,'emit') as emit:
            client.start.return_value=client
            with self.assertRaises(RuntimeError):director.director_native_tool_first()
            emit.assert_not_called()

    def test_restart_default_requires_explicit_exclusive_window_before_identity(self):
        import sys
        with patch.dict(os.environ,{'XIAOBAI_RUN_REAL_USER_CHAOS':'1'}),patch.object(sys,'argv',['entry']), \
                patch.object(entry,'Client') as create:
            with self.assertRaisesRegex(ValueError,'exclusive'):entry.main()
            create.assert_not_called()

    def test_handoff_real_nullable_schema_and_cancelled_cas_rollback(self):
        root=Path(__file__).resolve().parents[1];schema=(root/'shared/schema.sql').read_text()
        self.assertIn('trace_id CHAR(32), cancel_requested DATETIME(6)',schema)
        tree=ast.parse((root/'tests/run_real_v3_director_extensions.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='finish_seed')
        sqls=[ast.literal_eval(n.args[0]) for n in ast.walk(fn) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=='execute']
        self.assertEqual(len(sqls),2);self.assertIn('director_cancel_requested IS NULL',sqls[0]);self.assertIn('cancel_requested IS NULL',sqls[1])
        with sqlite3.connect(':memory:') as conn:
            conn.execute('CREATE TABLE conversations(id TEXT,owner_id TEXT,lease TEXT,lease_until TEXT,director_turn_id TEXT,director_cancel_requested TEXT,is_deleted INTEGER)')
            conn.execute('CREATE TABLE turns(id TEXT,conversation_id TEXT,owner_id TEXT,status TEXT,cancel_requested TEXT,is_deleted INTEGER,mtime TEXT)')
            for cancelled in ('none','parent','turn','late_terminal'):
                conn.execute('DELETE FROM conversations');conn.execute('DELETE FROM turns')
                conn.execute('INSERT INTO conversations VALUES(?,?,?,?,?,?,?)',('cid','uid','lease','2099-01-01','tid',None if cancelled!='parent' else '2026-01-01',0))
                conn.execute('INSERT INTO turns VALUES(?,?,?,?,?,?,?)',('tid','cid','uid','cancelled' if cancelled=='late_terminal' else 'running','2026-01-01' if cancelled=='turn' else None,0,None));conn.commit()
                try:
                    with conn:
                        for sql,args in zip(sqls,[('cid','uid','lease','tid'),('tid','cid','uid')]):
                            query=sql.replace(' FORCE INDEX(uk_turn_id)','').replace('NOW(6)',"'2026-12-16'").replace('%s','?')
                            if conn.execute(query,args).rowcount!=1:raise RuntimeError('original CAS rejected')
                    self.assertEqual(cancelled,'none')
                except RuntimeError:
                    self.assertNotEqual(cancelled,'none')
                    self.assertEqual(conn.execute('SELECT lease FROM conversations').fetchone()[0],'lease')

    def test_actual_handoff_late_cancel_releases_no_material_and_keeps_intent(self):
        for rejected in ('parent','turn'):
            case={'uid':'a'*32,'cid':'b'*32,'tid':'c'*32,'lease':'d'*32,'username':'real-material-'+'a'*12}
            with patch.object(director,'DATA',self.root):case['_handoff']=director.SeedHandoff(case)
            class Cursor:
                rowcount=1
                def execute(inner,sql,args):
                    inner.rowcount=0 if (('UPDATE conversations' in sql)==(rejected=='parent')) else 1
            cursor=Cursor()
            @contextmanager
            def tx():yield cursor
            with patch.object(director.db,'tx',tx),patch.object(director.materials,'release') as release:
                with self.assertRaises(RuntimeError):director.finish_seed(case)
                release.assert_not_called()
            self.assertTrue((case['_handoff'].path/'handoff-intent.json').is_file())
            self.assertFalse((case['_handoff'].path/'handoff-complete.json').exists())

    def test_borrowed_export_client_keeps_its_own_explicit_journal_protocol(self):
        import run_real_material_exports as exports
        original=entry.Client()
        with patch.object(exports,'call_once',return_value=(200,{'status':'owned'})) as own_call:
            exported=exports.ExportClient();self.assertEqual(exported.call('GET','/api/me')[0],200)
            own_call.assert_called_once();self.assertIsNone(exported.journal)
        self.assertIsNone(original.journal)

    def test_parseable_success_missing_original_identity_is_unknown_before_unlock(self):
        cases=[('/api/conversations',200,{}),('/api/conversations/'+self.client.cid+'/messages',202,{}),
               ('/api/conversations/'+self.client.cid+'/assets?name=a',201,{}),
               ('/api/conversations/'+self.client.cid+'/assets',201,{'id':'bad'}),
               ('/api/conversations/'+self.client.cid+'/interactions/'+'d'*32+'/responses',202,{}),
               ('/api/conversations',201,{'id':'not-an-original-id'})]
        for path,status,payload in cases:
            self.client=entry.Client();self.reply(status,payload);before=len(self.calls)
            with self.assertRaises(ValueError):self.client.call('POST',path,{})
            self.assertTrue(self.client.journal.blocked)
            self.assertEqual(self.client.journal.state['requests'][0]['state'],'unknown')
            with self.assertRaises(RuntimeError):self.client.call('POST',path,{})
            self.assertEqual(len(self.calls),before+1)

    def test_successful_logout_needs_no_new_identity_and_releases_journal(self):
        self.reply(200,{})
        self.assertEqual(self.client.call('POST','/api/logout')[0],200)
        self.assertFalse(self.client.journal.blocked)
