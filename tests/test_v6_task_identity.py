"""Only a confirmed protocol-specific task identifier can authorize recovery."""
from dataclasses import replace
import unittest
from uuid import uuid4

from shared.media_routes import AcceptedRequest
from test_direct_media_adapters import PROMPT, adapter, fake, intents


class TaskIdentity(unittest.IsolatedAsyncioTestCase):
    async def test_request_and_trace_identifiers_are_not_provider_tasks(self):
        identifier = str(uuid4())
        for label in ('request_id', 'trace_id', 'idempotency_key', '诊断编号', 'task_id'):
            for body in ({label:identifier}, {'message':f'{label}={identifier}'},
                         {'error':{'data':{'task_id':identifier}, 'message':f'等待任务 {identifier} 超时'}}):
                with self.subTest(label=label, envelope=list(body)):
                    transport = fake(body)
                    result = await adapter('ark-video').submit(next(intents('ark-video')), transport)
                    transport.send.assert_awaited_once()
                    self.assertEqual((result.state, result.accepted, result.candidate_task_id), ('unknown', None, None))
                    self.assertFalse(result.incident.private_record()['allow_resubmit'])

    async def test_explicit_original_task_identity_is_preserved(self):
        identifier = str(uuid4())
        for name, body, task_id in (
            ('ark-video', dict(id=identifier), identifier),
            ('happywan', dict(output=dict(task_id=identifier, task_status='PENDING')), identifier),
            ('pixverse-v7', dict(ErrCode=0, Resp=dict(video_id=327)), '327'),
        ):
            with self.subTest(route=name):
                api = adapter(name)
                result = await api.submit(next(intents(name)), fake(body))
                self.assertEqual(result.state, 'accepted')
                self.assertEqual(result.accepted, AcceptedRequest(api.route, api.scope.request, task_id))
                transport = fake({})
                with self.assertRaises(ValueError):
                    await api.query(replace(result.accepted, request_id=str(uuid4())), transport, prompt=PROMPT)
                transport.send.assert_not_called()

    async def test_conflicting_receipt_retains_evidence_without_authorizing_a_query(self):
        identifier = str(uuid4())
        transport = fake(dict(id=identifier, error=dict(code='InvalidParameter')), 400)
        result = await adapter('ark-video').submit(next(intents('ark-video')), transport)
        transport.send.assert_awaited_once()
        self.assertEqual((result.state, result.accepted, result.candidate_task_id), ('unknown', None, identifier))
        self.assertNotIn(identifier, str(result.incident.public()))
