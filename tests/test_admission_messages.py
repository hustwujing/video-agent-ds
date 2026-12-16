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

    def test_rate_and_disabled_budget_are_distinguished(self):
        for rate,code,retryable in ((1,'api_rate_limited',True),(0,'api_operation_unavailable',False)):
            gate=Gate(clock=lambda:0);gate.rates['submit']=rate;gate.submit_burst=1
            if rate:
                self.assertTrue(gate.acquire('POST','/api/conversations')[0]);gate.release('POST','/api/conversations')
            request=SimpleNamespace(url=SimpleNamespace(path='/api/conversations'),method='POST',scope={})
            handler=AsyncMock(side_effect=AssertionError('rejection reached handler'))
            with patch('api.main.request_gate',gate):response=asyncio.run(request_capacity(request,handler))
            error=json.loads(response.body)['error']
            self.assertEqual(error['code'],code);self.assertEqual(error['retryable'],retryable)
            self.assertEqual(error['side_effect_state'],'none');self.assertEqual(gate.inflight,0);handler.assert_not_called()


if __name__=='__main__':unittest.main()
