"""Verify pre-auth rate/concurrency protection without Nginx or external systems."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import httpx

from shared.api_gate import Gate
from shared.runtime_config import api_capacity, validate


ENV = {'XIAOBAI_API_INSTANCE_COUNT':'1', 'XIAOBAI_CLUSTER_SUBMIT_RPS':'10',
       'XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'0', 'XIAOBAI_CLUSTER_API_RESERVED_REQUESTS':'16',
       'XIAOBAI_API_TARGET_SECONDS':'2', 'XIAOBAI_CLUSTER_API_RATE_BURST':'0',
       'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'0','XIAOBAI_CLUSTER_WRITE_RATE_BURST':'0'}


class GateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', ENV)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.now = 0.
        self.gate = Gate(clock=lambda:self.now)

    def test_smooth_rate_even_when_requests_finish_in_50ms(self):
        accepted = []
        for index in range(100):
            self.now = index / 100
            ok, _ = self.gate.acquire('POST','/api/conversations/c/messages')
            if ok:
                accepted.append(self.now)
                self.gate.release('POST','/api/conversations/c/messages')
        self.assertEqual(len(accepted),10)
        self.assertEqual(self.gate.inflight,0)
        self.now = 100
        self.assertTrue(self.gate.acquire('POST','/api/conversations/c/messages')[0])
        diagnostic = {}
        self.assertFalse(self.gate.acquire('POST','/api/conversations/c/messages',rejection=diagnostic)[0], 'idle time accumulated a burst')
        self.assertEqual(diagnostic,{'category':'submit','reason':'rate'})
        self.now = 101
        self.assertTrue(self.gate.acquire('POST','/api/conversations/c/messages',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{})
        self.gate.rates['register'] = 0
        self.assertFalse(self.gate.acquire('POST','/api/register',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{'category':'register','reason':'rate_disabled'})

    def test_slow_requests_preserve_reserved_slots(self):
        for _ in range(20): self.assertTrue(self.gate.acquire('GET','/api/conversations')[0])
        diagnostic = {}
        self.assertFalse(self.gate.acquire('POST','/api/conversations/c/messages',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{'category':'submit','reason':'ordinary_capacity'})
        for _ in range(16): self.assertTrue(self.gate.acquire('POST','/api/conversations/c/jobs/j/cancel')[0])
        self.assertFalse(self.gate.acquire('GET','/api/conversations/c/turns/t',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{'category':'control','reason':'request_capacity'})
        self.gate.release('GET','/api/conversations')
        self.assertTrue(self.gate.acquire('POST','/api/conversations/c/messages')[0], 'capacity rejection consumed rate token')

    def test_concurrent_acquisition_is_atomic(self):
        def acquire(_):
            diagnostic = {}
            accepted,_ = self.gate.acquire('POST','/api/conversations/c/messages',rejection=diagnostic)
            return accepted,diagnostic
        with ThreadPoolExecutor(max_workers=16) as pool:
            results=list(pool.map(acquire,range(100)))
        self.assertEqual(sum(ok for ok,_ in results),1)
        self.assertTrue(all(diagnostic==({} if ok else {'category':'submit','reason':'rate'}) for ok,diagnostic in results))

    def test_independent_classes_and_shared_submission_budget(self):
        for path in ('/api/conversations','/api/login','/api/register'):
            self.assertTrue(self.gate.acquire('POST',path)[0])
        self.assertEqual(self.gate.category('POST','/api/conversations'),'write')
        self.assertTrue(self.gate.available())
        self.assertEqual(self.gate.copy_submission(),(None,0))
        self.assertFalse(self.gate.acquire('POST','/api/conversations/c/studio-actions')[0])
        self.assertTrue(self.gate.acquire('GET','/api/conversations/c/events')[0])

    def test_copy_and_messages_atomically_share_only_one_submit_bucket(self):
        self.assertTrue(self.gate.acquire('POST','/api/conversations')[0])
        self.assertFalse(self.gate.acquire('POST','/api/conversations')[0])
        self.assertNotIn('submit',self.gate.buckets)
        def race(index):
            if index % 2:
                return self.gate.copy_submission()[0] is None
            path = '/api/conversations/c/messages'
            ok, _ = self.gate.acquire('POST',path)
            if ok:
                self.gate.release('POST',path)
            return ok
        with ThreadPoolExecutor(max_workers=16) as pool:
            self.assertEqual(sum(pool.map(race,range(100))),1)
        self.assertEqual(self.gate.inflight,1)
        self.gate.release('POST','/api/conversations')
        self.assertEqual((self.gate.inflight,self.gate.ordinary,self.gate.noncontrol),(0,0,0))

    def test_interaction_response_shares_message_submission_budget(self):
        path = '/api/conversations/c/interactions/g/responses'
        self.assertEqual(Gate.category('POST', path), 'submit')
        self.assertTrue(self.gate.acquire('POST', '/api/conversations/c/messages')[0])
        self.assertFalse(self.gate.acquire('POST', path)[0])

    def test_cluster_shares_and_override(self):
        with patch.dict('os.environ',{'XIAOBAI_API_INSTANCE_COUNT':'3'}):
            gates=[Gate() for _ in range(3)]
            self.assertEqual([g.capacity for g in gates],[12]*3)
            self.assertEqual([g.rates['submit'] for g in gates],[3]*3)
        with patch.dict('os.environ',{'XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'64'}):
            self.assertEqual(api_capacity(),64)
            validate()
        with patch.dict('os.environ',{'XIAOBAI_CLUSTER_API_RATE_BURST':'2'}):
            gate=Gate()
            self.assertEqual(sum(gate.acquire('POST','/api/login')[0] for _ in range(5)),3)

    def test_submission_burst_is_bounded_and_other_classes_stay_smooth(self):
        with patch.dict('os.environ', {'XIAOBAI_API_INSTANCE_COUNT':'2',
                                     'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'8'}):
            gates=[Gate(clock=lambda:self.now) for _ in range(2)]
        self.assertEqual([gate.submit_burst for gate in gates],[5,5])
        path='/api/conversations/c/messages'
        def request(index):
            gate=gates[index%2]
            accepted,_=gate.acquire('POST',path)
            if accepted:gate.release('POST',path)
            return accepted
        with ThreadPoolExecutor(max_workers=16) as pool:
            self.assertEqual(sum(pool.map(request,range(1000))),10)
        self.now=.2
        self.assertEqual(sum(request(index) for index in range(1000)),2)
        self.now=1000
        self.assertEqual(sum(request(index) for index in range(1000)),10)
        for gate in gates:
            self.assertEqual(gate.inflight,0)
            for method,url in [('POST','/api/login'),('POST','/api/register'),
                               ('POST','/api/misc-write'),('GET','/api/conversations/c/events')]:
                self.assertTrue(gate.acquire(method,url)[0])
                gate.release(method,url)
                self.assertFalse(gate.acquire(method,url)[0])
        with patch.dict('os.environ', {'XIAOBAI_API_INSTANCE_COUNT':'3',
                                     'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'5'}):
            self.assertEqual([Gate().submit_burst for _ in range(3)],[2,2,2])

    def test_write_batch_budget_still_preserves_concurrency_and_control(self):
        with patch.dict('os.environ', {'XIAOBAI_API_INSTANCE_COUNT':'2',
                                     'XIAOBAI_CLUSTER_WRITE_RATE_BURST':'32'}):
            gates=[Gate(clock=lambda:self.now) for _ in range(2)]
        self.assertEqual([gate.write_burst for gate in gates],[17,17])
        path='/api/conversations/c/assets/uploads'
        for gate in gates:
            for _ in range(gate.ordinary_limit):self.assertTrue(gate.acquire('POST',path)[0])
            diagnostic={}
            self.assertFalse(gate.acquire('POST',path,rejection=diagnostic)[0])
            self.assertEqual(diagnostic['reason'],'ordinary_capacity')
            self.assertTrue(gate.acquire('POST','/api/conversations/c/turns/t/cancel')[0])
            gate.release('POST','/api/conversations/c/turns/t/cancel')
            for _ in range(gate.ordinary_limit):gate.release('POST',path)
            for _ in range(gate.write_burst-gate.ordinary_limit):
                self.assertTrue(gate.acquire('POST',path)[0]);gate.release('POST',path)
            self.assertFalse(gate.acquire('POST',path)[0])
            self.assertEqual(gate.inflight,0)
        self.now=.1
        for gate in gates:
            self.assertTrue(gate.acquire('POST',path)[0]);gate.release('POST',path)
            self.assertFalse(gate.acquire('POST',path)[0])

    def test_direct_api_rejects_before_database_and_releases_errors(self):
        from api.main import app
        async def run():
            transport=httpx.ASGITransport(app=app,raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,base_url='http://test') as client:
                with patch('api.main.request_gate',self.gate),patch('shared.db.connect',side_effect=AssertionError('database reached')) as connect:
                    limits=(await client.get('/api/limits')).raise_for_status().json()['capacity']
                    self.assertEqual(limits['local_api_request_limit'],36)
                    self.assertEqual(limits['local_submit_rps'],10)
                    self.assertTrue((await client.get('/api/admission')).json()['available'])
                    # First invalid unauthenticated request uses its token and releases the slot.
                    self.assertEqual((await client.post('/api/conversations/c/messages',json={})).status_code,401)
                    denied=await client.post('/api/conversations/c/messages',headers={'cookie':'xiaobai_session=bad'},json={})
                    self.assertEqual(denied.status_code,503)
                    self.assertIn('retry-after',denied.headers)
                    self.assertEqual(self.gate.inflight,0)
                    self.assertFalse((await client.get('/api/admission')).json()['available'])
                    # Exhaust ordinary capacity; reserved operations still reach authentication.
                    for _ in range(20):self.gate.acquire('GET','/api/conversations')
                    self.assertEqual((await client.get('/api/conversations')).status_code,503)
                    self.assertEqual((await client.post('/api/conversations/c/jobs/j/cancel')).status_code,401)
                    connect.assert_not_called()
        with patch('api.observability.obs.event') as events,patch('api.observability.value',return_value=0):
            asyncio.run(run())
        rejected=[call.kwargs for call in events.call_args_list if call.args==('http.admission.rejected',)]
        self.assertEqual([r['rejection_counts'] for r in rejected],[{'submit.rate':1},{'read.ordinary_capacity':1}])
        self.assertTrue(all(r['status_counts']=={503:1} for r in rejected))


if __name__=='__main__':unittest.main()
