import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from api.main import request_capacity
from shared.api_gate import Gate
from shared import telemetry


class AdmissionMessages(unittest.TestCase):
    def test_upload_capacity_rejection_is_explicit_before_handler_and_keeps_budget(self):
        gate=Gate();gate.upload_limit=1
        self.assertTrue(gate.acquire('POST','/api/library/uploads')[0])
        handler=AsyncMock(side_effect=AssertionError('rejected request reached business handler'))
        request=SimpleNamespace(url=SimpleNamespace(path='/api/library/uploads'),method='POST',scope={})
        with patch('api.main.request_gate',gate),telemetry.bind(trace_id='a'*32):
            response=asyncio.run(request_capacity(request,handler))
        value=json.loads(response.body)
        self.assertEqual(response.status_code,503);self.assertGreater(int(response.headers['Retry-After']),0)
        self.assertTrue(value['waiting']);self.assertEqual(value['error']['code'],'api_upload_capacity')
        self.assertEqual(value['error']['phase'],'admission');self.assertEqual(value['error']['side_effect_state'],'none')
        self.assertEqual(value['error']['reference'],'a'*32);self.assertIn('无需修改',value['error']['guidance'])
        self.assertIn('尚未接收',value['detail']);self.assertEqual(gate.uploads,1)
        handler.assert_not_called();gate.release('POST','/api/library/uploads')
        self.assertTrue(gate.acquire('POST','/api/library/uploads')[0]);gate.release('POST','/api/library/uploads')
        self.assertEqual(gate.uploads,0)

    def test_queue_rejections_preserve_owner_and_retry_context(self):
        from api.main import overloaded
        from shared.admission import Overloaded
        for personal, status, code in ((True,429,'queue_owner_full'),(False,503,'queue_busy')):
            with telemetry.bind(trace_id='c'*32):
                response=asyncio.run(overloaded(None,Overloaded(personal)))
            value=json.loads(response.body)
            self.assertTrue(value['waiting'])
            self.assertEqual(response.status_code,status)
            self.assertGreater(int(response.headers['Retry-After']),0)
            self.assertEqual(value['error'],dict(code=code,reference='c'*32,phase='admission',
                side_effect_state='none',retryable=True,message=value['detail'],guidance=value['error']['guidance']))
            self.assertIn('原请求',value['error']['guidance'])

    def test_admission_real_http_and_fallback(self):
        from api.main import app, http_failure, health
        from fastapi import HTTPException
        from fastapi.testclient import TestClient
        from shared.errors import Failure
        for path, category in (('/api/register','register'),('/api/conversations','write'),('/api/conversations/c/messages','submit')):
            gate = Gate(clock=lambda:0)
            gate.burst = gate.submit_burst = gate.write_burst = 1
            gate.rates[category] = 1
            self.assertTrue(gate.acquire('POST',path)[0])
            gate.release('POST',path)
            with patch('api.main.request_gate', gate):
                client = TestClient(app.build_middleware_stack())
                try:
                    response = client.post(path, json={})
                finally:
                    client.close()
            self.assertEqual(response.status_code,503)
            error = response.json()['error']
            self.assertEqual(error['code'],f'api_{category}_rate_limited')
            self.assertEqual(error['phase'],'admission')
            self.assertEqual(error['reference'],response.headers['X-Trace-ID'])
            self.assertTrue(response.json()['waiting'])
            self.assertGreater(int(response.headers['Retry-After']),0)
        for status,method,phase,retry in ((503,'POST','infrastructure',False),(503,'GET','infrastructure',True),
                                          (429,'GET','admission',True),(422,'POST','input_validation',False)):
            request = SimpleNamespace(method=method,scope={})
            bad = Failure('invalid_input','invalid','input_validation')
            response = asyncio.run(http_failure(request, HTTPException(status,bad)))
            error = json.loads(response.body)['error']
            self.assertEqual((error['phase'],error['retryable']), (phase,retry))
            if status == 503 and method == 'POST':
                self.assertEqual(error['side_effect_state'],'unknown')
        with patch('api.main.configured',return_value=1), patch.object(app.state,'material_sync',None,create=True):
            response = health()
            value = json.loads(response.body)
            self.assertEqual((response.status_code,value['status'],value['error']['phase']), (503,'warming','startup'))

    def test_copy_rejected_before_auth_without_leaking_a_slot(self):
        from api.main import app
        from fastapi.testclient import TestClient
        from api.auth import owner
        gate = Gate(clock=lambda:0)
        gate.write_burst = 4
        gate.rates['submit'] = 0
        client = TestClient(app.build_middleware_stack())
        self.addCleanup(client.close)
        def unexpected_owner():
            raise AssertionError('copy rejection reached auth')
        with patch('api.main.request_gate',gate), patch.dict(app.dependency_overrides,{owner:unexpected_owner}):
            response = client.post('/api/conversations',json={'copy_from':'a'*32})
            self.assertEqual(response.status_code,503)
            self.assertTrue(response.json()['waiting'])
            self.assertEqual(response.json()['error']['code'],'api_operation_unavailable')
            self.assertGreater(int(response.headers['Retry-After']),0)
        self.assertEqual(gate.inflight,0)
        self.assertEqual(gate.buckets['write'].tokens,3)
        self.assertNotIn('submit',gate.buckets)

    def test_upload_does_not_turn_a_storage_failure_into_validation(self):
        from api import materials
        from shared.errors import Failure, OperationError
        for error,status,phase in ((RuntimeError('PRIVATE'),503,'material_upload'),
                                   (OperationError(Failure('storage_capacity','空间不足','infrastructure')),503,'infrastructure'),
                                   (OperationError(Failure('invalid_input','格式不符','input_validation')),422,'input_validation')):
            request = SimpleNamespace(scope={})
            with patch.object(materials,'upload_record',return_value='owned'), patch.object(materials,'upload_result'), \
                    patch.object(materials,'require_space',side_effect=error), patch.object(materials,'diagnostic_event'):
                response = asyncio.run(materials.upload(request,filename='a.zip',uid='original'))
            result = json.loads(response.body)
            self.assertEqual((response.status_code,result['error']['phase']), (status,phase))
            self.assertEqual(result['upload_id'],'owned')
            self.assertNotIn('PRIVATE',str(result))
            self.assertEqual('retry-after' in response.headers, status == 503)
            self.assertEqual(request.scope['xiaobai_http_failure'].code,result['error']['code'])

    def test_rate_and_disabled_budget_are_distinguished(self):
        for rate,code,retryable in ((1,'api_submit_rate_limited',True),(0,'api_operation_unavailable',False)):
            gate=Gate(clock=lambda:0);gate.rates['submit']=rate;gate.submit_burst=1
            if rate:
                self.assertTrue(gate.acquire('POST','/api/conversations/c/messages')[0]);gate.release('POST','/api/conversations/c/messages')
            request=SimpleNamespace(url=SimpleNamespace(path='/api/conversations/c/messages'),method='POST',scope={})
            handler=AsyncMock(side_effect=AssertionError('rejection reached handler'))
            with patch('api.main.request_gate',gate):response=asyncio.run(request_capacity(request,handler))
            error=json.loads(response.body)['error']
            self.assertEqual(error['code'],code);self.assertEqual(error['retryable'],retryable)
            self.assertEqual(error['side_effect_state'],'none');self.assertEqual(gate.inflight,0);handler.assert_not_called()


if __name__=='__main__':unittest.main()
