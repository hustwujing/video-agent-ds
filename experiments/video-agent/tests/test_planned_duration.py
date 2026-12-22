import json
import asyncio
from time import monotonic
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from direct_fixtures import ROOT, build, fake, state as fixture_state
from core import orchestrator
from shared import direct_story, generation_scope
from shared.direct_outputs import collect_output
from shared.direct_media import DirectMediaAdapter
from shared.media_errors import Scope
from test_direct_outputs import HOSTS, URL, generated, response
from scripts.real_machine_hooks import DirectToolEvidence


class PlannedDurationTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".data" / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=scratch)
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
        results = []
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
                def project():
                    scope = generation_scope.freeze(generation_scope.prepare(state, {}), "video", "smoke", [shot_id])
                    self.assertEqual(scope["run_id"], run_id)
                    return scope, shot["adapter_routes"]["primary"]["params"]["duration"]

                scope, requested = evidence.call("freeze_duration", project,
                    lambda row: dict(result_category="planned", result_revision=state["plan_version"]))
                self.assertEqual(requested, duration)
                self.assertEqual(scope["shot_ids"], [shot_id])
                results.append((state["plan_version"], shot_id, requested, scope["target_hashes"][shot_id]))

        # A second, independent in-memory plan supplies a verified direct profile.
        # The original long dialogue shots retain their exact plans, never a 4s replacement.
        def compile_sample():
            sample = orchestrator.init_run_plan(
                blueprint_id="free_create", _persist=False, run_id="sample", resolution="480p",
                aspect_ratio="16:9", enable_audio=False, conversation_id="b"*32,
                generation_settings=fixture_state()["generation_settings"],
                script_shots=[dict(duration_sec=4, visual_action="圆球滚动", dialogue_mode="none")],
            )
            return build(sample, "ark-video", run_id="sample", phase="smoke").plans[0].compile()
        compiled = evidence.call("compile_video_profile", compile_sample,
            lambda row: dict(result_category="compiled", result_count=row.item.quantity))
        api = DirectMediaAdapter(compiled.quote.route, Scope(
            "a"*32, "sample", compiled.item.target, compiled.quote.scope_digest,
            "attempt", "request", compiled.quote.route.ref.version))
        task = "owned-sample"
        submission = fake({"id": task})
        receipt = evidence.call("submit_sample", lambda: asyncio.run(api.submit(compiled.intent, submission)),
            lambda row: dict(result_category=row.state, submit_count=submission.send.await_count))
        status = fake({"id": task, "status": "succeeded", "content": {"video_url": URL}, "duration": 4})
        result = evidence.call("query_original", lambda: asyncio.run(api.query(
            receipt.accepted, status, prompt=compiled.intent.prompt)),
            lambda row: dict(result_category=row.state, result_count=status.send.await_count))
        with patch("shared.direct_outputs.download") as download:
            response(download, generated("mp4", "864x496", frames=96), "video/mp4")
            output = evidence.call("collect_output", lambda: asyncio.run(collect_output(
                api, compiled.intent, result, Path(self.directory.name), allowed_hosts=HOSTS, deadline=monotonic()+20)),
                lambda row: dict(result_category="verified", result_count=row.frames))

        def verify_route():
            self.assertEqual([(shot_id, seconds) for _, shot_id, seconds, _ in results],
                             [(shot_id, seconds) for _, shot_id, seconds in checked])
            route, request = submission.send.await_args.args
            self.assertEqual(route, compiled.quote.route)
            self.assertEqual([call["name"] for call in evidence.calls], ["freeze_duration"] * len(checked) +
                             ["compile_video_profile", "submit_sample", "query_original", "collect_output"])
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.body)["duration"], 4)
            self.assertEqual((output.duration_us, output.frames, output.has_audio), (4_000_000, 96, False))
            self.assertGreater(output.path.stat().st_size, 0)
            return {"result_count": len(results)}

        def verify_identity():
            self.assertEqual(len({row[3] for row in results}), len(checked))
            self.assertEqual(result.accepted, receipt.accepted)
            self.assertEqual(result.accepted.provider_task_id, task)
            query = status.send.await_args.args[1]
            self.assertEqual(query.method, "GET")
            self.assertTrue(query.path.endswith("/" + task))
            self.assertEqual(orchestrator.load_run_state(run_id)["plan_version"], results[-1][0])
            return {"matched_count": len(results)}

        def verify_downloads():
            submission.send.assert_awaited_once()
            status.send.assert_awaited_once()
            download.assert_awaited_once()
            self.assertEqual(download.await_args.args[0], URL)
            return {"resource_count": download.await_count}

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

        # Keep authored duration, even if one historical route used automatic timing.
        trace = self.enterContext(DirectToolEvidence(self._testMethodName, {"run_id": state["run_id"]}))
        selected = trace.call("select_video_target", lambda: direct_story.select(state, "smoke", ["shot_01"]),
                              lambda row: dict(result_category=row[0], result_count=len(row[1])))
        self.assertEqual(selected, ("video", ("shot_01",)))
        self.assertEqual(shot["duration_sec"], 22)
        self.assertEqual(shot["adapter_routes"]["primary"]["params"]["duration"], 22)
        self.assertEqual(orchestrator._calc_duration(22, "auto_minus_one", low_credit=True), 22)
        # An auto-duration sentinel cannot override the exact selected direct profile.
        def check_conflict():
            sample = fixture_state()
            sample["video_shots"][0]["adapter_routes"]["primary"]["params"]["duration"] = -1
            with self.assertRaisesRegex(ValueError, "分镜与拍摄规格"):
                build(sample, "ark-video")
            return dict(result_category="conflict_rejected", result_count=0)
        trace.call("check_route_duration", check_conflict, dict)
        self.confirm_plan(trace, state, ["select_video_target", "check_route_duration"])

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
