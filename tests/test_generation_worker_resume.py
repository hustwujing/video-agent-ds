"""No cloud calls. Exercise the same Worker boundary for images and videos."""
import asyncio
from contextlib import nullcontext
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('resume_worker',ROOT/'edit-worker/main.py')
worker = importlib.util.module_from_spec(spec)
with patch.object(sys,'path',[str(ROOT/'edit-worker'),*sys.path]):
    spec.loader.exec_module(worker)


    import direct_dispatch as dispatch
    import direct_loop

from shared import business, db


class Resume(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.check_lease = Mock()
        self.job = dict(kind="run_generation", id="job", conversation_id="cid", turn_id="turn",
                        payload="{}", phase="await_provider", lease="original")

    def test_disallow_fallback_before_workspace_or_command(self):
        with self.assertRaisesRegex(ValueError, "通用执行池"):
            worker.execute_pinned_job(self.job)
        with self.assertRaisesRegex(ValueError, "异步直连"):
            worker.process(self.job, None, None, None)
        for command in ["run-generation", "auth-status", "project-init", "project-rename", "plan-authorize"]:
            with self.assertRaisesRegex(ValueError, "直连"):
                business._run_cli([command], None)
        with self.assertRaisesRegex(ValueError, "直连"):
            business._run_cli(["read"], None, job=self.job)

    async def test_takeover_follows_original_order_on_both_domains(self):
        for domain in ("image", "video"):
            job = dict(self.job, generation_domain=domain, lease="next")
            route = SimpleNamespace(ref="original")
            runtime = Mock(routes={route.ref:route})
            runtime.resources.return_value = {}
            batch = Mock()
            batch.execution.return_value = SimpleNamespace(route=route)
            args = dict(_direct_snapshot="frozen", _generation_settings={"role":domain}, approval_id="approval", _direct_order="direct.approval")
            step = SimpleNamespace(receipt=None, attempt=None)
            with patch.object(dispatch, "run_sql", new_callable=AsyncMock,
                              side_effect=[(args,batch,"item"), None]) as sql, \
                    patch.object(dispatch, "advance_original", return_value=step) as advance:
                await dispatch._step(job, runtime, check_lease=self.check_lease)
            batch.execution.assert_called_once_with("item", approval_id="approval", job_id="job",
                                                    order_key="direct.approval", lease="next")
            authority = advance.await_args.kwargs['authority']
            self.assertIs(authority.func,dispatch._authority)
            self.assertEqual(authority.keywords,{'frozen':args['_generation_settings']})
            advance.assert_awaited_once_with(batch.execution.return_value, "frozen",
                                              authority=authority, finalize=dispatch._finalize, check_lease=self.check_lease)
            self.assertEqual(sql.await_args.args[0], dispatch._select)
            self.assertEqual(sql.await_args.kwargs["after"], "item")
            self.assertGreater(sql.await_args.kwargs["delay"], 0)

    async def test_shutdown_and_expired_lease_cannot_mutate_job(self):
        for error in [db.LeaseLost(), asyncio.CancelledError()]:
            with patch.object(direct_loop, "keep_lease", return_value=nullcontext()), \
                    patch.object(dispatch, "_step", side_effect=error), \
                    patch.object(dispatch, "run_sql", new_callable=AsyncMock) as sql:
                if isinstance(error, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await dispatch.execute(self.job, None)
                else:
                    await dispatch.execute(self.job, None)
                sql.assert_not_awaited()

    async def test_network_fault_defers_original_without_resubmission(self):
        with patch.object(direct_loop, "keep_lease", return_value=nullcontext()), \
                patch.object(dispatch, "_step", side_effect=TimeoutError()) as step, \
                patch.object(dispatch, "report"), \
                patch.object(dispatch, "run_sql", new_callable=AsyncMock, side_effect=db.LeaseLost()) as sql:
            await dispatch.execute(self.job, None)
        step.assert_awaited_once_with(self.job, None, check_lease=None)
        sql.assert_awaited_once_with(dispatch.media.pause, self.job,
                                    dispatch.value("MEDIA_RETRY_SECONDS"), "await_provider")


if __name__ == "__main__":
    unittest.main()
