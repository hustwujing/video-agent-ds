"""Tests for ✦0 sandboxed custom editing script capability (core/edit_script.py & edit_kit)."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

import core.edit_script as edit_script_mod
from core.edit_script import SCRATCH_EDITS_ROOT, build_edit_context, run_edit_script
from core.orchestrator import build_ui_view, init_run_plan, load_run_state, patch_run_stage, run_dir_of, save_run_state
from core.video_read import read_video


class TestStandaloneEditKitContract(unittest.TestCase):
    def test_progress_signatures_and_authorized_input_resolution(self) -> None:
        spec=importlib.util.spec_from_file_location('sandbox_edit_kit_contract',EXP_ROOT/'core/sandbox_kit/edit_kit.py')
        kit=importlib.util.module_from_spec(spec);spec.loader.exec_module(kit)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);source=root/'unrelated-source.mp4';source.write_bytes(b'fixture')
            context=root/'context.json';context.write_text(json.dumps({'inputs':[{'local_path':str(source),'roles':['primary'],'path':'media/unrelated-source.mp4'}]}))
            output=io.StringIO()
            with mock.patch.dict(os.environ,{'EDIT_CONTEXT_JSON':str(context)}),redirect_stderr(output):
                kit.progress(0.2,'fraction form')
                kit.progress('keyword form',phase='rendering',percent=55)
                self.assertEqual(kit.require_input(role='primary'),source)
                self.assertEqual(kit.require_input(suffix='unrelated-source.mp4'),source)
            lines=[json.loads(line.removeprefix('[PROGRESS] ')) for line in output.getvalue().splitlines()]
            self.assertEqual(lines[0]['percent'],20);self.assertEqual(lines[0]['message'],'fraction form')
            self.assertEqual(lines[1]['percent'],55);self.assertEqual(lines[1]['phase'],'rendering')


class TestEditScriptSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self._created_runs: list[str] = []
        self._scratch_dirs: list[Path] = []
        plan = init_run_plan(
            blueprint_id="bp_trouble_maker",
            slot_args={"role_a": "char_doubao", "role_b": "char_naiwa"},
            max_shots=2,
            resolution="480p",
        )
        self.run_id = plan["run_id"]
        self._created_runs.append(self.run_id)

    def tearDown(self) -> None:
        for rid in self._created_runs:
            shutil.rmtree(run_dir_of(rid), ignore_errors=True)
        for sd in self._scratch_dirs:
            shutil.rmtree(sd, ignore_errors=True)

    def test_inspect_edit_context_and_capabilities(self) -> None:
        ctx = build_edit_context(self.run_id)
        self.assertEqual(ctx["run_id"], self.run_id)
        self.assertEqual(ctx["mode"], "run")
        self.assertGreaterEqual(len(ctx["active_shots"]), 1)
        first = ctx["active_shots"][0]
        self.assertTrue(first["preferred_video"] and Path(first["preferred_video"]).exists())
        self.assertGreater(first["actual_duration_sec"], 0.2)
        self.assertTrue(ctx["bgm_path"] and Path(ctx["bgm_path"]).exists())
        caps = ctx["capabilities"]
        self.assertTrue(caps["has_zoompan"])
        self.assertTrue(caps["has_xfade"])
        self.assertTrue(caps["has_overlay"])
        self.assertTrue(caps["edit_kit_available"])

        scratch_ctx = build_edit_context(None)
        self.assertIsNone(scratch_ctx["run_id"])
        self.assertEqual(scratch_ctx["mode"], "scratch_uploads")
        self.assertIsInstance(scratch_ctx["uploads"], list)

    def test_run_python_edit_script_post_output_with_zoom_text_and_bgm(self) -> None:
        code = r'''
import edit_kit

ctx = edit_kit.load_context()
shot = ctx["active_shots"][0]
src = shot["preferred_video"]
bgm = ctx["bgm_path"]
out = edit_kit.output_path()
work = edit_kit.work_dir()

edit_kit.progress("正在应用动态推拉运镜与字幕叠加…")
zoomed = work / "zoomed.mp4"
edit_kit.run_ffmpeg([
    "-i", src,
    "-t", "1.4",
    "-vf", "fps=24,scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,zoompan=z='min(1.15,1+0.15*on/34)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=640x360:fps=24,format=yuv420p",
    "-an",
    "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
    str(zoomed),
])

video_in = zoomed
if ctx["capabilities"].get("render_text_bin"):
    title_png = edit_kit.render_text_png(
        work / "title.png",
        640,
        360,
        "动态推拉精剪测试",
        font_size=32,
        primary_hex="#FFE600",
        y_position="top",
        box_bg_hex="#111111",
    )
    overlaid = work / "overlaid.mp4"
    edit_kit.run_ffmpeg([
        "-i", str(zoomed),
        "-i", str(title_png),
        "-filter_complex", "[0:v][1:v]overlay=0:0:enable='between(t,0.1,1.3)'[v]",
        "-map", "[v]",
        "-an",
        "-c:v", "libx264", "-crf", "23", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        str(overlaid),
    ])
    video_in = overlaid

edit_kit.run_ffmpeg([
    "-i", str(video_in),
    "-i", bgm,
    "-map", "0:v:0", "-map", "1:a:0",
    "-t", "1.4",
    "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
    "-movflags", "+faststart",
    str(out),
])
print("probe_out:", edit_kit.probe(out)["duration_sec"])
'''
        res = run_edit_script(
            code,
            language="python",
            run_id=self.run_id,
            title="推拉卡点精剪测试",
            output_target="post_output",
        )
        self.assertTrue(res["ok"], msg=f"Script failed: {res}")
        self.assertEqual(res["media_kind"], "video")
        self.assertEqual(res["width"], 640)
        self.assertEqual(res["height"], 360)
        self.assertGreaterEqual(res["duration_sec"], 1.1)
        self.assertTrue(res["has_audio"])
        self.assertTrue(Path(res["output_video"]).exists())
        self.assertTrue(res["contact_sheet"] and Path(res["contact_sheet"]).exists())
        self.assertTrue(Path(res["script_path"]).exists())
        self.assertTrue(Path(res["log_path"]).exists())
        self.assertTrue(res["registration"]["registered"])
        self.assertEqual(res["registration"]["target"], "post_output")

        # Verify run_state keeps phase intact (PLAN -> still PLAN) and registers post_outputs
        st = load_run_state(self.run_id)
        self.assertEqual(st["phase"], "PLAN")
        self.assertEqual(len(st["post_outputs"]), 1)
        self.assertEqual(st["post_outputs"][0]["source_type"], "custom_script")
        self.assertEqual(st["post_outputs"][0]["preset_name"], "推拉卡点精剪测试")

        # Verify build_ui_view exposes the output in delivery artifacts
        view = build_ui_view(st)
        out_arts = [a for a in view["artifacts"] if a["folder"] == "outputs"]
        self.assertEqual(len(out_arts), 1)
        self.assertIn("推拉卡点精剪测试", out_arts[0]["label"])

        # Verify video_read(source="post_output") seamlessly inspects custom script output
        vr = read_video(source="post_output", run_id=self.run_id, mode="qc_audit", offline_fallback=True)
        self.assertEqual(vr["target_kind"], "post_output")
        self.assertEqual(vr["tech_checks"]["width"], 640)
        self.assertTrue(vr["tech_checks"]["has_audio"])

    def test_run_edit_script_shot_take_archiving_and_revert(self) -> None:
        st = load_run_state(self.run_id)
        shot0 = st["video_shots"][0]
        sid = shot0["shot_id"]
        # Seed a legacy v1 generated clip (without takes array) to verify non-destructive migration
        gen_dir = run_dir_of(self.run_id) / "generated"
        gen_dir.mkdir(parents=True, exist_ok=True)
        v1_path = gen_dir / f"{sid}_legacy_v1.mp4"
        shutil.copy2(shot0["source_clip_local"], v1_path)
        shot0["generated_local_path"] = str(v1_path.resolve())
        shot0["status"] = "completed"
        shot0["model_used"] = "sed2-5"
        save_run_state(st)

        code = r'''
import edit_kit
ctx = edit_kit.load_context()
shot = ctx["shots"][0]
edit_kit.run_ffmpeg([
    "-i", shot["preferred_video"],
    "-t", "1.0",
    "-vf", "eq=contrast=1.1:saturation=1.15,scale=640:360,format=yuv420p",
    "-an",
    "-c:v", "libx264", "-crf", "23", "-preset", "veryfast", "-movflags", "+faststart",
    str(edit_kit.output_path()),
])
'''
        res = run_edit_script(
            code,
            language="python",
            run_id=self.run_id,
            title="调色精修版",
            output_target="shot_take",
            target_shot_id=sid,
        )
        self.assertTrue(res["ok"], msg=f"shot_take failed: {res}")
        self.assertEqual(res["registration"]["target"], "shot_take")
        self.assertEqual(res["registration"]["version"], 2)

        st_after = load_run_state(self.run_id)
        sh_after = next(s for s in st_after["video_shots"] if s["shot_id"] == sid)
        self.assertEqual(len(sh_after["takes"]), 2)
        self.assertEqual(sh_after["active_take_index"], 1)
        self.assertEqual(sh_after["takes"][0]["local_path"], str(v1_path.resolve()))
        self.assertEqual(sh_after["takes"][1]["model"], "custom_script")
        self.assertEqual(sh_after["generated_local_path"], res["output_video"])

        # Revert to take v1 cleanly via select_take
        patch_run_stage(self.run_id, "select_take", {"shot_id": sid, "version": 1})
        st_rev = load_run_state(self.run_id)
        sh_rev = next(s for s in st_rev["video_shots"] if s["shot_id"] == sid)
        self.assertEqual(sh_rev["active_take_index"], 0)
        self.assertEqual(sh_rev["generated_local_path"], str(v1_path.resolve()))

    def test_run_bash_script_in_scratch_mode(self) -> None:
        bash_code = r'''
ffmpeg -y -hide_banner -f lavfi -i testsrc2=size=320x180:rate=24:duration=1.0 \
  -f lavfi -i sine=frequency=440:duration=1.0 \
  -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest -movflags +faststart "$OUTPUT_PATH"
'''
        res = run_edit_script(
            bash_code,
            language="bash",
            run_id=None,
            title="独立 Bash 剪辑测试",
            output_target="post_output",
        )
        self._scratch_dirs.append(SCRATCH_EDITS_ROOT / res["script_id"])
        self.assertTrue(res["ok"], msg=f"bash scratch failed: {res}")
        self.assertEqual(res["width"], 320)
        self.assertEqual(res["height"], 180)
        self.assertTrue(Path(res["output_video"]).exists())
        self.assertFalse(res["registration"]["registered"])

    def test_minimal_destructive_guard_and_env_injection(self) -> None:
        for lang, bad_code in [
            ("bash", "rm -rf /"),
            ("bash", "dd if=/dev/zero of=/dev/disk0"),
            ("bash", "shutdown -h now"),
        ]:
            with self.assertRaises(PermissionError, msg=f"Should have blocked destructive cmd: {bad_code}"):
                run_edit_script(bad_code, language=lang, run_id=self.run_id)

        # Verify injected editing env vars are present and edit_kit works cleanly
        env_check_code = r'''
import os, edit_kit
assert os.environ.get("EDIT_CONTEXT_JSON"), "EDIT_CONTEXT_JSON missing"
assert os.environ.get("OUTPUT_PATH"), "OUTPUT_PATH missing"
assert os.environ.get("WORK_DIR"), "WORK_DIR missing"
edit_kit.run_ffmpeg([
    "-f", "lavfi", "-i", "color=c=black:s=160x90:d=0.6",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(edit_kit.output_path()),
])
'''
        res = run_edit_script(
            env_check_code,
            language="python",
            run_id=self.run_id,
            output_target="artifact",
            title="运行环境自检",
        )
        self.assertTrue(res["ok"], msg=f"Env injection test failed: {res}")

    def test_runtime_failure_missing_output_and_timeout(self) -> None:
        # 1. Non-zero exit code returns structured stderr_tail without polluting post_outputs
        bad_run = run_edit_script(
            "import sys; print('boom_stderr', file=sys.stderr); sys.exit(2)",
            language="python",
            run_id=self.run_id,
            output_target="post_output",
        )
        self.assertFalse(bad_run["ok"])
        self.assertEqual(bad_run["exit_code"], 2)
        self.assertIn("boom_stderr", bad_run["stderr_tail"])
        self.assertEqual(len(load_run_state(self.run_id)["post_outputs"]), 0)

        # 2. Exit 0 but forgot to write OUTPUT_PATH
        no_out = run_edit_script(
            "print('forgot output')",
            language="python",
            run_id=self.run_id,
            output_target="post_output",
        )
        self.assertFalse(no_out["ok"])
        self.assertIn("OUTPUT_PATH", no_out["error"])

        # 3. Timeout kills process group cleanly
        with mock.patch.object(edit_script_mod, "MIN_TIMEOUT_SEC", 1):
            t_out = run_edit_script(
                "import time; time.sleep(20)",
                language="python",
                run_id=self.run_id,
                output_target="post_output",
                timeout_sec=1,
            )
        self.assertFalse(t_out["ok"])
        self.assertTrue(t_out["timed_out"])

    def test_cli_and_xiaobai_worker_wiring(self) -> None:
        cli_path = EXP_ROOT / "core" / "cli.py"
        # 1. CLI edit-context
        r_ctx = subprocess.run(
            [sys.executable, str(cli_path), "edit-context", "--run-id", self.run_id],
            cwd=str(EXP_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        p_ctx = json.loads(r_ctx.stdout)
        self.assertTrue(p_ctx["ok"])
        self.assertEqual(p_ctx["data"]["run_id"], self.run_id)

        # 2. CLI edit-script via --code-b64
        tiny_py = (
            "import edit_kit\n"
            "edit_kit.run_ffmpeg(['-f','lavfi','-i','color=c=blue:s=160x90:d=0.5','-c:v','libx264','-pix_fmt','yuv420p',str(edit_kit.output_path())])\n"
        )
        b64 = base64.b64encode(tiny_py.encode("utf-8")).decode("ascii")
        r_run = subprocess.run(
            [
                sys.executable,
                str(cli_path),
                "edit-script",
                "--run-id",
                self.run_id,
                "--code-b64",
                b64,
                "--title",
                "CLI脚本回归",
                "--output-target",
                "artifact",
            ],
            cwd=str(EXP_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        p_run = json.loads(r_run.stdout)
        self.assertTrue(p_run["ok"])
        self.assertTrue(p_run["data"]["ok"])
        self.assertTrue(Path(p_run["data"]["output_path"]).exists())

        # 3. Xiaobai exposes it through DSH and executes it in the remote sandbox.
        repo=EXP_ROOT.parents[1]
        tools=(repo/'dsh-worker'/'tools.py').read_text(encoding='utf-8')
        worker=(repo/'edit-worker'/'main.py').read_text(encoding='utf-8')
        self.assertIn('"run_edit_script"',tools)
        self.assertIn('job["kind"] in {"agent_edit", "edit_script"}',worker)
        self.assertIn('execute_remote=run',(repo/'experiments/video-agent/core/cli.py').read_text())
        director_md = (repo/'dsh-worker'/'director.md').read_text(encoding="utf-8")
        self.assertIn("run_edit_script", director_md)
        self.assertIn("edit_kit", director_md)


if __name__ == "__main__":
    unittest.main()
