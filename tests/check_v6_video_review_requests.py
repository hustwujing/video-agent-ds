"""Owned MySQL, actual HTTPS/FFmpeg/processes; no external or paid model calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import patch

import check_v4_discovery_queue as fixtures
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, discovery_models as models, media, maintenance, vision
from shared.errors import Cancelled, OperationError
from shared.settings import DATA, ROOT

sys.path.insert(0, str(ROOT/'experiments/video-agent'))
from core import video_read as review


class ReviewGateway(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def do_POST(self):
        size=int(self.headers['Content-Length'])
        if not 0 < size <= 20*1024*1024:
            self.send_error(413);return
        body=self.rfile.read(size)
        payload=json.loads(body)
        self.server.requests.append({'id':self.headers.get('X-Client-Request-Id'),
            'model':payload['model'],'sha256':hashlib.sha256(body).hexdigest()})
        self.server.entered.set()
        if self.server.behavior=='slow':time.sleep(2)
        if self.server.behavior=='blocked':self.server.release.wait(5)
        content='not valid JSON' if self.server.behavior=='invalid' else json.dumps(
            {'verdict':'pass','summary':'owned HTTPS fixture','issues':[]})
        if self.server.behavior.startswith('rubric'):
            questions=json.loads(payload['messages'][0]['content'][-1]['text'].rsplit('\n',1)[-1])
            self.server.scales = [
                ([item.split('分', 1)[0] for item in q['criteria']],
                 '从 0 分' in q['instructions'] and '到 4 分' in q['instructions'])
                for q in questions.values() if q['type'] == 'score'
            ]
            answers={key:{'noul':.1 if key.startswith('has_') else .9} for key in questions}
            answers.update(verdict={'choice':'pass','confidence':.9},visual_score={'score':4},motion_score={'score':4})
            if self.server.behavior.startswith('rubric_group'):
                answers['noul']={k:answers.pop(k)['noul'] for k,q in questions.items() if q['type']=='noul'}
                if self.server.behavior=='rubric_group_overlap':
                    answers['character_match']=.5
                if self.server.behavior=='rubric_group_missing':
                    answers['noul'].pop('style_consistent')
                if self.server.behavior=='rubric_group_invalid':
                    answers['noul']['character_match']=True
            if self.server.behavior=='rubric_overflow':
                answers['motion_score']=5
            if self.server.behavior=='rubric_bad_choice':answers['verdict']['choice']='banana'
            if self.server.behavior=='rubric_missing_answer':answers.pop('visual_score')
            content=json.dumps({'answers':answers})
        raw=json.dumps({'choices':[{'message':{'content':content},'finish_reason':self.server.finish_reason}]}).encode()
        try:
            self.send_response(self.server.status);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        except (BrokenPipeError,ConnectionResetError,ssl.SSLError):pass


from v6_research_hooks import OwnedRedis


class VideoReviewRequests(OwnedRedis, unittest.TestCase):
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def setUp(self):
        fixtures.DiscoveryQueue.setUp(self)
        self.folder=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='review-request-')
        self.addCleanup(self.folder.cleanup);self.root=Path(self.folder.name)
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
            '-subj','/CN=localhost','-keyout',str(self.root/'key.pem'),'-out',str(self.root/'cert.pem')],
            check=True,capture_output=True,timeout=15)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),ReviewGateway)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.root/'cert.pem',self.root/'key.pem')
        self.server.socket=context.wrap_socket(self.server.socket,server_side=True)
        self.server.requests=[];self.server.behavior='ok';self.server.status=200;self.server.finish_reason='stop';self.server.entered=Event();self.server.release=Event()
        Thread(target=self.server.serve_forever,daemon=True).start()
        def close():
            self.server.release.set();self.server.shutdown();self.server.server_close()
        self.addCleanup(close)
        self.endpoint=f'https://127.0.0.1:{self.server.server_port}/v1/chat/completions'
        self.addCleanup(patch.stopall)
        patch.object(review,'GATEWAY_ENDPOINT',self.endpoint).start()
        trust=ssl.create_default_context(cafile=str(self.root/'cert.pem'));trust.check_hostname=False
        def connection(host,timeout):
            self.assertEqual(host,f'127.0.0.1:{self.server.server_port}')
            return HTTPSConnection(host,timeout=timeout,context=trust)
        patch.object(vision,'HTTPSConnection',side_effect=connection).start()
        os.environ.update(BILIBILI_LLM_GATEWAY_API_KEY='owned-loopback-only',XIAOBAI_VISION_STREAM_ENABLED='0',
            XIAOBAI_VIDEO_REVIEW_TIMEOUT_SECONDS='120')
        self.operations=[];self.expected_rows=None;self.expected_posts=None
        self.jid=self.job('video_read');self.original=media.claim('editing',admission=True)
        self.assertEqual(self.original['id'],self.jid)
        os.environ.update(XIAOBAI_MEDIA_JOB_ID=self.jid,XIAOBAI_MEDIA_JOB_LEASE=self.original['lease'])

    def rows(self):
        with db.tx() as cur:
            cur.execute('SELECT job_id,request_key,kind,state,response,error FROM discovery_model_attempts '
                        'WHERE job_id=%s ORDER BY id LIMIT 3',(self.jid,))
            return cur.fetchall()

    @contextmanager
    def evidence(self):
        with DirectToolEvidence(self._testMethodName,{'execution_id':self.name,'job_id':self.jid,
            'conversation_id':self.original['conversation_id'],'turn_id':self.original['turn_id']}) as proof:
            self.proof=proof
            yield
            def route():
                self.assertTrue(self.operations)
                self.assertTrue(all(name.startswith(('video_review.','discovery_models.','media.','maintenance.')) for name in self.operations))
                return {'matched_count':len(self.operations),'expected_count':len(self.operations)}
            proof.assertion('dedicated_tools_first',route)
            def duplicates():
                rows=self.rows()
                self.assertIsNotNone(self.expected_rows);self.assertIsNotNone(self.expected_posts)
                self.assertEqual(len(rows),self.expected_rows);self.assertEqual(len(self.server.requests),self.expected_posts)
                self.assertLessEqual(len(rows),1)
                return {'submit_count':len(self.server.requests),'resource_count':len(rows),'expected_count':self.expected_posts}
            proof.assertion('no_duplicate_side_effects',duplicates)
            def identity():
                rows=self.rows();keys={row['request_key'] for row in rows}
                for row in rows:self.assertEqual(row['job_id'],self.jid)
                for request in self.server.requests:self.assertIn(request['id'],keys)
                return {'matched_count':len(rows)+len(self.server.requests),'resource_count':len(keys)}
            proof.assertion('original_identity_preserved',identity)

    def call(self,name,invoke,*,point=None):
        self.operations.append(name)
        def failure(error):
            if isinstance(error,OperationError):
                f=error.failure;code,phase,effect=f.code,f.phase,f.side_effect_state
            elif isinstance(error,Cancelled):code,phase,effect='video_review_cancelled','cancellation','none'
            elif isinstance(error,db.LeaseLost):code,phase,effect='video_review_lease_lost','authorization','none'
            elif isinstance(error,RuntimeError) and 'schema drift' in str(error):code,phase,effect='schema_drift','schema_validation','none'
            else:code,phase,effect='case_tool_call_failed','execution','unknown'
            return {'error_code':code,'error_phase':phase,'side_effect_state':effect,'data':{'failed_attempt':1}}
        return self.proof.call(name,invoke,
            lambda result:{'result_category':'original_request_result','submit_count':len(self.server.requests),
                           'result_count':len(self.rows())},failure=failure,injection_point=point)

    def send(self,text='original'):
        return review._shared_vision([{'role':'user','content':[{'type':'text','text':text}]}])

    def clip(self):
        path=self.root/'input.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=128x96:rate=12:duration=1',
            '-c:v','libx264','-threads','1','-preset','ultrafast',str(path)],check=True,capture_output=True,timeout=15)
        return path

    def test_explicit_read_video_valid_response_and_cached_report(self):
        clip=self.clip()
        with self.evidence():
            reports=[self.call('video_review.read_video',lambda:review.read_video(str(clip),mode='understand',
                provider=review.VIDEO_MODEL,include_refs=False)) for _ in range(2)]
            for report in reports:
                self.assertEqual(report['engine'],review.VIDEO_ENGINE)
                self.assertEqual(report['summary'],'owned HTTPS fixture')
                self.assertIsNone(report['fallback_grid_path'])
            self.expected_rows=self.expected_posts=1

    def test_actual_https_completed_reuse_and_changed_input_cannot_resubmit(self):
        with self.evidence():
            first=self.call('video_review.complete',self.send)
            self.assertEqual(self.call('video_review.complete',self.send),first)
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',lambda:self.send('changed'),point='changed_completed_input')
            self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.expected_rows=self.expected_posts=1

    def test_actual_https_timeout_keeps_unknown_and_blocks_all_fallbacks(self):
        self.server.behavior='slow';os.environ['XIAOBAI_VIDEO_REVIEW_TIMEOUT_SECONDS']='1'
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET started_at=NOW(6) WHERE id=%s',(self.jid,))
        with self.evidence():
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='https_slow_headers')
            self.assertEqual(raised.exception.failure.side_effect_state,'unknown')
            original=self.rows()[0];self.assertEqual(original['state'],'unknown')
            for text in ('original','changed'):
                with self.assertRaises(OperationError) as blocked:
                    self.call('video_review.complete',lambda:self.send(text),point='unknown_replay')
                self.assertEqual(blocked.exception.failure.code,'video_review_unknown')
            self.assertEqual(self.rows()[0]['request_key'],original['request_key'])
            self.expected_rows=self.expected_posts=1

    def http_unknown(self,status):
        self.server.status=status
        with self.evidence():
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='https_unknown_status')
            self.assertEqual(raised.exception.failure.code,'video_review_request_failed')
            self.assertIn(f'HTTP {status}',raised.exception.failure.message)
            self.assertEqual(raised.exception.failure.side_effect_state,'unknown')
            original=self.rows()[0];self.assertEqual(original['state'],'unknown')
            self.assertIn(f'HTTP {status}',db.decode(original['error'])['message'])
            with self.assertRaises(OperationError):
                self.call('video_review.complete',self.send,point='unknown_replay')
            self.assertEqual(self.rows()[0]['request_key'],original['request_key'])
            with db.tx() as cur:
                cur.execute("SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_pending) WHERE state='unknown' LIMIT 2")
                self.assertEqual(len(cur.fetchall()),1)
            self.expected_rows=self.expected_posts=1

    def test_actual_https_400_keeps_unknown_occupancy(self):self.http_unknown(400)

    def test_actual_https_500_keeps_unknown_occupancy(self):self.http_unknown(500)

    def test_actual_https_502_keeps_unknown_occupancy(self):self.http_unknown(502)

    def test_actual_https_finish_error_blocks_partial_and_replay(self):
        self.server.finish_reason='error'
        with self.evidence():
            for code in ('video_review_finish_failed','video_review_unknown'):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point='finish_error')
                self.assertEqual(raised.exception.failure.code,code)
                self.assertIn('结束标记',raised.exception.failure.message)
                self.assertEqual(raised.exception.failure.side_effect_state,'unknown')
            original=self.rows()[0]
            self.assertEqual(original['state'],'unknown')
            self.assertIn('结束标记',db.decode(original['error'])['message'])
            self.assertIsNone(original['response'])
            self.expected_rows=self.expected_posts=1

    def test_actual_https_truncated_output_preserves_completed_failure(self):
        self.server.finish_reason='length'
        with self.evidence():
            for point in ('truncated_original_response','truncated_original_repeat'):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point=point)
                self.assertEqual(raised.exception.failure.code,'video_review_output_truncated')
                self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            original=self.rows()[0]
            self.assertEqual(original['state'],'failed')
            self.assertEqual(db.decode(original['error'])['side_effect_state'],'completed')
            self.assertIsNone(original['response'])
            self.expected_rows=self.expected_posts=1

    def rubric_response(self,behavior,*,valid=False):
        self.server.behavior=behavior;clip=self.clip()
        with self.evidence():
            for _ in range(2):
                invoke=lambda:review.read_video(str(clip),mode='qc_audit',provider='auto',include_refs=False)
                if valid:
                    report=self.call('video_review.read_video',invoke)
                    self.assertTrue(report['passed']);self.assertEqual(report['verdict'],'pass')
                else:
                    with self.assertRaises(OperationError) as raised:
                        self.call('video_review.read_video',invoke,point='invalid_rubric_answer')
                    self.assertEqual(raised.exception.failure.code,'video_review_result_invalid')
                    if behavior in ('rubric_overflow', 'rubric_missing_answer'):
                        self.assertIn('0–4', raised.exception.failure.message)
                    self.assertIn('人工审片', raised.exception.failure.guidance)
                    self.assertFalse(raised.exception.failure.retryable)
                    self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.assertEqual(self.server.scales, [(list('01234'), True)] * 2)
            raw=json.loads(db.decode(self.rows()[0]['response']))
            if behavior=='rubric_group':
                self.assertEqual(raw['answers']['noul']['character_match'],.9)
                self.assertNotIn('character_match',raw['answers'])
            if behavior=='rubric_bad_choice':self.assertEqual(raw['answers']['verdict']['choice'],'banana')
            if behavior=='rubric_missing_answer':self.assertNotIn('visual_score',raw['answers'])
            self.expected_rows=self.expected_posts=1

    def test_actual_https_rubric_invalid_choice_is_not_pass(self):self.rubric_response('rubric_bad_choice')

    def test_actual_https_rubric_missing_answer_is_not_pass(self):self.rubric_response('rubric_missing_answer')

    def test_actual_https_valid_rubric_preserves_actual_answers(self):self.rubric_response('rubric',valid=True)

    def test_rubric_grouped_probabilities_reuse_receipt(self):
        self.rubric_response('rubric_group',valid=True)

    def test_rubric_overlapping_answers_rejected(self):
        self.rubric_response('rubric_group_overlap')

    def test_rubric_grouped_missing_rejected(self):
        self.rubric_response('rubric_group_missing')

    def test_rubric_grouped_boolean_rejected(self):
        self.rubric_response('rubric_group_invalid')

    def test_rubric_score_beyond_four_rejected(self):
        self.rubric_response('rubric_overflow')

    def test_lease_expiry_during_https_preserves_complete_original_receipt(self):
        self.server.behavior='blocked'
        waiting=Event();original_progress=media.progress
        def progress(job,phase,**kwargs):
            result=original_progress(job,phase,**kwargs)
            if phase=='video_analyzing':waiting.set()
            return result
        def run():
            with patch.object(media,'progress',side_effect=progress),ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(copy_context().run,self.send)
                self.assertTrue(self.server.entered.wait(3))
                self.assertTrue(waiting.wait(3))
                with db.tx() as cur:
                    cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(self.jid,))
                self.server.release.set()
                return future.result(timeout=5)
        with self.evidence():
            response=self.call('video_review.complete',run,point='lease_expired_after_send')
            self.assertEqual(db.decode(self.rows()[0]['response']),response)
            self.assertEqual(self.rows()[0]['state'],'completed')
            with self.assertRaises(db.LeaseLost):
                self.call('media.finish',lambda:media.finish(self.original,result={'stale':True}),point='stale_parent_publish')
            with db.tx() as cur:
                cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
                self.assertIsNone(cur.fetchone()['result'])
            self.expected_rows=self.expected_posts=1

    def test_explicit_video_review_invalid_completed_json_never_falls_back(self):
        self.server.behavior='invalid'
        clip=self.clip()
        with self.evidence():
            for _ in range(2):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.read_video',lambda:review.read_video(str(clip),mode='understand',
                        provider=review.VIDEO_MODEL,include_refs=False),point='invalid_completed_json')
                self.assertEqual(raised.exception.failure.code,'video_review_result_invalid')
                self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.assertEqual(db.decode(self.rows()[0]['response']),'not valid JSON')
            self.expected_rows=self.expected_posts=1

    def test_default_decision_invalid_result_never_tries_narrative_model(self):
        clip=self.clip()
        with self.evidence():
            for provider in ('auto',review.DECISION_MODEL):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.read_video',lambda:review.read_video(str(clip),mode='qc_audit',
                        provider=provider,include_refs=False),point='invalid_decision_result')
                self.assertEqual(raised.exception.failure.code,'video_review_result_invalid')
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.expected_rows=self.expected_posts=1

    def test_cancel_during_actual_https_keeps_receipt_without_parent_publication(self):
        self.server.behavior='blocked'
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(self.original['conversation_id'],))
            original_workspace=cur.fetchone()['workspace']
        def run():
            with ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(copy_context().run,self.send)
                self.assertTrue(self.server.entered.wait(3))
                with db.tx() as cur:media.cancel(cur,self.original['conversation_id'],self.jid)
                self.server.release.set()
                return future.result(timeout=5)
        with self.evidence():
            self.call('video_review.complete',run)
            self.assertEqual(self.call('media.finish',lambda:media.finish(self.original,result={'original_model_received':True})), 'cancelled')
            with db.tx() as cur:
                cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(self.jid,));row=cur.fetchone()
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(self.original['conversation_id'],))
                self.assertEqual(cur.fetchone()['workspace'],original_workspace)
                cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND status IN ('queued','running') LIMIT 2",
                            (self.original['conversation_id'],))
                self.assertFalse(cur.fetchall())
            self.assertEqual(row['status'],'cancelled')
            self.assertTrue(db.decode(row['result'])['original_model_received'])
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.expected_rows=self.expected_posts=1

    def test_pre_send_progress_failure_records_none_without_https(self):
        with self.evidence():
            with patch.object(media,'progress',side_effect=db.LeaseLost()):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point='pre_send_progress_failure')
            self.assertEqual(raised.exception.failure.side_effect_state,'none')
            original=self.rows()[0];self.assertEqual(original['state'],'failed')
            self.assertEqual(db.decode(original['error'])['side_effect_state'],'none')
            with self.assertRaises(OperationError) as repeated:
                self.call('video_review.complete',self.send,point='pre_send_failure_repeat')
            self.assertEqual(repeated.exception.failure.side_effect_state,'none')
            self.assertEqual(self.rows()[0]['request_key'],original['request_key'])
            self.expected_rows=1;self.expected_posts=0

    def test_completed_response_storage_failure_recovers_original_without_https_replay(self):
        original=models.receipt;attempts=[]
        def receipt(*args,**kwargs):
            attempts.append(args[1])
            if len(attempts)==1:raise OSError('owned receipt write failure')
            return original(*args,**kwargs)
        with self.evidence():
            with patch.object(models,'receipt',side_effect=receipt):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point='original_receipt_storage_failure')
            self.assertEqual(raised.exception.failure.code,'video_review_receipt_failed')
            self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            self.assertEqual(len(attempts),2);self.assertEqual(len(set(attempts)),1)
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.assertEqual(self.call('video_review.complete',self.send),db.decode(self.rows()[0]['response']))
            self.expected_rows=self.expected_posts=1

    def test_both_receipt_writes_fail_then_original_receipt_reconciles_without_resend(self):
        original=models.receipt;attempts=[]
        def failed(*args,**kwargs):
            attempts.append((args,kwargs))
            raise OSError('owned persistent SQL failure')
        with self.evidence():
            with patch.object(models,'receipt',side_effect=failed):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point='both_receipt_writes_failed')
            self.assertEqual(raised.exception.failure.side_effect_state,'completed')
            self.assertEqual(len(attempts),2);self.assertEqual(attempts[0],attempts[1])
            self.assertEqual(self.rows()[0]['state'],'started')
            with self.assertRaises(OperationError) as blocked:
                self.call('video_review.complete',self.send,point='unsettled_original_replay')
            self.assertEqual(blocked.exception.failure.code,'video_review_unknown')
            args,kwargs=attempts[0]
            self.call('discovery_models.receipt',lambda:original(*args,**kwargs))
            self.assertEqual(self.call('video_review.complete',self.send),kwargs['result'])
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.expected_rows=self.expected_posts=1

    def test_original_deadline_and_expired_lease_reject_before_https(self):
        with self.evidence():
            with db.tx() as cur:cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 121 SECOND WHERE id=%s',(self.jid,))
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='original_deadline_expired')
            self.assertEqual(raised.exception.failure.code,'video_review_deadline')
            with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(self.jid,))
            with self.assertRaises(db.LeaseLost):
                self.call('video_review.complete',self.send,point='original_lease_expired')
            self.expected_rows=self.expected_posts=0

    def test_cancel_before_send_and_late_receipt_never_reopen_parent(self):
        with self.evidence():
            payload={'max_tokens':8192,'request_sha256':'1'*64}
            token,_=self.call('discovery_models.reserve',lambda:models.reserve(self.original,'video_review',payload))
            with db.tx() as cur:media.cancel(cur,self.original['conversation_id'],self.jid)
            self.assertEqual(self.call('media.finish',lambda:media.finish(self.original,result={})), 'cancelled')
            self.call('discovery_models.receipt',lambda:models.receipt(self.jid,token,result='late original'))
            with self.assertRaises(db.LeaseLost):
                self.call('video_review.complete',self.send,point='cancelled_parent')
            with db.tx() as cur:
                cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(self.jid,));parent=cur.fetchone()
                cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status IN ('queued','running') LIMIT 3",
                            (self.original['conversation_id'],));continuations=cur.fetchall()
            self.assertEqual(parent['status'],'cancelled')
            # A cancellation notification may be queued; it cannot schedule a
            # new media request or grant another execution of the old request.
            self.assertLessEqual(len(continuations),1)
            self.assertEqual(self.rows()[0]['state'],'completed')
            self.expected_rows=1;self.expected_posts=0

    def test_cancelled_running_job_cannot_reserve_first_request(self):
        with self.evidence():
            with db.tx() as cur:media.cancel(cur,self.original['conversation_id'],self.jid)
            with self.assertRaises(Cancelled):
                self.call('video_review.complete',self.send,point='cancel_before_request')
            self.expected_rows=self.expected_posts=0

    def test_process_exit_after_reservation_keeps_started_original(self):
        script='''from shared import discovery_models as m\nimport json,os\nj=json.loads(os.environ['OWNED_REVIEW_JOB'])\nm.reserve(j,'video_review',{'max_tokens':8192,'request_sha256':'1'*64})\nos._exit(27)\n'''
        env=dict(os.environ);env['OWNED_REVIEW_JOB']=json.dumps({'id':self.jid,'lease':self.original['lease']})
        with self.evidence():
            process=self.call('video_review.reservation_process',lambda:subprocess.run([sys.executable,'-c',script],
                cwd=ROOT,env=env,capture_output=True,timeout=20))
            self.assertEqual(process.returncode,27);self.assertEqual(self.rows()[0]['state'],'started')
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='crashed_original_replay')
            self.assertEqual(raised.exception.failure.code,'video_review_unknown')
            self.expected_rows=1;self.expected_posts=0

    def test_concurrent_connections_share_one_original_request(self):
        gate=Barrier(2);payload={'max_tokens':8192,'request_sha256':'1'*64}
        def reserve():
            gate.wait(5)
            try:return models.reserve(self.original,'video_review',payload)[0]
            except OperationError as error:
                self.assertEqual(error.failure.code,'video_review_unknown');return None
        with self.evidence():
            def run():
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures=[pool.submit(copy_context().run,reserve) for _ in range(2)]
                    return [future.result() for future in futures]
            tokens=self.call('discovery_models.concurrent_reserve',run,point='concurrent_original_request')
            self.assertEqual(sum(token is not None for token in tokens),1)
            self.expected_rows=1;self.expected_posts=0

    def test_review_and_discovery_share_global_inflight_and_rate(self):
        os.environ['XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT']='1'
        self.job('image_search');other=media.claim('discovery',admission=True)
        payload={'max_output_tokens':200}
        with self.evidence():
            key,_=self.call('discovery_models.reserve',lambda:models.reserve(other,'responses',payload))
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='global_capacity')
            self.assertEqual(raised.exception.failure.code,'video_review_busy')
            self.call('discovery_models.receipt',lambda:models.receipt(other['id'],key,result={'done':True}))
            os.environ['XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE']='1'
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',self.send,point='global_rate')
            self.assertEqual(raised.exception.failure.code,'video_review_rate_limit')
            self.expected_rows=self.expected_posts=0

    def test_missing_job_and_forged_reference_request_never_send(self):
        with self.evidence():
            with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':''}):
                with self.assertRaises(OperationError) as raised:
                    self.call('video_review.complete',self.send,point='missing_original_job')
                self.assertEqual(raised.exception.failure.code,'video_review_job_required')
            with self.assertRaises(OperationError) as raised:
                self.call('video_review.complete',lambda:review._shared_vision([],request_id='a'*32),point='forged_reference_request')
            self.assertEqual(raised.exception.failure.code,'video_review_request_scope')
            self.expected_rows=self.expected_posts=0

    def test_reference_analysis_keeps_existing_original_request(self):
        from shared import video_analysis
        clip = self.clip()
        ref = {'sha256': hashlib.sha256(clip.read_bytes()).hexdigest(), 'size': clip.stat().st_size}
        operation = {'action': 'create', 'asset_id': db.ident(), 'user_confirmed': True}
        with db.tx() as cur:
            cur.execute('SELECT * FROM conversations WHERE id=%s FOR UPDATE', (self.original['conversation_id'],))
            parent = cur.fetchone()
            prepared = video_analysis.prepare(cur, parent, operation, {})
            scope = video_analysis.bind(cur, parent, self.jid, prepared, operation,
                                        {'asset_id': operation['asset_id'], 'object_ref': ref})
            cur.execute("UPDATE media_jobs SET kind='reference_analyze',payload=%s WHERE id=%s AND lease=%s",
                        (db.encode({'_analysis': scope}), self.jid, self.original['lease']))
            self.assertEqual(cur.rowcount, 1)
        video_analysis.record_prepared(self.original,
            {'metadata': {'status': 'prepared'}, 'files': {'runs/input.mp4': ref}},
            {'object_ref': ref, 'window': [0, 1]})
        model = scope['effective_settings']['model']
        payload = {'max_tokens': 4096, 'model': model, 'analysis_step': 0, 'clip_sha256': ref['sha256']}
        with self.evidence():
            def request():return models.invoke('reference_analysis',payload,
                lambda key:review._shared_vision([{'role':'user','content':'owned reference'}],
                                                model=model,request_id=key,max_tokens=4096))
            first=self.call('discovery_models.invoke',request)
            self.assertEqual(self.call('discovery_models.invoke',request),first)
            self.assertEqual(self.rows()[0]['kind'],'reference_analysis')
            self.assertEqual(self.server.requests[0]['model'], model)
            with db.tx() as cur:
                current = media.owned(cur, self.original, lock=True)
                self.assertEqual(video_analysis.model_scope(current)['slots'], {'0': db.fingerprint(['reference_analysis', payload])})
            self.expected_rows=self.expected_posts=1

    def test_expired_unknown_keeps_identity_after_late_receipt(self):
        from shared.external_reconciliation import expire_discovery
        with self.evidence():
            key,_=self.call('discovery_models.reserve',lambda:models.reserve(self.original,'video_review',
                {'max_tokens':8192,'request_sha256':'1'*64}))
            with db.tx() as cur:
                cur.execute('UPDATE discovery_model_attempts SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND '
                            'WHERE job_id=%s AND request_key=%s',(self.jid,key))
            self.assertTrue(self.call('discovery_models.expire',expire_discovery))
            self.call('discovery_models.receipt',lambda:models.receipt(self.jid,key,result='late original'))
            self.assertEqual(self.rows()[0]['state'],'expired_unknown')
            self.assertEqual(db.decode(self.rows()[0]['response']),'late original')
            with self.assertRaises(OperationError):
                self.call('video_review.complete',self.send,point='expired_original_replay')
            self.expected_rows=1;self.expected_posts=0

    def test_offline_exact_comment_migration_preserves_rows_and_rejects_drift(self):
        from scripts import migrate_storyboards
        with self.evidence(),maintenance.offline(test_database=True):
            for job_comment,kind_comment in (
                ('原素材发现任务','responses/image_filter'),
                ('原素材发现或参考分析任务','responses/image_filter/reference_analysis')):
                with db.connect(autocommit=True) as conn,conn.cursor() as cur:
                    cur.execute('ALTER TABLE discovery_model_attempts MODIFY job_id CHAR(32) CHARACTER SET ascii '
                        'COLLATE ascii_bin NOT NULL COMMENT %s, MODIFY kind VARCHAR(32) CHARACTER SET ascii '
                        'COLLATE ascii_bin NOT NULL COMMENT %s',(job_comment,kind_comment))
                before=maintenance.data_fingerprints()
                self.call('maintenance.storyboards',migrate_storyboards.apply)
                after=maintenance.data_fingerprints()
                # The offline guard renews its own lease independently of the schema change.
                for snapshot in (before, after):
                    snapshot.pop('database_maintenance')
                self.assertEqual(before, after)
            self.call('maintenance.storyboards',migrate_storyboards.apply)
            with db.connect(autocommit=True) as conn,conn.cursor() as cur:
                cur.execute("ALTER TABLE discovery_model_attempts MODIFY kind VARCHAR(32) CHARACTER SET ascii "
                    "COLLATE ascii_bin NOT NULL COMMENT 'owned-unknown-comment-drift'")
            with self.assertRaisesRegex(RuntimeError,'schema drift'):
                self.call('maintenance.storyboards',migrate_storyboards.apply,point='unknown_comment_drift')
            self.expected_rows=self.expected_posts=0


if __name__=='__main__':unittest.main(verbosity=2)
