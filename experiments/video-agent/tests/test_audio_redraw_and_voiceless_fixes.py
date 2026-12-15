"""Regression tests for dry-audio preservation during character redraws and voiceless character dialogue."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parent.parent
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import catalog, executor, media_ops, orchestrator, uploads, video_read


def _make_sample_png(path: Path, color: str = "blue") -> Path:
    r = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=512x512:d=1",
            "-frames:v",
            "1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and path.is_file(), r.stderr
    return path


def _make_sample_mp4(path: Path, color: str = "green") -> Path:
    r = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=640x360:d=2:r=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and path.is_file(), r.stderr
    return path


class AudioRedrawAndVoicelessFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        from exact_algorithm_fixture import bind_exact_algorithm_fixture
        bind_exact_algorithm_fixture(self)
        self._created_runs: list[str] = []
        self._created_upload_ids: list[str] = []
        self._tmpdir = tempfile.TemporaryDirectory(prefix="va_aud_redraw_")
        self.tdir = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        for rid in self._created_runs:
            rdir = orchestrator.run_dir_of(rid)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)
        for uid in self._created_upload_ids:
            try:
                uploads.delete_upload(uid)
            except Exception:
                pass
        self._tmpdir.cleanup()

    def _track_run(self, state: dict) -> str:
        rid = state["run_id"]
        self._created_runs.append(rid)
        return rid

    def test_fix1_stylize_first_then_enable_audio_preserves_dry_audio_to_wire(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_dafeiyu"},
            topic="先转绘后开干声回归测试",
            enable_audio=False,
            max_shots=3,
        )
        rid = self._track_run(st)
        self.assertEqual(st["sound_mode"], "纯音乐后期贴回")
        self.assertTrue(all(len(s.get("ref_audios", [])) == 0 for s in st["video_shots"]))

        # Step 1: Redraw / stylize character BEFORE enabling audio (moves raw char_dafeiyu into superseded_ref_images)
        st = orchestrator.patch_run_stage(
            rid,
            "world_adapt",
            {
                "target_style_name": "水彩绘本风",
                "target_style_desc": "手绘暖色水彩绘本画风",
                "stylize_characters": True,
                "keep_original_scene": True,
            },
        )
        for sh in st["video_shots"]:
            self.assertFalse(any(r.get("pack_id") == "char_dafeiyu" for r in sh["ref_images"]))
            self.assertTrue(any(r.get("stage_ref") == "design:design_style_char_dafeiyu" for r in sh["ref_images"]))
            self.assertTrue(any(r.get("pack_id") == "char_dafeiyu" for r in sh.get("superseded_ref_images", [])))

        # Step 2: Enable audio AFTER stylization via three distinct paths (without explicit speakers)
        st = orchestrator.patch_run_stage(rid, "shot_refs", {"shot_id": "shot_01", "enable_audio": True})
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {"items": [{"shot_id": "shot_02", "enable_audio": True, "new_dialogue": "测试第二镜干声回填"}]},
        )
        st = orchestrator.patch_run_stage(
            rid,
            "qc_repair",
            {"shot_id": "shot_03", "issue": "补开配音", "enable_audio": True, "dialogue": "测试第三镜干声回填"},
        )

        for sid in ("shot_01", "shot_02", "shot_03"):
            sh = next(s for s in st["video_shots"] if s["shot_id"] == sid)
            self.assertEqual(sh["generation_mode"], "多图配干声重拍", sid)
            self.assertTrue(sh["shot_spec"]["audio_enabled"], sid)
            self.assertTrue(sh["adapter_routes"]["primary"]["params"]["sound"], sid)
            self.assertEqual([a["pack_id"] for a in sh["ref_audios"]], ["char_dafeiyu"], sid)
            self.assertIn("[参考音频1]", sh["prompt"], sid)

        # Step 3: Wire-level execution test (design -> smoke) asserting audio_urls & stylized design image are submitted
        sample_png = _make_sample_png(self.tdir / "stylized.png", "orange")
        sample_mp4 = _make_sample_mp4(self.tdir / "shot01.mp4", "teal")
        submitted_video_params: list[dict] = []

        def fake_upload_cached(local_path: Path, cache_path: Path, project_id=None, dry_run=False) -> dict:
            return {
                "url": f"https://cdn.example.com/u/{local_path.name}",
                "asset_id": f"aid_{local_path.stem}",
                "name": local_path.name,
                "local_path": str(local_path),
                "cache_hit": False,
            }

        def fake_download(url: str, dst: Path, **_kw) -> Path:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src = sample_png if dst.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else sample_mp4
            shutil.copy2(src, dst)
            return dst

        def fake_runner(cmd: list[str]) -> dict:
            if "generate" in cmd:
                pfile = Path(cmd[cmd.index("--params-json") + 1])
                params = json.loads(pfile.read_text(encoding="utf-8"))
                if "video" in cmd:
                    submitted_video_params.append(params)
                    return {
                        "ok": True,
                        "data": {
                            "task": {
                                "id": "t_vid_1",
                                "status": "succeeded",
                                "result_url": "https://cdn.example.com/res/shot01.mp4",
                            }
                        },
                    }
                return {
                    "ok": True,
                    "data": {
                        "task": {
                            "id": "t_img_1",
                            "status": "succeeded",
                            "result_url": "https://cdn.example.com/res/design_style_char_dafeiyu.png",
                        }
                    },
                }
            return {"ok": True, "data": {}}

        with mock.patch.object(media_ops, "upload_asset_cached", side_effect=fake_upload_cached), mock.patch.object(
            executor, "_download_url", side_effect=fake_download
        ):
            orchestrator.authorize_run_generation(rid, "design")
            executor.run_generation(rid, phase="design", runner=fake_runner, auto_create_project=False)
            orchestrator.authorize_run_generation(rid, "smoke")
            executor.run_generation(rid, phase="smoke", runner=fake_runner, auto_create_project=False)

        self.assertEqual(len(submitted_video_params), 1)
        vparams = submitted_video_params[0]
        self.assertTrue(vparams.get("sound"))
        self.assertEqual(len(vparams.get("audio_urls") or []), 1)
        self.assertIn("https://cdn.example.com/u/", vparams["audio_urls"][0])
        submitted_imgs = vparams.get("ref_images") or vparams.get("image_urls") or []
        self.assertEqual(len(submitted_imgs), 1)
        self.assertIn("design_style_char_dafeiyu", submitted_imgs[0])

    def test_fix2_world_adapt_rename_keeps_dry_audio_through_script_and_preprocess(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_dafeiyu"},
            topic="角色转绘改名干声保留测试",
            enable_audio=True,
            max_shots=2,
        )
        rid = self._track_run(st)

        st = orchestrator.patch_run_stage(
            rid,
            "world_adapt",
            {
                "target_style_name": "赛博朋克",
                "target_style_desc": "霓虹雨夜赛博朋克画风",
                "stylize_characters": True,
                "keep_original_scene": True,
                "character_names": {"char_dafeiyu": "赛博大肥鱼"},
            },
        )
        self.assertEqual(st["bound_characters"][0]["canonical_name"], "赛博大肥鱼")
        self.assertEqual(st["video_shots"][0]["ref_audios"][0]["canonical_name"], "赛博大肥鱼")
        self.assertIn("赛博大肥鱼", st["video_shots"][0]["prompt"])

        # Subsequent script stage referencing the NEW name must still bind char_dafeiyu's dry audio
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {
                        "shot_id": "shot_01",
                        "speakers": ["赛博大肥鱼"],
                        "new_dialogue": "霓虹灯亮起来了，出发！",
                    }
                ]
            },
        )
        sh1 = st["video_shots"][0]
        self.assertEqual(sh1["speakers"], ["赛博大肥鱼"])
        self.assertEqual(len(sh1["ref_audios"]), 1)
        self.assertEqual(sh1["ref_audios"][0]["pack_id"], "char_dafeiyu")
        self.assertEqual(sh1["ref_audios"][0]["canonical_name"], "赛博大肥鱼")

        # media_ops.preprocess_run_media must NOT deactivate the renamed speaker's dry audio
        def fake_up(lp: Path, cache_path: Path, project_id=None, dry_run=False) -> dict:
            return {"url": f"https://cdn.example.com/u/{lp.name}", "asset_id": "a1", "name": lp.name, "local_path": str(lp)}

        with mock.patch.object(media_ops, "upload_asset_cached", side_effect=fake_up):
            media_ops.preprocess_run_media(rid, shot_ids=["shot_01"], upload=True, dry_run=False)
        st = orchestrator.load_run_state(rid)

        aud0 = st["video_shots"][0]["ref_audios"][0]
        self.assertFalse(aud0.get("inactive_for_shot"), f"Renamed speaker audio was wrongly deactivated: {aud0}")
        self.assertTrue(str(aud0.get("uploaded_url") or "").startswith("https://cdn.example.com/u/"))

    def test_fix3_manual_add_ref_image_auto_supersedes_and_remove_refs_preserves_audio(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead_A": "char_dafeiyu", "Slot_Lead_B": "char_genshin_zhongli"},
            topic="手动重绘与remove_refs保留干声测试",
            enable_audio=True,
            max_shots=3,
        )
        rid = self._track_run(st)

        # A) Single-character redraw without explicit replaces_pack_id -> auto-infers replaces_pack_id & preserves ref_audios
        st = orchestrator.patch_run_stage(
            rid,
            "add_ref_image",
            {
                "ref_id": "design_manual_dafeiyu",
                "title": "手绘大肥鱼转绘定妆",
                "role_tag": "角色转绘",
                "source_refs": ["char:char_dafeiyu"],
                "prompt": "参考 [参考图1]，将大肥鱼转绘为水墨国风定妆立绘。",
                "bind_to_shots": ["shot_01"],
            },
        )
        d_auto = next(d for d in st["design_image_stage"] if d["design_id"] == "design_manual_dafeiyu")
        self.assertEqual(d_auto["replaces_pack_id"], "char_dafeiyu")
        sh1 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_01")
        self.assertFalse(any(r.get("pack_id") == "char_dafeiyu" for r in sh1["ref_images"]))
        self.assertTrue(any(r.get("pack_id") == "char_dafeiyu" for r in sh1.get("superseded_ref_images", [])))
        self.assertIn("char_dafeiyu", [a.get("pack_id") for a in sh1["ref_audios"]])

        # B) Multi-character group sheet must NOT auto-infer replaces_pack_id
        st = orchestrator.patch_run_stage(
            rid,
            "add_ref_image",
            {
                "ref_id": "design_two_char_keyframe",
                "title": "双人同框关键帧",
                "role_tag": "镜头首帧",
                "source_refs": ["char:char_dafeiyu", "char:char_genshin_zhongli"],
                "prompt": "参考 [参考图1] 和 [参考图2]，生成两人对话首帧。",
                "bind_to_shots": ["shot_02"],
            },
        )
        d_multi = next(d for d in st["design_image_stage"] if d["design_id"] == "design_two_char_keyframe")
        self.assertIsNone(d_multi["replaces_pack_id"])

        # C) shot_refs(remove_refs=["char:char_dafeiyu"]) removes image ONLY while preserving ref_audios!
        st = orchestrator.patch_run_stage(
            rid,
            "shot_refs",
            {"shot_id": "shot_02", "remove_refs": ["char:char_dafeiyu"]},
        )
        sh2 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_02")
        self.assertFalse(any(r.get("pack_id") == "char_dafeiyu" for r in sh2["ref_images"]))
        self.assertIn("char_dafeiyu", [a.get("pack_id") for a in sh2["ref_audios"]])

    def test_fix4_builtin_npc_stylize_manual_redraw_and_replace_slot(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_dafeiyu", "Slot_Core_Prop": "量子西瓜"},
            topic="买量子西瓜",
        )
        rid = self._track_run(st)

        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))

        # A) world_adapt(stylize_characters=True) also stylizes built-in CH_NPC_01 and preserves AUD_NPC_SELLER
        st = orchestrator.patch_run_stage(
            rid,
            "world_adapt",
            {
                "target_style_name": "日系绘本风",
                "target_style_desc": "清新日系手绘绘本画风",
                "stylize_characters": True,
                "keep_original_scene": True,
                "character_names": {"CH_NPC_01": "绘本风水果摊老板"},
            },
        )
        npc_design = next((d for d in st["design_image_stage"] if d["design_id"] == "design_style_CH_NPC_01"), None)
        self.assertIsNotNone(npc_design)
        self.assertEqual(npc_design["replaces_pack_id"], "CH_NPC_01")
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertFalse(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))
        self.assertTrue(any(r.get("stage_ref") == "design:design_style_CH_NPC_01" for r in sh7["ref_images"]))
        self.assertTrue(any(r.get("asset_code") == "CH_NPC_01" for r in sh7.get("superseded_ref_images", [])))
        aud_seller = next((a for a in sh7["ref_audios"] if a.get("asset_code") == "AUD_NPC_SELLER"), None)
        self.assertIsNotNone(aud_seller)
        self.assertEqual(aud_seller["canonical_name"], "绘本风水果摊老板")

        # Short NPC speaker alias ("老板") still matches AUD_NPC_SELLER in script & preprocess_run_media
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {"items": [{"shot_id": "shot_07", "speakers": ["老板"], "new_dialogue": "你劈我量子瓜是吧！"}]},
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))
        media_ops.preprocess_run_media(rid, shot_ids=["shot_07"], upload=True, dry_run=True)
        st = orchestrator.load_run_state(rid)
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        aud_s7 = next(a for a in sh7["ref_audios"] if a.get("asset_code") == "AUD_NPC_SELLER")
        self.assertFalse(aud_s7.get("inactive_for_shot"))

        # B) Removing design_style_CH_NPC_01 restores raw CH_NPC_01; manual add_ref_image(source_refs=["CH_NPC_01"]) works
        st = orchestrator.patch_run_stage(rid, "remove_ref_image", {"ref_id": "design_style_CH_NPC_01"})
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))

        st = orchestrator.patch_run_stage(
            rid,
            "add_ref_image",
            {
                "ref_id": "design_manual_seller",
                "title": "手动重绘摊主",
                "role_tag": "角色转绘",
                "source_refs": ["CH_NPC_01"],
                "prompt": "参考 [参考图1]，将水果摊老板重绘为国风卡通形象。",
                "bind_to_shots": ["shot_07"],
            },
        )
        d_man = next(d for d in st["design_image_stage"] if d["design_id"] == "design_manual_seller")
        self.assertEqual(d_man["replaces_pack_id"], "CH_NPC_01")
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertFalse(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))

        # C) replace_slot(Slot_Seller -> new external character without preserve_slot_audio) drops AUD_NPC_SELLER
        #    so a new character (e.g. GPT娘) NEVER inherits the original male melon-seller voice!
        st = orchestrator.patch_run_stage(
            rid,
            "replace_slot",
            {"slot_id": "Slot_Seller", "mode": "replace_cast", "character": {"name": "GPT娘", "adhoc": True, "appearance": "白发少女"}},
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertFalse(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))
        self.assertFalse(
            any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]),
            "Recasting Slot_Seller to a new external character must NOT secretly hijack AUD_NPC_SELLER!",
        )

        # C2) Explicit LLM voice binding (`ref_audios=["kit_audio:AUD_NPC_SELLER"]`) OR `preserve_slot_audio=True`
        #     explicitly re-attaches / preserves the NPC dry audio when visually redrawing the seller!
        st = orchestrator.patch_run_stage(
            rid,
            "shot_refs",
            {"shot_id": "shot_07", "ref_audios": ["kit_audio:AUD_NPC_SELLER"], "speakers": ["水果摊老板"]},
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))

        up_png = _make_sample_png(self.tdir / "seller_redraw.png", "purple")
        up_rec = uploads.register_upload_file(str(up_png), role_tag="像素风瓜贩", note="像素风瓜贩")
        self._created_upload_ids.append(up_rec["upload_id"])

        st = orchestrator.patch_run_stage(
            rid,
            "replace_slot",
            {
                "slot_id": "Slot_Seller",
                "mode": "replace_cast",
                "character": f"upload:{up_rec['upload_id']}",
                "preserve_slot_audio": True,
            },
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertFalse(any(r.get("asset_code") == "CH_NPC_01" for r in sh7["ref_images"]))
        aud_s7_up = next((a for a in sh7["ref_audios"] if a.get("asset_code") == "AUD_NPC_SELLER"), None)
        self.assertIsNotNone(aud_s7_up)
        self.assertEqual(aud_s7_up["canonical_name"], "像素风瓜贩")
        # Speaker matching with new upload name keeps AUD_NPC_SELLER active!
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {"items": [{"shot_id": "shot_07", "speakers": ["像素风瓜贩"], "new_dialogue": "这瓜保熟！"}]},
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))

        # D) replace_slot(Slot_Seller -> distinct library character char_genshin_zhongli) swaps BOTH image and dry audio
        st = orchestrator.patch_run_stage(
            rid,
            "replace_slot",
            {"slot_id": "Slot_Seller", "mode": "replace_cast", "character": "char_genshin_zhongli"},
        )
        sh7 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertFalse(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in sh7["ref_audios"]))
        self.assertTrue(any(a.get("pack_id") == "char_genshin_zhongli" for a in sh7["ref_audios"]))

    def test_fix5_shot_refs_ref2v_preserves_voiceless_dialogue_audio(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_genshin_kong"},
            topic="无干声角色ref2v保留声音测试",
            enable_audio=True,
            script_shots=[
                {
                    "title": "开场独白",
                    "duration_sec": 4,
                    "speaker": "空",
                    "new_dialogue": "这片星空真是壮阔啊！",
                    "motion_prompt": "空抬头望向星空微笑说话",
                    "enable_audio": True,
                }
            ],
        )
        rid = self._track_run(st)
        sh1 = st["video_shots"][0]
        self.assertEqual(sh1["ref_audios"], [])
        self.assertEqual(sh1["generation_mode"], "多图配干声重拍")
        self.assertTrue(sh1["adapter_routes"]["primary"]["params"]["sound"])

        # Switching/re-applying generation_mode="ref2v" without re-passing enable_audio must NOT mute the shot!
        st = orchestrator.patch_run_stage(rid, "shot_refs", {"shot_id": "shot_01", "generation_mode": "ref2v"})
        sh1 = st["video_shots"][0]
        self.assertEqual(sh1["generation_mode"], "多图配干声重拍")
        self.assertTrue(sh1["shot_spec"]["audio_enabled"])
        self.assertTrue(sh1["adapter_routes"]["primary"]["params"]["sound"])

    def test_fix6_class3_voiceless_solo_speaker_syncs_prompt_without_error(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_dafeiyu_pet_comedy",
            slot_args={"Slot_Lead": "char_dafeiyu", "Slot_Partner": "char_genshin_kong"},
            topic="居家轻喜剧无干声搭档独白测试",
            max_shots=2,
        )
        rid = self._track_run(st)
        # Initially prompt template bakes [参考音频1]（大肥鱼干声...）
        self.assertIn("[参考音频1]", st["video_shots"][0]["prompt"])

        # Assigning solo voiceless speaker ("空") clears ref_audios=[] — must NOT crash _validate_prompt_audio_tags!
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {
                        "scene_id": "scene_01",
                        "speakers": ["空"],
                        "new_dialogue": "大肥鱼你又偷吃小鱼干了吧！",
                        "timeline_script": "0-4秒：空叉腰盯着零食柜无奈开口",
                    },
                    {
                        "scene_id": "scene_02",
                        "speakers": ["大肥鱼", "空"],
                        "new_dialogue": "大肥鱼：才没有！\n空：嘴角还有碎屑呢！",
                        "timeline_script": "0-4秒：大肥鱼甩尾狡辩，空指着她嘴角笑",
                    },
                ]
            },
        )
        sc1, sc2 = st["video_shots"][0], st["video_shots"][1]
        self.assertEqual(sc1["ref_audios"], [])
        self.assertNotIn("[参考音频1]", sc1["prompt"])
        self.assertIn("原生自然配音", sc1["prompt"])
        self.assertIn("空", sc1["prompt"])

        self.assertEqual([a["pack_id"] for a in sc2["ref_audios"]], ["char_dafeiyu"])
        self.assertIn("[参考音频1]", sc2["prompt"])
        self.assertIn("空 无预装干声", sc2["prompt"])

    def test_fix7_catalog_metadata_and_prompts_support_voiceless_dialogue(self) -> None:
        # 1) catalog.search & catalog.get keep supports_dub_reshoot=False while adding supports_native_dialogue=True
        cat_provider = catalog.LocalCatalogProvider()
        sr = cat_provider.search("空", entity_types=["character"])
        kong_entry = next((r for r in sr["results"] if r["id"] == "char_genshin_kong"), None)
        self.assertIsNotNone(kong_entry)
        self.assertFalse(kong_entry["supports_dub_reshoot"])
        self.assertTrue(kong_entry["supports_native_dialogue"])
        self.assertIn("原生自然配音", kong_entry["voice_note"])

        kong_detail = cat_provider.get("character", "char_genshin_kong")
        self.assertFalse(kong_detail["supports_dub_reshoot"])
        self.assertTrue(kong_detail["supports_native_dialogue"])
        self.assertIn("原生自然配音", kong_detail["voice_note"])

        # 2) bp_seawater_filter_rewrite prompts.json & plan_init script_stage have no stale external-TTS requirements
        sw_prompts = json.loads((Path(os.environ["VIDEO_AGENT_TEMPLATES_ROOT"]) / "blueprints" / "bp_seawater_filter_rewrite" / "prompts.json").read_text(encoding="utf-8"))
        raw_sw = json.dumps(sw_prompts, ensure_ascii=False)
        self.assertNotIn("生成实际干声测时", raw_sw)
        self.assertNotIn("needs_dialogue_takes", raw_sw)
        self.assertIn("原生自然配音", raw_sw)

        st_sw = orchestrator.init_run_plan(
            blueprint_id="bp_seawater_filter_rewrite",
            slot_args={"Slot_Protagonist": "char_genshin_kong"},
            topic="无干声主角过滤海水",
            max_shots=2,
        )
        self._track_run(st_sw)
        self.assertIn("原生自然配音", st_sw["script_stage"]["prompt"])
        self.assertTrue(st_sw["bound_characters"][0]["supports_native_dialogue"])
        self.assertEqual(st_sw["bound_characters"][0]["voice_mode"], "model_native_voice")

        # 3) Xiaobai carries the voice rule in its actual DSH system prompt.
        director=(EXP_ROOT.parents[1]/'dsh-worker'/'director.md').read_text(encoding='utf-8')
        self.assertIn("无干声说话人由模型原生自然配音开口", director)
        self.assertIn("remove_refs", director)

    def test_fix8_free_create_script_auto_enables_audio_and_infers_dialogue_prefix(self) -> None:
        # 2-step free_create initialized WITHOUT enable_audio=True and WITHOUT script_shots
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead_A": "char_dafeiyu", "Slot_Lead_B": "char_genshin_kong"},
            topic="两步自由创作自动开声测试",
            max_shots=3,
        )
        rid = self._track_run(st)
        self.assertEqual(st["sound_mode"], "纯音乐后期贴回")
        self.assertFalse(st["video_shots"][0]["shot_spec"]["audio_enabled"])

        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {
                        "shot_id": "shot_01",
                        "speakers": ["空"],
                        "new_dialogue": "你好呀，风真舒服！",
                        "motion_prompt": "空迎风微笑说话",
                    },
                    {
                        "shot_id": "shot_02",
                        "motion_prompt": "海面空镜日落，波光粼粼",
                    },
                    {
                        "shot_id": "shot_03",
                        "new_dialogue": "大肥鱼：喂，快看这边！\n空：来了来了！",
                        "motion_prompt": "两人站在甲板上回头对视搭话",
                    },
                ]
            },
        )
        sh1, sh2, sh3 = st["video_shots"]
        # shot_01: voiceless speaker auto-enabled!
        self.assertEqual(sh1["generation_mode"], "多图配干声重拍")
        self.assertTrue(sh1["shot_spec"]["audio_enabled"])
        self.assertTrue(sh1["adapter_routes"]["primary"]["params"]["sound"])
        self.assertIn("【台词与声音】", sh1["prompt"])
        self.assertIn("原生配音说话人（空）", sh1["prompt"])
        self.assertNotIn("未开口角色（空）", sh1["prompt"])
        self.assertIn("未开口角色（大肥鱼）", sh1["prompt"])

        # shot_02: silent scenery shot in same batch stays silent!
        self.assertFalse(sh2["shot_spec"]["audio_enabled"])
        self.assertFalse(sh2["adapter_routes"]["primary"]["params"]["sound"])

        # shot_03: dialogue prefix without explicit speakers backfills dafeiyu audio AND marks 空 as native-voice speaker
        self.assertTrue(sh3["shot_spec"]["audio_enabled"])
        self.assertTrue(sh3["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual([a["pack_id"] for a in sh3["ref_audios"]], ["char_dafeiyu"])
        self.assertIn("[参考音频1]", sh3["prompt"])
        self.assertIn("原生配音说话人（空）", sh3["prompt"])
        self.assertNotIn("保持闭嘴", sh3["prompt"])

        # Pure-music MV blueprint must still remain silent when enable_audio is omitted
        st_mv = orchestrator.init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": "char_dafeiyu"},
            topic="纯音乐MV保持静音",
            max_shots=2,
        )
        mv_rid = self._track_run(st_mv)
        gen_mv_shot = next(s for s in st_mv["video_shots"] if s.get("shot_state") == "generate")
        st_mv = orchestrator.patch_run_stage(
            mv_rid,
            "script",
            {"items": [{"shot_id": gen_mv_shot["shot_id"], "new_dialogue": "字幕测试"}]},
        )
        gen_mv_after = next(s for s in st_mv["video_shots"] if s["shot_id"] == gen_mv_shot["shot_id"])
        self.assertFalse(gen_mv_after["adapter_routes"]["primary"]["params"]["sound"])

    def test_llm_first_voice_inventory_explicit_ref_audios_and_prompt_ownership(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_dafeiyu", "Slot_Core_Prop": "显卡"},
            topic="买显卡",
        )
        rid = self._track_run(st)

        # 1) Available voices inventory exposes both character dry audio and built-in NPC dry audio tokens
        voices = orchestrator.collect_available_voices(st)
        voice_refs = {v["ref"] for v in voices}
        self.assertTrue(any(r.startswith("voice:char_dafeiyu") for r in voice_refs), voice_refs)
        self.assertIn("kit_audio:AUD_NPC_SELLER", voice_refs)
        wm = orchestrator.build_working_memory(st)
        self.assertTrue(any(v["ref"] == "kit_audio:AUD_NPC_SELLER" for v in wm["available_voices"]))

        # 2) LLM explicitly chooses ref_audios + voice_direction on shot_02 (exact voice_direction preserved verbatim)
        st = orchestrator.patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {
                        "shot_id": "shot_02",
                        "ref_audios": ["voice:char_dafeiyu"],
                        "speakers": ["自定义别名买家", "无声路人"],
                        "voice_direction": "由[参考音频1]（大肥鱼）俏皮质问，无声路人用自然原生青涩声线接梗回应",
                        "new_dialogue": "自定义别名买家：这卡保真吗？\n无声路人：绝对保真！",
                        "motion_prompt": "两人隔着摊位对话",
                    },
                    {
                        "shot_id": "shot_03",
                        "ref_audios": [],
                        "speakers": ["大肥鱼"],
                        "prompt": "中景镜头，大肥鱼双手叉腰用模型原生声线大声反问：“你这卡虚标了吧！”，无字幕水印。",
                        "new_dialogue": "你这卡虚标了吧！",
                    },
                ]
            },
        )
        sh2 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_02")
        sh3 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")
        self.assertTrue(sh2.get("explicit_ref_audios"))
        self.assertEqual([a.get("pack_id") for a in sh2["ref_audios"]], ["char_dafeiyu"])
        self.assertIn("由[参考音频1]（大肥鱼）俏皮质问，无声路人用自然原生青涩声线接梗回应", sh2["prompt"])
        self.assertNotIn("说话人音色绑定：", sh2["prompt"])

        # Explicit ref_audios=[] overrides automatic dry-audio attachment even for a voiced library character!
        self.assertTrue(sh3.get("explicit_ref_audios"))
        self.assertEqual(sh3["ref_audios"], [])
        self.assertTrue(sh3.get("custom_prompt_override"))
        self.assertIn("用模型原生声线大声反问", sh3["prompt"])
        self.assertNotIn("[参考音频1]", sh3["prompt"])

        # 3) media_ops.preprocess_run_media MUST respect explicit_ref_audios even when speaker name is a custom alias!
        media_ops.preprocess_run_media(rid, shot_ids=["shot_02"], upload=True, dry_run=True)
        st = orchestrator.load_run_state(rid)
        sh2_after = next(s for s in st["video_shots"] if s["shot_id"] == "shot_02")
        self.assertFalse(sh2_after["ref_audios"][0].get("inactive_for_shot"))

        # 4) format_shot_ref_audios reflects exact 1-based binding labels for LLM visibility
        aud_labels = orchestrator.format_shot_ref_audios(sh2_after)
        self.assertEqual(len(aud_labels), 1)
        self.assertIn("[参考音频1]", aud_labels[0])
        self.assertIn("voice:char_dafeiyu", aud_labels[0])

    def test_adversarial_redraw_voiceless_and_blended_edge_cases(self) -> None:
        # 1) world_adapt(stylize_characters=False, character_names=...) syncs rename & keeps dry audio (A3b)
        st1 = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_dafeiyu"},
            topic="仅改名不重绘",
            enable_audio=True,
            max_shots=1,
        )
        rid1 = self._track_run(st1)
        st1 = orchestrator.patch_run_stage(
            rid1,
            "world_adapt",
            {
                "target_style_name": "复古胶片",
                "target_style_desc": "90年代复古胶片质感",
                "stylize_characters": False,
                "keep_original_scene": True,
                "character_names": {"char_dafeiyu": "胶片大肥鱼"},
            },
        )
        self.assertEqual(st1["bound_characters"][0]["canonical_name"], "胶片大肥鱼")
        self.assertEqual(st1["video_shots"][0]["ref_audios"][0]["canonical_name"], "胶片大肥鱼")
        st1 = orchestrator.patch_run_stage(
            rid1,
            "script",
            {"items": [{"shot_id": "shot_01", "speakers": ["胶片大肥鱼"], "new_dialogue": "开机！"}]},
        )
        self.assertEqual(len(st1["video_shots"][0]["ref_audios"]), 1)

        # 2) character_view preserves custom renamed canonical_name (A3e)
        st1 = orchestrator.patch_run_stage(rid1, "character_view", {"pack_id": "char_dafeiyu", "variant_id": "chibi"})
        self.assertEqual(st1["bound_characters"][0]["canonical_name"], "胶片大肥鱼")

        # 3) add_ref_image single-char redraw infers replaces_pack_id across common/omitted role_tags (A4)
        st2 = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_dafeiyu"},
            topic="常见role_tag自动顶替",
            enable_audio=True,
            max_shots=4,
        )
        rid2 = self._track_run(st2)
        for sid, did, p in (
            ("shot_01", "d_omit", {"title": "水彩大肥鱼定妆图", "source_refs": ["char:char_dafeiyu"], "prompt": "参考[参考图1]重绘"}),
            ("shot_02", "d_tag1", {"title": "大肥鱼", "role_tag": "定妆图", "source_refs": ["char:char_dafeiyu"], "prompt": "参考[参考图1]重绘"}),
            ("shot_03", "d_tag2", {"title": "大肥鱼", "role_tag": "主角定妆", "source_refs": ["char:char_dafeiyu"], "prompt": "参考[参考图1]重绘"}),
            ("shot_04", "d_tag3", {"title": "大肥鱼", "role_tag": "画风转绘", "source_refs": ["char:char_dafeiyu"], "prompt": "参考[参考图1]重绘"}),
        ):
            st2 = orchestrator.patch_run_stage(rid2, "add_ref_image", {"ref_id": did, "bind_to_shots": [sid], **p})
            d = next(x for x in st2["design_image_stage"] if x["design_id"] == did)
            sh = next(x for x in st2["video_shots"] if x["shot_id"] == sid)
            self.assertEqual(d["replaces_pack_id"], "char_dafeiyu", did)
            self.assertFalse(any(r.get("pack_id") == "char_dafeiyu" for r in sh["ref_images"]), did)
            self.assertEqual([a.get("pack_id") for a in sh["ref_audios"]], ["char_dafeiyu"], did)

        # 4) add_shots inherits active stylized design & voiced mode when dialogue/speakers given (A8 + B6)
        st2 = orchestrator.patch_run_stage(
            rid2,
            "world_adapt",
            {"target_style_name": "水彩风", "target_style_desc": "水彩风", "stylize_characters": True, "keep_original_scene": True},
        )
        st2 = orchestrator.patch_run_stage(
            rid2,
            "add_shots",
            {
                "shots": [
                    {"shot_id": "added_voiced", "title": "新增对话镜", "duration_sec": 4, "speakers": ["大肥鱼"], "new_dialogue": "冲呀！", "prompt": "大肥鱼喊：冲呀！"},
                    {"shot_id": "added_native", "title": "新增原生镜", "duration_sec": 4, "ref_audios": [], "enable_audio": True, "speakers": ["空"], "new_dialogue": "收到！", "prompt": "空回应：收到！"},
                ]
            },
        )
        sh_add1 = next(s for s in st2["video_shots"] if s["shot_id"] == "added_voiced")
        sh_add2 = next(s for s in st2["video_shots"] if s["shot_id"] == "added_native")
        self.assertTrue(any(r.get("stage_ref") == "design:design_style_char_dafeiyu" for r in sh_add1["ref_images"]))
        self.assertTrue(sh_add1["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual([a.get("pack_id") for a in sh_add1["ref_audios"]], ["char_dafeiyu"])
        self.assertTrue(sh_add2["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual(sh_add2["ref_audios"], [])

        # 5) Mixed cast dialogue prefix with ONLY voiceless speaker does NOT leak voiced bystander audio (B3a/B3b)
        st3 = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_A": "char_dafeiyu", "Slot_B": "char_genshin_kong"},
            topic="前缀精准过滤旁观者干声",
            max_shots=1,
        )
        rid3 = self._track_run(st3)
        st3 = orchestrator.patch_run_stage(
            rid3,
            "script",
            {"items": [{"shot_id": "shot_01", "new_dialogue": "空：这镜只有我一个人开口说话！", "motion_prompt": "空独白"}]},
        )
        sh3_0 = st3["video_shots"][0]
        self.assertTrue(sh3_0["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual(sh3_0["ref_audios"], [], "Silent bystander char_dafeiyu dry audio leaked into solo voiceless line!")
        self.assertIn("原生配音说话人（空）", sh3_0["prompt"])

        # 6) blended_plan: bp_huaqiang_maigua NPC stylize+rename (A6d) & free_create auto-audio (B5b) & qc_repair remove_refs kit (A5b)
        st4 = orchestrator.init_run_plan(
            segments=[
                {"blueprint_id": "bp_huaqiang_maigua", "variant_id": "shell_rewrite_prop", "slots": {"Slot_Buyer": "char_dafeiyu", "Slot_Core_Prop": "量子瓜"}, "topic": "买量子瓜"},
                {"blueprint_id": "free_create", "slots": {"Slot_Lead": "char_genshin_kong"}, "topic": "无干声彩蛋", "max_shots": 1},
            ]
        )
        rid4 = self._track_run(st4)
        st4 = orchestrator.patch_run_stage(
            rid4,
            "world_adapt",
            {
                "target_style_name": "水彩风",
                "target_style_desc": "水彩风",
                "stylize_characters": True,
                "keep_original_scene": True,
                "character_names": {"CH_NPC_01": "水彩瓜贩"},
            },
        )
        s7_bl = next(s for s in st4["video_shots"] if s["shot_id"].endswith("shot_07"))
        s_free_bl = next(s for s in st4["video_shots"] if s["shot_id"].startswith("seg2_"))
        aud7_bl = next((a for a in s7_bl["ref_audios"] if a.get("asset_code") == "AUD_NPC_SELLER"), None)
        self.assertIsNotNone(aud7_bl)
        self.assertEqual(aud7_bl["canonical_name"], "水彩瓜贩")

        st4 = orchestrator.patch_run_stage(
            rid4,
            "script",
            {
                "items": [
                    {"shot_id": s7_bl["shot_id"], "speakers": ["水彩瓜贩"], "new_dialogue": "保熟！"},
                    {"shot_id": s_free_bl["shot_id"], "speakers": ["空"], "new_dialogue": "彩蛋来啦！"},
                ]
            },
        )
        s7_bl_after = next(s for s in st4["video_shots"] if s["shot_id"] == s7_bl["shot_id"])
        s_free_after = next(s for s in st4["video_shots"] if s["shot_id"] == s_free_bl["shot_id"])
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in s7_bl_after["ref_audios"]))
        self.assertTrue(s_free_after["shot_spec"]["audio_enabled"])
        self.assertTrue(s_free_after["adapter_routes"]["primary"]["params"]["sound"])

        # qc_repair remove_refs supports kit:CH_NPC_01 and preserves AUD_NPC_SELLER (A5b)
        st4 = orchestrator.patch_run_stage(rid4, "remove_ref_image", {"ref_id": "design_style_CH_NPC_01"})
        st4 = orchestrator.patch_run_stage(
            rid4, "qc_repair", {"shot_id": s7_bl["shot_id"], "issue": "去掉原NPC图", "remove_refs": ["kit:CH_NPC_01"]}
        )
        s7_qc = next(s for s in st4["video_shots"] if s["shot_id"] == s7_bl["shot_id"])
        self.assertFalse(any(r.get("asset_code") == "CH_NPC_01" for r in s7_qc["ref_images"]))
        self.assertTrue(any(a.get("asset_code") == "AUD_NPC_SELLER" for a in s7_qc["ref_audios"]))

        # 7) qc_repair on silent free_create auto-enables audio cleanly & video_read QC checks speech (B5c + QC fix)
        st5 = orchestrator.init_run_plan(
            blueprint_id="free_create",
            slot_args={"Slot_Lead": "char_genshin_kong"},
            topic="qc_repair补开口与质检",
            enable_audio=False,
            max_shots=1,
        )
        rid5 = self._track_run(st5)
        st5 = orchestrator.patch_run_stage(
            rid5,
            "qc_repair",
            {"shot_id": "shot_01", "issue": "补上开口台词", "speakers": ["空"], "dialogue": "你好提瓦特！"},
        )
        sh5 = st5["video_shots"][0]
        self.assertTrue(sh5["shot_spec"]["audio_enabled"])
        self.assertTrue(sh5["adapter_routes"]["primary"]["params"]["sound"])
        mp4_5 = orchestrator.run_dir_of(rid5) / "generated" / "shot_01.mp4"
        mp4_5.parent.mkdir(parents=True, exist_ok=True)
        _make_sample_mp4(mp4_5)
        st5 = orchestrator.load_run_state(rid5)
        st5["video_shots"][0]["generated_local_path"] = str(mp4_5)
        st5["video_shots"][0]["status"] = "completed"
        orchestrator.save_run_state(st5)
        _, vr_ctx = video_read._resolve_video_target(rid5, "shot_01")
        self.assertTrue(vr_ctx["expect_audio"])
        self.assertTrue(vr_ctx["expect_speech"])
        self.assertIn("你好提瓦特", vr_ctx["expected_dialogue"])


if __name__ == "__main__":
    unittest.main()
