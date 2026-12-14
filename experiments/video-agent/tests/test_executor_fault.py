"""Fault-injection tests for updream CLI executor: hard gates, idempotency replay & fallback routing."""

from __future__ import annotations

import shutil
import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.executor import run_generation
from core.orchestrator import authorize_run_generation
from core.orchestrator import init_run_plan, load_run_state, run_dir_of
from mock_upload import mock_asset_upload


class TestExecutorFaultHandling(unittest.TestCase):
    def setUp(self) -> None:
        self._created_runs: list[str] = []
        self.enterContext(mock_asset_upload())

    def tearDown(self) -> None:
        for rid in self._created_runs:
            shutil.rmtree(run_dir_of(rid), ignore_errors=True)

    def _init_feifan(self, budget_cap: int = 5000):
        st = init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": "char_genshin_hutao"},
            budget_cap=budget_cap,
        )
        authorize_run_generation(st["run_id"], "smoke")
        self._created_runs.append(st["run_id"])
        return st

    def test_budget_cap_is_informational_but_unconfirmed_paid_run_blocks(self) -> None:
        st_low = self._init_feifan(budget_cap=100)
        calls: list[list[str]] = []

        def ok_runner(cmd: list[str]):
            calls.append(cmd)
            return {"ok": True, "data": {"task_id": "t_noblock", "node_id": 11, "result_urls": []}}

        # Unconfirmed paid run must be blocked at host-agnostic core layer
        with self.assertRaises(PermissionError):
            run_generation(st_low["run_id"], phase="smoke", confirmed=False, dry_run=False, runner=ok_runner)
        self.assertEqual(calls, [])

        # Confirmed run with low informational budget_cap proceeds normally
        res = run_generation(st_low["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=ok_runner)
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("blocked", False))
        self.assertTrue(any("generate" in c for c in calls))

    def test_network_error_replays_same_idempotency_key(self) -> None:
        st = self._init_feifan()
        seen_keys: list[str] = []
        seen_models: list[str] = []

        def fake_runner(cmd: list[str]):
            if "generate" in cmd:
                k = cmd[cmd.index("--idempotency-key") + 1]
                m = cmd[cmd.index("--model") + 1]
                seen_keys.append(k)
                seen_models.append(m)
                if len(seen_keys) == 1:
                    return {"ok": False, "error": {"code": "NETWORK_ERROR", "message": "timeout", "data": {"idempotency_key": k}}}
                return {"ok": True, "data": {"task_id": "t-net-ok", "node_id": 101, "result_urls": []}}
            return {"ok": True, "data": {}}

        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_keys), 2)
        self.assertEqual(seen_keys[0], seen_keys[1], "NETWORK_ERROR must replay exact same idempotency_key")
        self.assertEqual(seen_models[0], seen_models[1], "NETWORK_ERROR should not switch model before replay")

    def test_content_policy_switches_fallback_with_new_key(self) -> None:
        st = self._init_feifan()
        seen_keys: list[str] = []
        seen_models: list[str] = []
        seen_gen_types: list[str] = []

        def fake_runner(cmd: list[str]):
            if "generate" in cmd:
                k = cmd[cmd.index("--idempotency-key") + 1]
                m = cmd[cmd.index("--model") + 1]
                pf = cmd[cmd.index("--params-json") + 1]
                import json
                p = json.loads(Path(pf).read_text(encoding="utf-8"))
                seen_keys.append(k)
                seen_models.append(m)
                seen_gen_types.append(p.get("generate_type"))
                if len(seen_keys) == 1:
                    return {"ok": False, "error": {"code": "UPSTREAM_ERROR", "message": "CONTENT_POLICY 敏感拦截"}}
                return {"ok": True, "data": {"task_id": "t-fb1-ok", "node_id": 102, "result_urls": []}}
            return {"ok": True, "data": {}}

        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(len(seen_keys), 2)
        self.assertNotEqual(seen_keys[0], seen_keys[1], "Fallback route must use a NEW idempotency_key")
        self.assertEqual(seen_models, ["happywan", "wan-3.0"])
        self.assertNotEqual(seen_gen_types[0], seen_gen_types[1], "CONTENT_POLICY must switch to fallback_1 modality route")
        reloaded = load_run_state(st["run_id"])
        hero = next(s for s in reloaded["video_shots"] if s["shot_id"] == "shot_07")
        self.assertEqual(hero["route_used"], "fallback_1")

    def test_insufficient_credit_halts_immediately(self) -> None:
        st = self._init_feifan()
        calls = 0

        def fake_runner(cmd: list[str]):
            nonlocal calls
            if "generate" in cmd:
                calls += 1
                return {"ok": False, "error": {"code": "INSUFFICIENT_CREDIT", "message": "余额不足"}}
            return {"ok": True, "data": {}}

        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertTrue(res["halted"])
        self.assertEqual(calls, 1, "INSUFFICIENT_CREDIT must halt immediately without fallback retries")

    def test_nested_task_result_url_fallback_and_no_phantom_local_path(self) -> None:
        from core.executor import _extract_result_url, _resolve_task_result_url

        # 1. Nested data.task.result_urls & data.result.videos[0].video_url
        self.assertEqual(
            _extract_result_url({"task": {"result_urls": ["https://cdn.example/v1.mp4"]}}, "video"),
            "https://cdn.example/v1.mp4",
        )
        self.assertEqual(
            _extract_result_url({"result": {"videos": [{"video_url": "https://cdn.example/v2.mp4"}]}}, "video"),
            "https://cdn.example/v2.mp4",
        )

        # 2. Fallback to `updream task get <task_id>` when generate response omits inline URL
        seen_cmds: list[list[str]] = []

        def task_get_runner(cmd: list[str]):
            seen_cmds.append(cmd)
            return {"ok": True, "data": {"result_urls": ["https://cdn.example/from_task_get.mp4"]}}

        url, tid, nid = _resolve_task_result_url(
            {"task_id": "task-999", "node_id": 88},
            "video",
            None,
            task_get_runner,
        )
        self.assertEqual(url, "https://cdn.example/from_task_get.mp4")
        self.assertEqual(tid, "task-999")
        self.assertEqual(nid, 88)
        self.assertEqual(seen_cmds, [["updream", "task", "get", "task-999"]])

        # 3. Never record a phantom local_path when result_url is empty
        st = self._init_feifan()

        def no_url_runner(cmd: list[str]):
            if "generate" in cmd:
                return {"ok": True, "data": {"task_id": "t-no-url", "node_id": 103, "result_urls": []}}
            return {"ok": True, "data": {"result_urls": []}}

        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=no_url_runner)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["video_results"][0]["local_path"])

    def test_task_timeout_extracts_uuid_from_message_and_continues_task_wait_without_resubmit(self) -> None:
        st = self._init_feifan()
        seen_cmds: list[list[str]] = []
        target_uuid = "b9837fc6-bcf3-584f-a932-dc5223f7f802"
        wait_calls = 0

        def timeout_runner(cmd: list[str]):
            nonlocal wait_calls
            seen_cmds.append(cmd)
            if "generate" in cmd:
                # Exact updream CLI TASK_TIMEOUT shape: task_id ONLY in error.message, empty error.data!
                return {
                    "ok": False,
                    "error": {
                        "code": "TASK_TIMEOUT",
                        "message": f"等待任务 {target_uuid} 超时（10m0s），任务仍在服务端继续执行，可用 task wait 继续等待",
                    },
                }
            if "task" in cmd and "wait" in cmd:
                wait_calls += 1
                if wait_calls == 1:
                    return {
                        "ok": False,
                        "error": {
                            "code": "TASK_TIMEOUT",
                            "message": f"等待任务 {target_uuid} 超时（10m0s）",
                        },
                    }
                return {
                    "ok": True,
                    "data": {
                        "task_id": target_uuid,
                        "node_id": 101164051,
                        "result_urls": [],
                    },
                }
            return {"ok": True, "data": {"result_urls": []}}

        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=timeout_runner)
        self.assertTrue(res["ok"])
        gen_cmds = [c for c in seen_cmds if "generate" in c]
        wait_cmds = [c for c in seen_cmds if "task" in c and "wait" in c]
        # CRITICAL: Must NEVER re-call `generate` (which causes 409 CONFLICT & triple fallback spend!)
        self.assertEqual(len(gen_cmds), 1)
        self.assertEqual(len(wait_cmds), 2)
        self.assertTrue(all(target_uuid in c for c in wait_cmds))
        reloaded = load_run_state(st["run_id"])
        hero = next(s for s in reloaded["video_shots"] if s["shot_id"] == "shot_07")
        self.assertEqual(hero["route_used"], "primary")
        self.assertEqual(hero["task_id"], target_uuid)

    def test_batch_persists_run_state_incrementally_per_completed_shot(self) -> None:
        import time as _time

        st = self._init_feifan(budget_cap=10000)
        rid = st["run_id"]
        target_ids = [s["shot_id"] for s in st["video_shots"] if s["shot_state"] == "generate"][:2]
        observed_completed_counts_on_disk: list[int] = []
        call_num = 0

        def staggered_runner(cmd: list[str]):
            nonlocal call_num
            if "generate" in cmd:
                call_num += 1
                my_num = call_num
                if my_num == 2:
                    # Simulate shot_02 still rendering while main thread flushes shot_01 incrementally to disk
                    deadline = _time.monotonic() + 2.0
                    disk_cnt = 0
                    while _time.monotonic() < deadline:
                        disk_cnt = load_run_state(rid)["summary"]["completed_generate_shots"]
                        if disk_cnt >= 1:
                            break
                        _time.sleep(0.02)
                    observed_completed_counts_on_disk.append(disk_cnt)
                return {"ok": True, "data": {"task_id": f"t-inc-{my_num}", "node_id": 500 + my_num, "result_urls": []}}
            return {"ok": True, "data": {"result_urls": []}}

        authorize_run_generation(rid, "batch", target_ids)
        res = run_generation(
            rid,
            phase="batch",
            shot_ids=target_ids,
            confirmed=True,
            dry_run=False,
            max_concurrency=2,
            runner=staggered_runner,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(observed_completed_counts_on_disk, [1], "run_state.json must be saved incrementally while sibling shots are still rendering")
        final_st = load_run_state(rid)
        self.assertEqual(final_st["summary"]["completed_generate_shots"], 2)


if __name__ == "__main__":
    unittest.main()
