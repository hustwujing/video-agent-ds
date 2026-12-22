"""Direct protocol and host-side recovery contracts. No SQL, provider or file requests."""

from copy import deepcopy
import unittest

from direct_fixtures import adapter, build, fake, fixture, intents, state, update
from shared.direct_batch import approved_terms, compile_batch
from shared.direct_media_http import Response


class TestExecutorFaultHandling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = adapter("ark-video")
        self.intent = next(intents("ark-video"))

    def test_budget_cap_is_informational_but_unconfirmed_paid_run_blocks(self):
        data = state()
        data["budget_cap"] = 1
        batch = compile_batch(build(data, "ark-video").plans)
        self.assertGreater(batch.units, data["budget_cap"])
        execution = batch.execution("s", approval_id="a"*32, job_id="b"*32, order_key="order", lease="e"*32)
        for scope in ({}, {"confirmed": True}, dict(batch.scope(), shot_ids=["other"])):
            self.assertIsNone(approved_terms(scope, execution, batch.run_id))
        terms = approved_terms(batch.scope(), execution, batch.run_id)
        self.assertEqual(terms.amount, batch.units)

    async def test_network_error_requires_reconciliation_without_replay(self):
        transport = fake({})
        transport.send.side_effect = TimeoutError()
        result = await self.api.submit(self.intent, transport)
        self.assertEqual(result.state, "unknown")
        self.assertIsNone(result.accepted)
        record = result.incident.private_record()
        self.assertEqual(record["action"], "reconcile_original")
        self.assertFalse(record["allow_resubmit"])
        transport.send.assert_awaited_once()

    async def test_content_policy_never_bypassed_with_another_model(self):
        transport = fake({"id": "owned"})
        receipt = await self.api.submit(self.intent, transport)
        transport.send.return_value = Response(200, b'{"id":"owned","status":"failed","error":{"code":"CONTENT_POLICY"}}')
        result = await self.api.query(receipt.accepted, transport, prompt=self.intent.prompt)
        self.assertEqual(result.state, "failed")
        self.assertFalse(result.incident.private_record()["allow_resubmit"])
        self.assertIn("CONTENT_POLICY", str(result.incident.private_record()))
        self.assertNotIn("CONTENT_POLICY", str(result.incident.public()))
        self.assertEqual([call.args[1].method for call in transport.send.await_args_list], ["POST", "GET"])

    async def test_insufficient_credit_halts_immediately(self):
        # Provider credit is separate from the owner's frozen amount. An unverified
        # envelope does not prove refusal or entitle the host to retry.
        transport = fake({"error": {"code": "INSUFFICIENT_CREDIT", "message": "余额不足"}}, 402)
        result = await self.api.submit(self.intent, transport)
        self.assertEqual(result.state, "unknown")
        self.assertIn("INSUFFICIENT_CREDIT", str(result.incident.private_record()))
        self.assertFalse(result.incident.private_record()["allow_resubmit"])
        transport.send.assert_awaited_once()

    async def test_only_original_task_may_return_a_nested_video_url(self):
        accepted = (await self.api.submit(self.intent, fake({"id": "owned"}))).accepted
        url = "https://output.invalid/clip.mp4"
        for task, content, expected in (("other", {"video_url": url}, "pending"),
                                         ("owned", {}, "completed"),
                                         ("owned", {"video_url": url}, "succeeded")):
            with self.subTest(task=task, state=expected):
                transport = fake({"id": task, "status": "succeeded", "content": content})
                result = await self.api.query(accepted, transport, prompt=self.intent.prompt)
                self.assertEqual(result.state, expected)
                self.assertEqual(result.artifact, url if expected == "succeeded" else None)
                self.assertEqual(result.accepted, accepted)
                self.assertTrue(transport.send.await_args.args[1].path.endswith("/owned"))

    async def test_timeout_only_continues_the_recorded_task_without_resubmit(self):
        transport = fake({})
        transport.send.side_effect = [
            Response(200, b'{"id":"owned"}'), TimeoutError(),
            Response(200, b'{"id":"owned","status":"running"}'),
            Response(200, b'{"id":"owned","status":"succeeded","content":{"video_url":"https://output.invalid/v.mp4"}}'),
        ]
        receipt = await self.api.submit(self.intent, transport)
        for expected in ("pending", "pending", "succeeded"):
            result = await self.api.query(receipt.accepted, transport, prompt=self.intent.prompt)
            self.assertEqual(result.state, expected)
            self.assertEqual(result.accepted, receipt.accepted)
        requests = [call.args[1] for call in transport.send.await_args_list]
        self.assertEqual([request.method for request in requests], ["POST", "GET", "GET", "GET"])
        self.assertTrue(all(request.path.endswith("/owned") for request in requests[1:]))

    def test_batch_replay_preserves_each_completed_shot_once(self):
        data = state()
        data["phase"] = "BATCH"
        data["video_shots"].append(dict(deepcopy(data["video_shots"][0]), shot_id="t"))
        job, assets = fixture(data, "ark-video")
        first, files = update(data, job, {"s": assets["s"]})
        self.assertEqual([row["status"] for row in first["video_shots"]], ["completed", "pending"])
        self.assertEqual(len(files), 1)
        final, manifest = update(first, job, assets, files)
        self.assertEqual(final["phase"], "BATCH")
        self.assertEqual(len(manifest), 2)
        self.assertEqual([len(row["takes"]) for row in final["video_shots"]], [1, 1])
        self.assertEqual((final, manifest), update(final, job, assets, manifest))


if __name__ == "__main__":
    unittest.main()
