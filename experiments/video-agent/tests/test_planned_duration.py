import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import executor, orchestrator
from scripts.real_machine_hooks import DirectToolEvidence


class PlannedDurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        roots = patch.object(orchestrator, "RUNS_ROOT", Path(self.directory.name))
        roots.start()
        self.addCleanup(roots.stop)

    def create(self, duration=22):
        return orchestrator.init_run_plan(
            blueprint_id="free_create", enable_audio=True,
            script_shots=[{"duration_sec": duration, "dialogue": "巷口的唱片店今天开门了。" * 5}],
        )

    def test_create_and_patch_keep_duration_in_plan_timeline_and_request(self):
        state = self.create()
        run_id = state["run_id"]
        self.assertEqual(state["video_shots"][0]["dialogue_timing"]["recommended_duration_sec"], 22)
        cases = [
            ("script", {"items": [{"shot_id": "shot_01", "duration_sec": 21}]}, "shot_01", 21),
            ("shot_refs", {"shot_id": "shot_01", "duration_sec": 20}, "shot_01", 20),
            ("qc_repair", {"shot_id": "shot_01", "issue": "延长动作", "duration_sec": 19}, "shot_01", 19),
            ("add_shots", {"shots": [{"shot_id": "extra", "duration_sec": 30, "dialogue": "下次再见。"}]}, "extra", 30),
        ]
        checked = [(state, "shot_01", 22)]
        for stage, payload, shot_id, duration in cases:
            checked.append((orchestrator.patch_run_stage(run_id, stage, payload), shot_id, duration))
        with DirectToolEvidence(self._testMethodName, {"run_id": run_id}) as evidence:
            self.check_duration_requests(run_id, checked, evidence)

    def check_duration_requests(self, run_id, checked, evidence):
        results, downloads = [], []
        for state, shot_id, duration in checked:
            with self.subTest(shot_id=shot_id, duration=duration):
                shot = next(sh for sh in state["video_shots"] if sh["shot_id"] == shot_id)
                seq = next(row for row in state["post_assembly"]["video_sequence"] if row["shot_id"] == shot_id)
                outline = next(row for row in state["script_doc"]["shots_outline"] if row["shot_id"] == shot_id)
                self.assertEqual(outline["duration_sec"], duration)
                self.assertEqual(shot["duration_sec"], duration)
                self.assertEqual(seq["target_duration_ms"], duration * 1000)
                self.assertEqual(shot["dialogue_timing"]["current_duration_sec"], duration)
                self.assertFalse(shot["dialogue_timing"]["needs_split"])
                submitted = []
                task = f"owned-{shot_id}-{duration}"
                url = f"https://owned.invalid/{task}.mp4"

                def transfer(source, destination, limit, *, progress):
                    self.assertEqual(source, url)
                    subprocess.run([
                        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=size=32x32:rate=1:duration={duration}", "-threads", "1",
                        "-c:v", "libx264", "-f", "mp4", str(destination),
                    ], check=True, timeout=20)
                    size = destination.stat().st_size
                    self.assertLessEqual(size, limit)
                    progress.update(phase="completed", received_bytes=size, expected_bytes=size)
                    return size

                def record_request(cmd):
                    params_path = Path(cmd[cmd.index("--params-json") + 1])
                    submitted.append(json.loads(params_path.read_text())["duration"])
                    return {"ok": True, "data": {"task_id": task, "node_id": 1, "result_urls": [url]}}

                # Prefer a shorter fallback to exercise the real route loop and command builder.
                shot["prefer_route"] = "fallback_2"
                # Each plan revision is a separate submission with its own durable task ID.
                root = Path(self.directory.name) / task
                with (patch.object(orchestrator, "RUNS_ROOT", root),
                      patch("shared.transfers.download", side_effect=transfer) as download):
                    orchestrator.save_run_state(state)
                    result = evidence.call("execute_single_video_shot", lambda: executor._execute_single_video_shot(
                        run_id, root / run_id, shot, orchestrator.load_adapter_policy(),
                        None, False, record_request, state_snapshot=state,
                    ), lambda row: {"result_category": row["status"], "submit_count": len(submitted)})
                    stored = orchestrator.load_run_state(run_id)
                    current = next(s for s in stored["video_shots"] if s["shot_id"] == shot_id)
                    self.assertEqual(current["active_task_id"], task)
                downloads.append(download.call_count)
                results.append((task, shot_id, duration, result))
                self.assertEqual(result["status"], "completed")
                self.assertEqual(submitted, [duration])
                self.assertEqual(result["attempts"][0]["error"]["code"], "UNSUPPORTED_DURATION")

        def verify_route():
            self.assertEqual(len(results), len(checked))
            for _, _, duration, result in results:
                self.assertEqual(result["route_used"], "primary")
                self.assertEqual(result["duration_actual_sec"], duration)
                self.assertGreater(Path(result["local_path"]).stat().st_size, 0)
            return {"result_count": len(results)}

        def verify_identity():
            for task, shot_id, _, result in results:
                self.assertEqual((result["task_id"], result["shot_id"]), (task, shot_id))
            return {"matched_count": len(results)}

        def verify_downloads():
            self.assertEqual(downloads, [1] * len(checked))
            return {"resource_count": sum(downloads)}

        evidence.assertion("dedicated_tools_first", verify_route)
        evidence.assertion("original_identity_preserved", verify_identity)
        evidence.assertion("no_duplicate_side_effects", verify_downloads)

    def test_existing_plan_can_refresh_dialogue_and_use_fixed_duration_on_auto_route(self):
        state = self.create()
        shot = state["video_shots"][0]
        for route in shot["adapter_routes"].values():
            route.pop("duration_mode", None)
        shot.pop("duration_explicit", None)
        orchestrator.save_run_state(state)
        state = orchestrator.patch_run_stage(state["run_id"], "script", {
            "items": [{"shot_id": "shot_01", "dialogue": "巷口的唱片店今天开门了。" * 7}]
        })
        shot = state["video_shots"][0]
        self.assertFalse(shot["dialogue_timing"]["needs_split"])
        self.assertEqual(shot["dialogue_timing"]["recommended_duration_sec"], 22)

        # Automatic original-clip routes may provide an explicit-time alternative.
        shot["duration_explicit"] = True
        shot["prefer_route"] = "fallback_2"
        route = shot["adapter_routes"]["fallback_2"]
        route["model"] = "sed2-5"
        route["params"]["duration"] = -1
        trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'run_id':state['run_id']}))
        result = trace.call('execute_single_video_shot', lambda: executor._execute_single_video_shot(
            state["run_id"], Path(self.directory.name), shot, orchestrator.load_adapter_policy(),
            None, True, self.fail, state_snapshot=state,
        ), lambda row: dict(result_category=row['route_used'], result_count=int(row['params']['duration']==22)))
        self.confirm_plan(trace, state, ['execute_single_video_shot'])
        self.assertEqual(result["route_used"], "fallback_2")
        self.assertEqual(result["params"]["duration"], 22)

    def confirm_plan(self, trace, state, names):
        def route():
            self.assertEqual([c['name'] for c in trace.calls], names)
            return dict(matched_count=len(names))
        def identity():
            saved = orchestrator.load_run_state(state['run_id'])
            self.assertEqual((saved['run_id'], saved['plan_version']), (state['run_id'], state['plan_version']))
            return dict(result_revision=saved['plan_version'])
        def unique():
            saved = [p.parent.name for p in orchestrator.RUNS_ROOT.glob('*/run_state.json')]
            self.assertEqual(saved, [state['run_id']])
            self.assertFalse(state['video_shots'][0].get('active_task_id'))
            return dict(resource_count=len(saved))
        trace.assertion('dedicated_tools_first', route)
        trace.assertion('original_identity_preserved', identity)
        trace.assertion('no_duplicate_side_effects', unique)

    def test_route_specific_durations_and_failed_patch_leave_plan_consistent(self):
        policy = orchestrator.load_adapter_policy()
        # Exercise a route with different bounds without changing the site's configuration.
        for bucket in policy["video_routes"]["多图配干声重拍"].values():
            bucket["primary"]["duration_mode"] = "round_clamp_4_15"
        with patch.object(orchestrator, "load_adapter_policy", return_value=policy):
            trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':Path(self.directory.name).name}))
            def rejected(invoke):
                with self.assertRaisesRegex(ValueError, '4～15'):
                    invoke()
                return dict(result_category='duration_rejected', result_count=0)
            trace.call('init_run_plan', lambda: rejected(lambda: self.create(22)), dict)
            st = trace.call('init_run_plan', lambda: self.create(15),
                            lambda result: dict(result_category='created', result_revision=result['plan_version']))
            run_id = st["run_id"]
            trace.call('patch_run_stage', lambda: rejected(lambda: orchestrator.patch_run_stage(
                run_id, 'script', {'items':[{'shot_id':'shot_01','duration_sec':22}]})), dict)
            self.assertEqual(orchestrator.load_run_state(run_id)['plan_version'], st['plan_version'])
            self.assertEqual(orchestrator.load_run_state(run_id)["video_shots"][0]["duration_sec"], 15)
            st = trace.call('patch_run_stage', lambda: orchestrator.patch_run_stage(
                run_id, 'script', {'items':[{'shot_id':'shot_01','dialogue':'等我回来。'*20}]}),
                lambda result: dict(result_category='patched', result_revision=result['plan_version']))
            self.confirm_plan(trace, st, ['init_run_plan']*2+['patch_run_stage']*2)
            self.assertTrue(st["video_shots"][0]["dialogue_timing"]["needs_split"])
            self.assertIn("15s", st["dialogue_timing_warnings"][0]["warning"])


if __name__ == '__main__':
    unittest.main(verbosity=2)
