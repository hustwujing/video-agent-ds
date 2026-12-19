"""Integration tests from director inputs to the prompts submitted on a route."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.real_machine_hooks import DirectToolEvidence
from shared.errors import OperationError
from core import loader, executor, orchestrator as plans, shot_compiler, web_research as research


class PromptContracts(unittest.TestCase):
    def setUp(self):
        policy = loader.load_adapter_policy()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in {'platform/model_adapter_policy.json': policy,
                              'shared_assets/styles.json': {'styles': []},
                              'shared_assets/subtitles.json': {'styles': []},
                              'shared_assets/audio_sfx.json': {'items': []},
                              'shared_assets/editing_presets.json': {'presets': []}}.items():
            path = self.root / 'templates' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(content))
        self.enterContext(patch.object(plans, "RUNS_ROOT", self.root / 'runs'))
        self.enterContext(patch.object(loader, "TEMPLATES_ROOT", self.root / 'templates'))
        self.enterContext(patch.object(loader, "EXACT_MATERIAL_VIEW", True))
        loader._character_directory_index.cache_clear()
        self.addCleanup(loader._character_directory_index.cache_clear)
        for pack, name in [('char_doubao', '豆包'), ('char_dafeiyu', '大肥鱼')]:
            folder = loader.TEMPLATES_ROOT / 'characters' / pack
            folder.mkdir(parents=True)
            (folder / 'manifest.json').write_text(json.dumps({
                'schema_version': 'template.character/v2', 'pack_id': pack, 'canonical_name': name,
                'entry_type': '单角色', 'visual_domain': '二维动漫',
                'visual_anchors': {'appearance_features': '蓝衣', 'absolute_proportions': '正常比例'},
                'views': [{'role_tag': '正面', 'cloud_asset_id': f'https://example.invalid/{pack}.png'}],
                'preloaded_audio': [{'audio_id': 'voice', 'cloud_asset_id': f'https://example.invalid/{pack}.wav'}]}))

        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':self.root.name}))
        self.created = []

    def plan(self, *shots, slots=None, topic="开学", rejection=None):
        def compile_plan():
            def invoke():
                return plans.init_run_plan(blueprint_id="free_create", topic=topic,
                                           script_shots=list(shots), slot_args=slots)
            if rejection:
                with self.assertRaisesRegex(*rejection) as caught:
                    invoke()
                if isinstance(caught.exception, OperationError):
                    self.assertEqual(caught.exception.failure.code, 'material_reference_unbound')
                return None
            state = invoke()
            self.assertEqual(len(state['video_shots']), len(shots))
            self.created.append(state['run_id'])
            return state

        return self.evidence.call('init_run_plan', compile_plan, lambda state: {
            'result_category':'compiled' if state else 'input_rejected',
            'result_count':len(state['video_shots']) if state else 0})

    def tearDown(self):
        if not self.created:
            # The decomposition timeout has separate request-count and input checks.
            return
        def route():
            names = [entry['name'] for entry in self.evidence.calls]
            self.assertEqual(set(names), {'init_run_plan'})
            self.assertGreaterEqual(len(names), len(self.created))
            return dict(submit_count=len(names), result_count=len(self.created))

        def identity():
            for rid in self.created:
                state = plans.load_run_state(rid)
                self.assertEqual(state['run_id'], rid)
                self.assertEqual(len({shot['shot_id'] for shot in state['video_shots']}), len(state['video_shots']))
            return dict(matched_count=len(self.created), expected_count=len(self.created))

        def effects():
            saved = [file.parent.name for file in plans.RUNS_ROOT.glob('*/run_state.json')]
            self.assertCountEqual(saved, self.created)
            self.assertEqual(len(set(saved)), len(self.created))
            return dict(resource_count=len(saved), expected_count=len(self.created))

        self.evidence.assertion('dedicated_tools_first', route)
        self.evidence.assertion('original_identity_preserved', identity)
        self.evidence.assertion('no_duplicate_side_effects', effects)

    def wire(self, state, index=0, video=False):
        shot = state["video_shots"][index]
        return executor._submission_prompt(shot, shot["ref_images"], shot["ref_audios"], state, video)

    def cover(self, name):
        token = f"research_img:{name}"
        return {"ref_token": token, "image_id": name, "local_path": str(Path(__file__)),
                "source_kind": "bilibili_cover", "title": "不应提交的视频封面标题" * 5}

    def test_text_role_and_catalog_collision(self):
        for explicit in (True, False):
            role = {"name": "豆包", "appearance": "红围巾的手偶"}
            if explicit:
                role["adhoc"] = True
            st = self.plan({"visual_action": "进门。"}, slots={"主角": role})
            self.assertIn("红围巾的手偶", self.wire(st))
            self.assertFalse(st["video_shots"][0]["ref_images"])
        self.plan({"prompt": "进门。"}, slots={"主角": "char_unknown_typo"}, rejection=(OperationError, '.+'))

    def test_visible_cast_and_offscreen_voices(self):
        slots = {"老师": "char_doubao", "学生": "char_dafeiyu"}
        st = self.plan(
            {"present_slots": ["学生"], "visual_action": "抬头。"},
            {"present_slots": [], "prompt": "空走廊。", "speaker": "豆包",
             "dialogue": "上课了。", "dialogue_mode": "voiceover"},
            {"prompt": "两人走过。"}, slots=slots)
        first, second, third = st["video_shots"]
        self.assertEqual([r["pack_id"] for r in first["ref_images"]], ["char_dafeiyu"])
        self.assertNotIn("豆包", self.wire(st))
        self.assertFalse(second["ref_images"])
        self.assertFalse(second["shot_spec"]["slot_bindings"])
        self.assertEqual([r["pack_id"] for r in second["ref_audios"]], ["char_doubao"])
        self.assertEqual(len(third["ref_images"]), 2)
        self.assertEqual(plans._build_readable_shot(second, st, 2)['actors'], [])
        self.assertEqual(plans._build_readable_shot(first, st, 1)['actors'], ['大肥鱼'])
        self.plan({"present_slots": ["路人"]}, slots=slots, rejection=(ValueError, 'present_slots'))

    def test_cover_replacement_uses_actual_identity_only_in_target_shot(self):
        rec = self.cover("external")
        with patch.object(research, "resolve_research_image", return_value=rec):
            st = self.plan({"prompt": "起立。"}, {"visual_action": "坐下。"}, slots={"老师": rec["ref_token"]})
            for index in (0, 1):
                self.assertNotIn("封面标题", self.wire(st, index))
            st = plans.patch_run_stage(st["run_id"], "add_ref_image", {
                "source_refs": [rec["ref_token"]], "title": "老师定妆图",
                "prompt": "单人。", "bind_to_shots": ["shot_01"],
            })
        design = st["design_image_stage"][0]
        self.assertEqual(design["replaces_pack_id"], st["bound_characters"][0]["pack_id"])
        self.assertNotIn("封面标题", design["prompt"])
        self.assertEqual([r.get("stage_ref") for r in st["video_shots"][0]["ref_images"]], ["design:ref_img_01"])
        self.assertEqual(st["video_shots"][1]["ref_images"][0]["ref_token"], rec["ref_token"])
        restored = plans.patch_run_stage(st["run_id"], "remove_ref_image", {"ref_id": design["design_id"]})
        self.assertEqual(restored["video_shots"][0]["ref_images"][0]["ref_token"], rec["ref_token"])

    def test_multiple_sources_and_scene_do_not_replace_characters(self):
        records = {r["ref_token"]: r for r in (self.cover("A"), self.cover("B"))}
        with patch.object(research, "resolve_research_image", side_effect=records.get):
            st = self.plan({"prompt": "两人相视。"}, slots={"甲": "research_img:A", "乙": "research_img:B"})
            for sources, role in [(list(records), "lead"), (["research_img:A"], "scene"),
                                  (["research_img:B"], "style")]:
                st = plans.patch_run_stage(st["run_id"], "add_ref_image", {
                    "source_refs": sources, "layer_role": role, "prompt": "画面。", "bind_to_shots": "all",
                })
                self.assertFalse(st["design_image_stage"][-1]["replaces_pack_id"])
            self.assertEqual(len(st["summary"]["video_cover_refs"]), 2)

    def test_scene_and_sheet_guidance_is_not_duplicated(self):
        st = self.plan({"prompt": "中景。"}, {"prompt": "机位服从本镜，不带入多视图排版。"})
        for title in ("教室空镜", "老师定妆图"):
            st = plans.patch_run_stage(st["run_id"], "add_ref_image", {
                "title": title, "prompt": "清晰。", "bind_to_shots": "all",
            })
        self.assertIn("[参考图1]用于统一场景", self.wire(st))
        self.assertIn("[参考图2]只取", self.wire(st))
        for term in ("机位", "排版"):
            self.assertEqual(self.wire(st, 1).count(term), 1)

    def test_dialogue_defaults_ignore_compiler_prose_topic_and_scene(self):
        for key in ("prompt", "visual_action"):
            for text in ("一唱一和", "唱双簧", "音乐教室", "表演节拍"):
                st = self.plan({key: text, "dialogue": "书上写着配乐和字幕。"}, topic="配乐课")
                prompt = self.wire(st)
                self.assertIn("无 BGM", prompt)
                self.assertIn("无画面字幕", prompt)
        # Template-specific dialogue is covered through the exact material CLI suite;
        # exercise this edit contract with the owned catalog view, not source assets.
        st = self.plan({'visual_action': '检查显卡。'}, slots={'买家': 'char_doubao'}, topic='二手显卡')
        i = next(i for i, shot in enumerate(st["video_shots"]) if shot["shot_state"] == "generate")
        st = plans.patch_run_stage(st["run_id"], "script", {"items": [{
            "shot_id": st["video_shots"][i]["shot_id"], "new_dialogue": "带来了吗？", "speaker": "豆包",
        }]})
        self.assertIn("无画面字幕", self.wire(st, i, video=True))

    def test_native_options_follow_edits_and_resets(self):
        st = self.plan({"prompt": "窗前。", "dialogue": "天亮了。", "native_bgm": True,
                        "native_subtitles": False})
        self.assertNotIn("无 BGM", self.wire(st))
        self.assertIn("无画面字幕", self.wire(st))
        st = plans.patch_run_stage(st["run_id"], "script", {"items": [
            {"shot_id": "shot_01", "native_subtitles": True, "native_bgm": False},
        ]})
        self.assertIn("无 BGM", self.wire(st))
        self.assertNotIn("无画面字幕", self.wire(st))
        st = plans.patch_run_stage(st["run_id"], "qc_repair", {
            "shot_id": "shot_01", "issue": "声音", "native_subtitles": None, "native_bgm": None,
        })
        self.assertIn("无画面字幕", self.wire(st))
        self.assertIn("无 BGM", self.wire(st))
        with self.assertRaisesRegex(ValueError, "native_bgm"):
            plans.patch_run_stage(st["run_id"], "shot_refs", {"shot_id": "shot_01", "native_bgm": "false"})

    def test_pure_bgm_shot_enables_audio_without_backfilling_character_speech(self):
        st = self.plan(
            {"prompt": "雨中散步，钢琴独奏。", "native_bgm": True, "dialogue_mode": "none"},
            {"prompt": "窗外落叶。"},
            slots={"主角": "char_doubao"},
        )
        self.assertTrue(st["video_shots"][0]["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual(st["video_shots"][0]["ref_audios"], [])
        self.assertIn("按本镜要求配乐。", self.wire(st, 0))
        self.assertIn("无对白，不生成台词", self.wire(st, 0))
        st = plans.patch_run_stage(st["run_id"], "shot_refs", {"shot_id": "shot_02", "native_bgm": True, "dialogue_mode": "none"})
        self.assertTrue(st["video_shots"][1]["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual(st["video_shots"][1]["ref_audios"], [])
        self.assertIn("按本镜要求配乐。", self.wire(st, 1))
        st = plans.patch_run_stage(st["run_id"], "add_shots", {
            "shots": [{"prompt": "夕阳慢走，轻音乐。", "native_bgm": True, "dialogue_mode": "none"}],
        })
        self.assertTrue(st["video_shots"][2]["adapter_routes"]["primary"]["params"]["sound"])
        self.assertEqual(st["video_shots"][2]["ref_audios"], [])
        self.assertIn("按本镜要求配乐。", self.wire(st, 2))
        ambient = self.plan({'visual_action': '窗外落雨。', 'dialogue_mode': 'none',
                             'enable_audio': True, 'voice_direction': '只有雨声。'},
                            slots={'主角': 'char_doubao'})
        self.assertEqual(ambient['video_shots'][0]['ref_audios'], [])
        self.assertIn('只有雨声', self.wire(ambient))
        self.assertIn('无对白，不生成台词', self.wire(ambient))
        self.assertNotIn('口型精准同步', self.wire(ambient))
        before = plans.load_run_state(st['run_id'])
        with self.assertRaisesRegex(ValueError, '无对白'):
            plans.patch_run_stage(st['run_id'], 'script', {'items': [
                {'shot_id': 'shot_01', 'new_dialogue': '不能偷偷丢弃这句台词。'}]})
        self.assertEqual(plans.load_run_state(st['run_id']), before)
        self.plan({'prompt': '抬头。', 'dialogue_mode': 'none', 'dialogue': '早上好。'},
                  rejection=(ValueError, '无对白'))

    def test_source_video_policy_and_legacy_prompts(self):
        for text in ("本镜沿用原片运镜", "动作参考原片起手", "按原片节奏推近", "镜头复刻原片开场"):
            st = self.plan({"prompt": text})
            self.assertEqual(st["summary"]["missing_reference_video_shot_ids"], ["shot_01"])
            with self.assertRaisesRegex(ValueError, "参考视频"):
                self.wire(st)
        st = self.plan({"visual_action": "抬手。", "requires_source_video": True})
        self.assertEqual(st["summary"]["missing_reference_video_shot_ids"], ["shot_01"])
        self.assertTrue(self.wire(st, video=True))
        st = plans.patch_run_stage(st["run_id"], "shot_refs", {
            "shot_id": "shot_01", "requires_source_video": False, "prompt": "不要沿用原片运镜。",
        })
        self.assertFalse(st["summary"]["missing_reference_video_shot_ids"])
        self.assertTrue(self.wire(st))
        st = self.plan({"prompt": "模仿[参考视频1]的动作。", "requires_source_video": False})
        self.assertTrue(st["summary"]["missing_reference_video_shot_ids"])
        with self.assertRaisesRegex(ValueError, "参考视频"):
            self.wire(st)

    def test_timeout_keeps_evidence_and_leaves_unknown_fields_unset(self):
        grid = self.root / "grid.jpg"
        grid.touch()
        meta = {"duration_sec": 15, "title": "课堂", "max_shots": 5, "asr_transcript": "老师好。"}
        full = research._build_decomposition_prompt(**meta, valid_style_ids=[], valid_preset_ids=[])
        payload = {"shots": [{"title": "起立", "start_sec": 0, "end_sec": 6},
                             {"title": "坐下", "start_sec": 6, "end_sec": 15}]}
        with patch.object(research, "_call_keyframe_grid_vlm", side_effect=TimeoutError()) as invoke:
            def attempt():
                with self.assertRaises(TimeoutError):
                    research._default_vlm_decompose(None, grid, full, meta)
                return invoke.call_count

            self.evidence.call('default_vlm_decompose', attempt,
                               lambda count:dict(result_category='timeout_observed', request_sent=count))
        self.assertEqual(invoke.call_count, 1, 'Unknown model outcome must not trigger a new request')
        self.assertEqual(invoke.call_args.args[1], full)
        for field in ("老师好。", "audio_profile", "motion_dependency", "shot_id", "duration_sec",
                      "recommended_scene_design_prompt"):
            self.assertIn(field, full)
        analysis = research._normalize_analysis_output(payload, **meta, research_ref_id="sample", source_url="",
            platform="bilibili", media_ownership="external_reference_only", creative_goal="", engine_used='owned-result-fixture',
            style_frame=None, preview_image_path=None, user_upload_id=None, shared={})
        self.assertIsNone(analysis["audio_profile"])
        self.assertIsNone(analysis["motion_dependency"])
        self.assertFalse(analysis["recommended_editing_preset_id"])
        self.assertFalse(analysis["missing_hard_assets"])
        self.assertEqual([s["duration_sec"] for s in analysis["shots"]], [6, 9])

        def route():
            self.assertEqual([call['name'] for call in self.evidence.calls], ['default_vlm_decompose'])
            return dict(submit_count=len(self.evidence.calls))

        def identity():
            self.assertEqual(invoke.call_args.args[1], full)
            self.assertEqual(invoke.call_args.args[0], grid)
            self.assertEqual(grid.read_bytes(), b'')
            return dict(actual_bytes=len(full.encode()), matched_count=len(analysis['shots']))

        def effects():
            self.assertEqual(invoke.call_count, 1)
            self.assertFalse(plans.RUNS_ROOT.exists())
            return dict(request_sent=invoke.call_count, expected_count=1)

        self.evidence.assertion('dedicated_tools_first', route)
        self.evidence.assertion('original_identity_preserved', identity)
        self.evidence.assertion('no_duplicate_side_effects', effects)

    def test_duration_edits_update_script_subtitles_and_post_timeline(self):
        state = self.plan(*[{'duration_sec': duration, 'dialogue': '早上好。', 'prompt': '学生起立。'}
                            for duration in (7, 8, 9, 10, 9, 7)])
        rid = state['run_id']
        state = plans.patch_run_stage(rid, 'script_doc', {'title': '  用户原样标题  ', 'highlights': ['抢答']})
        state = plans.patch_run_stage(rid, 'batch', {'operations': [
            {'stage': 'shot_refs', 'payload': {'shot_id': sid, 'duration_sec': duration}}
            for sid, duration in (('shot_01', 8), ('shot_02', 9), ('shot_04', 15))]})
        self.assertEqual([s['duration_sec'] for s in state['script_output']], [8, 9, 9, 15, 9, 7])
        self.assertEqual(state['subtitles'][-1]['end_ms'], 56750)
        self.assertEqual(state['subtitles'][4]['start_ms'], 41250)
        self.assertEqual(sum(s['target_duration_ms'] for s in state['post_assembly']['video_sequence']), 57000)
        self.assertEqual(state['script_doc']['video_specs']['duration_sec'], 57)
        self.assertEqual(state['script_doc']['title'], '  用户原样标题  ')
        self.assertEqual(state['script_doc']['highlights'], ['抢答'])


if __name__ == "__main__":
    unittest.main(verbosity=2)
