"""Replay reference bindings, VideoRead inputs and take selection without a paid provider."""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

EXP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXP_ROOT))

from core.executor import run_generation
from core.loader import TEMPLATES_ROOT
from core.orchestrator import authorize_run_generation
from core.orchestrator import build_ui_view, init_run_plan, load_run_state, patch_run_stage, save_run_state
from core.video_read import VIDEO_ENGINE,read_video

PATCHES = Path(__file__).parent / "fixtures" / "trouble_maker_ref_patches.json"
STAGE_URL = "https://assets.example/stage.jpg"
BLUEPRINT = TEMPLATES_ROOT / "blueprints" / "trouble_maker"


class TroubleMakerReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.enterContext(patch("core.orchestrator.RUNS_ROOT", self.directory))
        self.rid = "test_trouble_maker"
        init_run_plan(
            run_id=self.rid,
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            style_id="style_french_picturebook",
            slot_args={
                "Slot_Lead_A": "char_genshin_zhongli",
                "Slot_Lead_B": "char_genshin_hutao",
                "Slot_Crowd_VIP": "char_genshin_c2912",
            },
        )

    def replay_shots(self, ids: list[str]) -> dict[str, dict]:
        state = patch_run_stage(self.rid, "add_ref_image", {
            "ref_id": "scene_feifan_plaza", "title": "剧场舞台", "prompt": "绘本剧场空镜",
            "bind_to_shots": ids,
        })
        # Supply the result of the already finished stage image and clip uploads.
        state["design_image_stage"][0].update(status="completed", result_url=STAGE_URL)
        for shot in state["video_shots"]:
            shot["uploaded_clip_url"] = f"https://assets.example/{shot['shot_id']}.mp4"
            for ref in shot["ref_images"]:
                if ref.get("stage_ref") == "design:scene_feifan_plaza":
                    ref["uploaded_url"] = STAGE_URL
        save_run_state(state)
        for step in json.loads(PATCHES.read_text())["patches"]:
            if step["payload"]["shot_id"] in ids:
                state = patch_run_stage(self.rid, step["stage"], step["payload"])
        return {shot["shot_id"]: shot for shot in state["video_shots"]}

    def check_generation_bindings(self, ids: list[str], shots: dict[str, dict]) -> None:
        requests = {}

        def capture(command: list[str]) -> dict:
            path = Path(command[command.index("--params-json") + 1])
            params = json.loads(path.read_text())
            sid = Path(params["ref_videos"][0]).stem
            requests[sid] = (command[command.index("--prompt") + 1], params["ref_images"])
            return {"ok": True, "data": {"result_urls": [Path(shots[sid]["source_clip_local"]).as_uri()]}}

        with patch("core.executor.preprocess_run_media", return_value={}):
            authorize_run_generation(self.rid, "repair", ids)
            run_generation(self.rid, phase="repair", shot_ids=ids, runner=capture, max_concurrency=1)
        self.assertEqual(set(requests), set(ids))
        differences = {}
        for sid, (prompt, urls) in requests.items():
            # Compare the director's directions in the outgoing CLI command with the array in its --params-json.
            # The index header describes that same array and must not serve as evidence about the body.
            _, marker, body = prompt.partition("严格保持")
            self.assertTrue(marker, sid)
            named = {int(i): name for i, name in re.findall(r"图(\d+)\]?\s*（([^，）]+)", body)}
            scene = re.search(r"图(\d+)\]?\s*(?:一致的|的)《非凡之爱》", body)
            self.assertIsNotNone(scene, sid)
            named[int(scene[1])] = "剧场舞台"
            self.assertEqual(set(named), set(range(1, len(urls) + 1)), sid)
            owners = {
                ref.get("uploaded_url") or ref["cloud_asset_id"]: ref["owner_name"]
                for ref in shots[sid]["ref_images"]
            }
            mismatches = [(i, named[i], owners[url]) for i, url in enumerate(urls, 1) if named[i] != owners[url]]
            if mismatches:
                differences[sid] = mismatches
        self.assertEqual({}, differences, "镜号 -> (图号, 正文所指, 提交图片)")

    def test_generation_unchanged_cast(self) -> None:
        ids = ["shot_01", "shot_02", "shot_06", "shot_08", "shot_10"]
        self.check_generation_bindings(ids, self.replay_shots(ids))

    def test_generation_added_dancers(self) -> None:
        ids = ["shot_03", "shot_05", "shot_09"]
        self.check_generation_bindings(ids, self.replay_shots(ids))

    def test_generation_changed_audience(self) -> None:
        ids = ["shot_04", "shot_07"]
        self.check_generation_bindings(ids, self.replay_shots(ids))

    def test_same_five_images_with_corrected_director_numbers(self) -> None:
        sid = "shot_03"
        shots = self.replay_shots([sid])
        steps = json.loads(PATCHES.read_text())["patches"]
        repair = next(s["payload"] for s in steps if s["stage"] == "qc_repair" and s["payload"]["shot_id"] == sid)
        # Exchange only the three mistaken numbers. All five material bindings stay in place.
        corrected_numbers = {"3": "4", "4": "5", "5": "3"}
        body = re.sub(r"\[参考图([345])\]", lambda m: f"[参考图{corrected_numbers[m[1]]}]", repair["prompt"])
        patch_run_stage(self.rid, "qc_repair", {**repair, "prompt": body})
        self.check_generation_bindings([sid], shots)

    def test_title_change_preserves_director_instructions(self) -> None:
        sid = "shot_03"
        original = "保留领舞的交错走位，背景改为木质剧场。"
        before = patch_run_stage(self.rid, "shot_refs", {"shot_id": sid, "prompt": original})
        self.assertIn(original, next(s["prompt"] for s in before["video_shots"] if s["shot_id"] == sid))
        state = patch_run_stage(self.rid, "shot_refs", {"shot_id": sid, "title": "交错走位"})
        shot = next(s for s in state["video_shots"] if s["shot_id"] == sid)
        self.assertEqual(shot["title"], "交错走位")
        self.assertIn(original, shot["prompt"])

    def check_audit_images(self, local_character: bool, include_refs: bool = True) -> None:
        state = load_run_state(self.rid)
        shot = next(s for s in state["video_shots"] if s["shot_id"] == "shot_02")
        shot["generated_local_path"] = shot["source_clip_local"]
        # Two distinguishable, valid JPEGs. Only availability of the character image varies.
        character = TEMPLATES_ROOT / "blueprints/huaqiang_maigua/previews/cover.jpg"
        stage = BLUEPRINT / "previews/cover.jpg"
        character_url = "https://assets.example/hutao.jpg"
        shot["ref_images"] = [
            {"owner_name": "胡桃", "local_path": str(character) if local_character else None,
             "uploaded_url": character_url, "cloud_asset_id": character_url, "pack_id": "char_genshin_hutao"},
            {"owner_name": "剧场舞台", "local_path": str(stage), "stage_ref": "design:stage"},
        ]
        save_run_state(state)
        parts = []

        def respond(req, **kwargs):
            url = req if isinstance(req, str) else req.full_url
            if url == character_url:
                return io.BytesIO(character.read_bytes())
            raise AssertionError(url)

        def shared(messages,model=None):
            parts.extend(messages[0]['content']);return '{"verdict":"pass"}'

        with patch("core.video_read._shared_vision", side_effect=shared),patch("core.web_research.validate_public_http_url", side_effect=lambda u: u),patch("urllib.request.urlopen", side_effect=respond):
            report = read_video(
                "shot_02",
                self.rid,
                include_refs=include_refs,
                provider=VIDEO_ENGINE,
            )
        self.assertEqual(report["engine"], VIDEO_ENGINE, report["engine_errors"])
        videos = [part["video_url"]["url"] for part in parts if part["type"] == "video_url"]
        self.assertEqual(len(videos), 1)
        self.assertTrue(videos[0].startswith("data:video/mp4;base64,"))
        self.assertEqual(base64.b64decode(videos[0].split(",", 1)[1]), Path(shot["source_clip_local"]).read_bytes())
        self.assertIsNone(report["audio_and_lipsync"]["matches_expected_dialogue"])
        images = [base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                  for part in parts if part["type"] == "image_url"]
        if include_refs:
            self.assertIn(stage.read_bytes(), images, "缺少舞台图")
            self.assertTrue(character.read_bytes() in images, "请求带了舞台图，缺少角色图")
        else:
            self.assertEqual(images, [])

    def test_video_read_local_character_and_stage(self) -> None:
        self.check_audit_images(local_character=True)

    def test_video_read_cloud_character_and_local_stage(self) -> None:
        self.check_audit_images(local_character=False)

    def test_video_read_references_explicitly_disabled(self) -> None:
        self.check_audit_images(local_character=True, include_refs=False)

    def check_selected_take(self, selected: int, audit_first: bool = True) -> None:
        sid = "shot_03"
        state = load_run_state(self.rid)
        shot = next(s for s in state["video_shots"] if s["shot_id"] == sid)
        versions = [self.directory / f"{sid}_v{i}.mp4" for i in (1, 2)]
        shot["takes"] = []
        for i, path in enumerate(versions, 1):
            shutil.copyfile(shot["source_clip_local"], path)
            shot["takes"].append({"take_id": path.stem, "version": i, "local_path": str(path)})
        save_run_state(state)
        for i, verdict in [(1, "pass"), (2, "fail")]:
            patch_run_stage(self.rid, "select_take", {"shot_id": sid, "version": i})
            if i == 1 and not audit_first:
                continue
            expected = {"verdict": verdict, "summary": f"第{i}版", "issues": []}
            report = read_video(sid, self.rid, invoker=lambda req: expected)
            self.assertEqual(report["video_path"], str(versions[i - 1]))

        current = patch_run_stage(self.rid, "select_take", {"shot_id": sid, "version": selected})
        view = next(s for s in build_ui_view(current)["readable_shots"] if s["shot_id"] == sid)
        self.assertEqual(view["generated_local_path"], str(versions[selected - 1]))
        reports = [r for r in current["qc_reports"] if r["video_path"] == view["generated_local_path"]]
        self.assertEqual(len(reports), int(selected == 2 or audit_first))
        expected_summary = reports[-1]["summary"] if reports else None
        self.assertEqual((view["latest_qc_report"] or {}).get("summary"), expected_summary)

    def test_current_take_displays_its_own_audit(self) -> None:
        self.check_selected_take(2)

    def test_restored_take_displays_its_own_audit(self) -> None:
        self.check_selected_take(1)

    def test_restored_unaudited_take_has_no_audit(self) -> None:
        self.check_selected_take(1, audit_first=False)

    def test_group_audit_keeps_all_five_images_including_large_cloud_png(self) -> None:
        from core.video_read import _prepare_audit_images
        from core.orchestrator import audit_ref_sources
        from unittest.mock import Mock
        import subprocess

        shot = self.replay_shots(["shot_03"])["shot_03"]
        sources = audit_ref_sources([shot])
        self.assertEqual([label for label, _ in sources], ["钟离", "胡桃", "剧场舞台", "魈", "芙宁娜"])
        png = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(BLUEPRINT / "previews/cover.jpg"),
                                       "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"])
        # Padding after IEND reproduces the historical upload size without storing a multi-MB fixture.
        large = png + bytes(4 * 1024 * 1024)
        jpeg = (BLUEPRINT / "previews/cover.jpg").read_bytes()
        replies = Mock(side_effect=[io.BytesIO(jpeg) for _ in range(4)] + [io.BytesIO(large)])
        errors = []
        with patch("core.web_research.validate_public_http_url", side_effect=lambda u: u), \
             patch("urllib.request.urlopen", replies):
            files = _prepare_audit_images(sources, self.directory, errors)
        self.assertEqual(errors, [])
        self.assertEqual([label for label, _ in files], [label for label, _ in sources])
        self.assertEqual(files[-1][1].suffix, ".jpg")
        self.assertLess(files[-1][1].stat().st_size, len(large))

    def test_route_cannot_drop_a_referenced_stage(self) -> None:
        from core.executor import _submission_prompt

        shot = self.replay_shots(["shot_03"])["shot_03"]
        with self.assertRaisesRegex(ValueError, "参考图3"):
            _submission_prompt(shot, [r for r in shot["ref_images"] if r.get("pack_id")])

    def test_legacy_prompt_corrected_without_patching_run(self) -> None:
        from core.executor import _submission_prompt

        shots = self.replay_shots(["shot_03"])
        shot = shots["shot_03"]
        step = next(s for s in json.loads(PATCHES.read_text())["patches"]
                    if s["stage"] == "qc_repair" and s["payload"]["shot_id"] == "shot_03")
        legacy = "[参考图3]（魈"
        shot["prompt"] = step["payload"]["prompt"]
        self.assertIn(legacy, shot["prompt"])
        wire = _submission_prompt(shot, shot["ref_images"])
        self.assertIn("[参考图4]（魈", wire.split("严格保持", 1)[1])
        self.assertIn(legacy, shot["prompt"])
