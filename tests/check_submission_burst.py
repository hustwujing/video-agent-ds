"""Real isolated MySQL/API submission burst, controlled clock, no task executor."""
import unittest
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import httpx
from check_multi_api import port
from unittest.mock import patch
from fastapi.testclient import TestClient
from check_real_machine_expansion import RealMySQL
from shared import accounts, db
from shared.api_gate import Gate


class SubmissionBurst(RealMySQL):
    @classmethod
    def setUpClass(cls):
        from isolated_cache import isolated_cache
        super().setUpClass()
        cls.addClassCleanup(super().tearDownClass)
        cls.enterClassContext(isolated_cache(Path(os.environ['XIAOBAI_DATA'])/'tmp'))

    @classmethod
    def tearDownClass(cls):
        pass  # Class cleanups close the cache before restoring SQL settings.

    def setUp(self):
        from api.main import app
        self.app = app
        self.enterContext(patch.dict('os.environ', {
            'XIAOBAI_API_INSTANCE_COUNT':'2', 'XIAOBAI_CLUSTER_SUBMIT_RPS':'10',
            'XIAOBAI_CLUSTER_API_RATE_BURST':'0', 'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'8'}))
        self.now = 0.
        self.gate = Gate(clock=lambda:self.now)
        self.enterContext(patch('api.main.request_gate', self.gate))
        self.uid, _, _, _ = self.conversation()
        token = self.token = db.ident()
        with db.tx() as cur: accounts.create_session(cur, self.uid, token)
        self.client = TestClient(app)  # Request path only; no service startup or worker.
        self.client.cookies.set('xiaobai_session', token)
        self.addCleanup(self.client.close)

    def create(self):
        result = self.client.post('/api/conversations', json={'title':'Owned burst fixture'})
        self.assertEqual(result.status_code, 201, result.text)
        return result.json()['id']

    def test_first_action_pair_and_retry_keep_one_persisted_task(self):
        cid = self.create()
        self.now = .059  # Recorded creation -> first-message interval.
        path = '/api/conversations/'+cid+'/messages'
        body = {'text':'Owned first message', 'request_id':db.ident()}
        accepted = self.client.post(path, json=body)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        # All five submission slots remain available after empty creation.
        for _ in range(4):
            replay = self.client.post(path, json=body)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(replay.json()['turn_id'], accepted.json()['turn_id'])
        with patch('shared.db.connect', side_effect=AssertionError('rejected request reached SQL')):
            rejected = self.client.post(path, json=body)
        self.assertEqual(rejected.status_code, 503)
        self.assertGreater(int(rejected.headers['Retry-After']), 0)
        self.now += int(rejected.headers['Retry-After'])
        repeated = self.client.post(path, json=body)
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json()['turn_id'], accepted.json()['turn_id'])
        with db.tx() as cur:
            cur.execute('SELECT id,status FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (cid,))
            self.assertEqual(cur.fetchall(), [{'id':accepted.json()['turn_id'], 'status':'queued'}])
        self.assertEqual(self.gate.inflight, 0)

    def test_zero_extra_budget_reproduces_first_message_rejection(self):
        with patch.dict('os.environ', {'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'0'}):
            previous = Gate(clock=lambda:self.now)
        with patch('api.main.request_gate', previous):
            cid = self.create()
            self.assertNotIn('submit', previous.buckets)
            self.now = .059
            body = {'text':'Owned baseline', 'request_id':db.ident()}
            first = self.client.post('/api/conversations/'+cid+'/messages', json=body)
            self.assertEqual(first.status_code,202)
            # A second empty conversation still succeeds while submissions are exhausted.
            other = self.create()
            self.assertFalse(previous.available())
            self.now += .2
            copied = self.client.post('/api/conversations',json={'copy_from':other})
            self.assertEqual(copied.status_code,201,copied.text)
            with patch('shared.db.connect',side_effect=AssertionError('submission denial reached SQL')):
                result = self.client.post('/api/conversations/'+other+'/messages', json=body)
            self.assertEqual(result.status_code,503)
            self.assertEqual(result.json()['error']['code'],'api_submit_rate_limited')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,source FROM turns WHERE conversation_id IN %s ORDER BY sequence_id LIMIT 4',
                        ((cid,other,copied.json()['id']),))
            self.assertEqual(cur.fetchall(),[dict(conversation_id=cid,source='user'),
                                             dict(conversation_id=copied.json()['id'],source='copy')])
        self.assertEqual(previous.inflight, 0)

    def test_upload_batch_recovers_original_ticket_and_keeps_exact_bytes(self):
        from check_uploaded_sandbox_inputs import UploadHTTP
        storage = UploadHTTP(); self.addCleanup(storage.close)
        self.enterContext(patch('shared.objects.boss_public_origin', return_value=storage.url))
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_BOS_BUCKET':'owned', 'XIAOBAI_BOS_ENDPOINT':storage.url,
            'XIAOBAI_BOS_ACCESS_KEY_ID':'test', 'XIAOBAI_BOS_SECRET_ACCESS_KEY':'test',
            'XIAOBAI_BOS_PREFIX':'upload-burst', 'XIAOBAI_BOS_RETRIES':'0'}))
        cid = self.create(); base = '/api/conversations/'+cid+'/assets/uploads'
        samples = [('opaque.bin',b'\x00\xffbinary'),('empty.dat',b''),
                   ('notes.txt','原样上传'.encode()),('data.csv',b'a,b\n1,2'),
                   ('config.json',b'{"ok":true}'),('archive.zip',b'PK-owned-fixture'),
                   ('sample.png',b'\x89PNG-owned-fixture'),('no-extension',b'opaque')]
        def intent(name,raw):
            result=self.client.post(base,json={'name':name,'size':len(raw)})
            self.assertEqual(result.status_code,201,result.text)
            ticket=result.json()
            self.assertTrue(ticket['url'].startswith(storage.url+'/'), 'Fixture must stay on owned loopback')
            httpx.put(ticket['url'],content=raw,headers=ticket['headers'],timeout=3).raise_for_status()
            return ticket
        with patch.dict(os.environ,{'XIAOBAI_CLUSTER_WRITE_RATE_BURST':'0'}):
            previous=Gate(clock=lambda:self.now)
        with patch('api.main.request_gate',previous):
            first=intent(*samples[0])
            rejected=self.client.post(base+'/'+first['id']+'/complete',json={})
            self.assertEqual(rejected.status_code,503)
        # Recover the original ticket after the budget change: never upload it again.
        completed=self.client.post(base+'/'+first['id']+'/complete',json={})
        self.assertEqual(completed.status_code,200,completed.text)
        ids=[first['id']]
        for name,raw in samples[1:]:
            ticket=intent(name,raw); ids.append(ticket['id'])
            completed=self.client.post(base+'/'+ticket['id']+'/complete',json={})
            self.assertEqual(completed.status_code,200,completed.text)
        # One ordinary write was spent on creating the conversation.
        self.assertEqual(self.client.post(base+'/'+first['id']+'/complete',json={}).status_code,200)
        with patch('shared.db.connect',side_effect=AssertionError('exhausted write gate reached SQL')):
            self.assertEqual(self.client.post(base+'/'+first['id']+'/complete',json={}).status_code,503)
        self.assertEqual(sorted(raw for raw,_ in storage.objects.values()),sorted(raw for _,raw in samples))
        with db.tx() as cur:
            cur.execute('SELECT id FROM assets WHERE conversation_id=%s LIMIT 9',(cid,))
            self.assertEqual({row['id'] for row in cur.fetchall()},set(ids))
            cur.execute('SELECT id FROM asset_uploads WHERE conversation_id=%s LIMIT 1',(cid,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.gate.inflight,0)

    def test_cross_api_retry_does_not_duplicate_original_submission(self):
        processes = []
        environment = {**os.environ, 'XIAOBAI_S3_BUCKET':'submission-owned-unused',
                       'XIAOBAI_LIBRARY_SYNC_ENABLED':'0', 'XIAOBAI_COOKIE_PATH':'/',
                       'XIAOBAI_SECURE_COOKIE':'0'}
        with tempfile.TemporaryDirectory(dir=Path(os.environ['XIAOBAI_DATA'])/'tmp') as work:
            try:
                bases = []
                for label in ('a','b'):
                    number = port(); bases.append(f'http://127.0.0.1:{number}')
                    with (Path(work)/(label+'.log')).open('w') as log:
                        processes.append(subprocess.Popen([sys.executable,'-m','uvicorn','api.main:app',
                            '--host','127.0.0.1','--port',str(number),'--no-access-log'],
                            env=environment,stdout=log,stderr=log))
                with httpx.Client(timeout=3, cookies={'xiaobai_session':self.token}) as client:
                    for base in bases:
                        for _ in range(100):
                            try:
                                if client.get(base+'/healthz').status_code == 200: break
                            except httpx.TransportError: pass
                            time.sleep(.05)
                        else: self.fail('Owned API did not start')
                    created = client.post(bases[0]+'/api/conversations',json={'title':'Owned network pair'})
                    self.assertEqual(created.status_code,201,created.text)
                    cid = created.json()['id']; path = '/api/conversations/'+cid+'/messages'
                    body = {'text':'Owned cross API retry', 'request_id':db.ident()}
                    first = client.post(bases[0]+path,json=body)
                    self.assertEqual(first.status_code,202,first.text)
                    replay = client.post(bases[1]+path,json=body)
                    self.assertEqual(replay.status_code,202,replay.text)
                    self.assertEqual(first.json()['turn_id'],replay.json()['turn_id'])
                    for base in bases:
                        limits = client.get(base+'/api/limits').raise_for_status().json()['capacity']
                        self.assertEqual((limits['local_submit_rps'],limits['local_submit_rate_burst']),(5,5))
                with db.tx() as cur:
                    cur.execute('SELECT id FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3',(cid,))
                    self.assertEqual(cur.fetchall(),[{'id':first.json()['turn_id']}])
            finally:
                for process in processes: process.terminate()
                for process in processes:
                    try: process.wait(timeout=5)
                    except subprocess.TimeoutExpired: process.kill();process.wait(timeout=5)
            from request_case_capture import review_api_logs
            self.api_log_reviews = review_api_logs(Path(work))


if __name__ == '__main__':
    from request_case_capture import install
    install(SubmissionBurst)
    unittest.main(verbosity=2)
