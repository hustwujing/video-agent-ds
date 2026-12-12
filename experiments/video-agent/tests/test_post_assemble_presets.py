"""Real FFmpeg end-to-end regression test across ALL 6 editing presets (✦0 credits)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.orchestrator import init_run_plan, patch_run_stage, run_dir_of
from core.post_assemble import post_assemble


class TestPostAssembleAllSixPresets(unittest.TestCase):
    RUN_ID = "reg_presets_feifan"

    def test_v2_chorus_retains_entire_aligned_audio_track(self) -> None:
        templates = Path(os.environ["VIDEO_AGENT_TEMPLATES_ROOT"])
        bp = templates / "blueprints/feifan_zhi_ai"
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            plan = work / "plan.json"
            subprocess.run([sys.executable, str(templates / "scripts/render_prompts.py"),
                            "--blueprint", str(bp), "--slot-b", str(templates / "characters/char_genshin_hutao"),
                            "--variant", "chorus_highlight_6shot", "--out", str(plan)], check=True, capture_output=True)
            shots = json.loads(plan.read_text())["video_shots"]
            results = {s["shot_id"]: {"local_path": str(bp / "clips" / (s["shot_id"] + ".mp4"))} for s in shots}
            inputs = work / "results.json"
            inputs.write_text(json.dumps(results))
            movie = work / "chorus.mp4"
            subprocess.run([sys.executable, str(templates / "scripts/assemble_feifan.py"),
                            "--plan", str(plan), "--results", str(inputs), "--output", str(movie)],
                           check=True, capture_output=True)
            probe = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                             "stream=codec_type,duration", "-of", "json", str(movie)])
            streams = {s["codec_type"]: float(s["duration"]) for s in json.loads(probe)["streams"]}
            self.assertAlmostEqual(streams["audio"], 33.430, places=3)
            self.assertLessEqual(abs(streams["video"] - streams["audio"]), 1 / 24)

    @classmethod
    def setUpClass(cls) -> None:
        shutil.rmtree(run_dir_of(cls.RUN_ID), ignore_errors=True)
        st = init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": "char_genshin_hutao"},
            max_shots=3,
            run_id=cls.RUN_ID,
            hook_title="当胡桃闯进《非凡之爱》高光名场面！",
        )
        # Add realistic Chinese subtitles & timed SFX cues so every preset exercises full pipeline
        third_sid = st["video_shots"][2]["shot_id"]
        patch_run_stage(
            st["run_id"],
            "subtitles",
            {
                "hook_title": "当胡桃闯进《非凡之爱》高光名场面！",
                "subtitles": [
                    {"shot_id": "shot_01", "start_ms": 200, "end_ms": 2800, "text": "绅士鼻尖顶伞耍帅，UNICO 捂嘴轻笑"},
                    {"shot_id": "shot_02", "start_ms": 3200, "end_ms": 6200, "text": "挥伞献花被傲娇弹飞！"},
                    {"shot_id": third_sid, "start_ms": 6800, "end_ms": 13500, "text": "高光名场面：雨伞挡泼水公主抱！"},
                ],
            },
        )
        # Attach one missing SFX (must be skipped cleanly, never sine-wave synthesized) + one real local WAV SFX
        import math
        import struct
        import wave
        from core.orchestrator import load_run_state, save_run_state

        real_sfx = run_dir_of(cls.RUN_ID) / "real_sfx_hit.wav"
        with wave.open(str(real_sfx), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            frames = bytearray()
            for i in range(4000):
                val = int(16000 * math.exp(-i / 1200.0) * math.sin(2 * math.pi * 440.0 * i / 16000.0))
                frames.extend(struct.pack("<h", val))
            wf.writeframes(bytes(frames))

        live = load_run_state(cls.RUN_ID)
        live["post_assembly"]["sfx_cues"] = [
            {"asset_id": "sfx_question", "at_shot_id": "shot_02", "offset_ms": 800, "volume_db": -3.0},
            {"asset_id": "sfx_real_hit", "local_path": str(real_sfx), "at_shot_id": third_sid, "offset_ms": 300, "volume_db": -2.0},
        ]
        save_run_state(live)

    def _assert_preset(self, preset_id: str, expect_size: tuple[int, int]) -> dict:
        rep = post_assemble(
            run_id=self.RUN_ID,
            editing_preset_id=preset_id,
            profile_resolution="480p",
            fallback_to_source_clips=True,
        )
        mp4 = Path(rep["output_video"])
        sheet = Path(rep["contact_sheet"])
        self.assertTrue(mp4.exists() and mp4.stat().st_size > 10_000, f"{preset_id} MP4 missing/too small")
        self.assertTrue(sheet.exists() and sheet.stat().st_size > 2_000, f"{preset_id} contact sheet missing")
        self.assertTrue(Path(rep["ass_file"]).exists())
        self.assertEqual((rep["width"], rep["height"]), expect_size, f"{preset_id} size mismatch")
        self.assertGreater(rep["final_duration_sec"], 5.0)
        return rep

    def test_01_mv_beat_sync(self) -> None:
        rep = self._assert_preset("edit_mv_beat_sync", (854, 480))
        self.assertTrue(rep["has_audio"])

    def test_02_kichiku_punch_with_flash_ducking_and_subtitles(self) -> None:
        rep = self._assert_preset("edit_kichiku_punch", (854, 480))
        self.assertTrue(rep["has_audio"])
        self.assertEqual([c["asset_id"] for c in rep["sfx_cues_applied"]], ["sfx_real_hit"])
        self.assertTrue(any(c["asset_id"] == "sfx_question" for c in rep.get("sfx_cues_skipped", [])))

    def test_03_comic_drama_landscape_ducking(self) -> None:
        rep = self._assert_preset("edit_comic_drama_landscape", (854, 480))
        self.assertTrue(rep["has_audio"])

    def test_04_douyin_vertical_hook_frame_9_16(self) -> None:
        rep = self._assert_preset("edit_douyin_hook_frame", (540, 960))
        self.assertEqual(rep["wrapper_mode"], "16:9_centered_in_9:16")
        self.assertTrue(rep["has_audio"])
        self.assertIn('douyin_hook_banner',rep['burned_overlays'])
        self.assertTrue(any(item=='libass' or item.startswith('png_subtitles(') for item in rep['burned_overlays']))

    def test_05_suspense_cctv_fx(self) -> None:
        rep = self._assert_preset("edit_suspense_cctv", (854, 480))
        self.assertTrue(rep["has_audio"])

    def test_06_clean_draft_fast_and_skip_reflow(self) -> None:
        # Also verify skipping one shot reflows cleanly without breaking assembly
        patch_run_stage(self.RUN_ID, "shot_states", {"updates": {"shot_02": "skip"}})
        rep = self._assert_preset("edit_clean_draft_fast", (854, 480))
        self.assertEqual(len(rep["shots"]), 2)
        # Restore shot_02 so GUI preview stays complete
        patch_run_stage(self.RUN_ID, "shot_states", {"updates": {"shot_02": "generate"}})


if __name__ == "__main__":
    unittest.main()
