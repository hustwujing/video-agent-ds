"""Anti-hardcoding, anti-overfitting & core capability contract tests.

This suite deliberately avoids memorized historical test strings (e.g. ``claude娘``,
``临证烧心``, ``净水器评测``, ``那维莱特``) and instead tests general behavioral
invariants using unseen ordinary nouns, unseen dialogues, unseen styles, and strict
input/output contracts across 5 pillars:

  1. Audio & Multi-Speaker Dialogue Binding (Breakpoint 1)
  2. External Character img2img Closure (Breakpoint 2)
  3. LLM Prompt Sovereignty & Clean Repair (Breakpoint 3 + Category 2)
  4. Anti-Overfitting Retrieval/QC & Strict Parameter Validation (Categories 1 & 3)
  5. Post-Assembly Audio Fidelity, Cross-Segment Variants & Config Consistency (Category 4)

Expected on unmodified baseline: contract tests fail cleanly ("red bar"), proving
each test detects a genuine architectural defect rather than passing vacuously.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import (
    catalog,
    edit_script,
    executor,
    loader,
    media_ops,
    orchestrator,
    post_assemble,
    shot_compiler,
    uploads,
    video_read,
    web_research,
)
from shared.errors import OperationError


def _make_png_bytes(width: int = 32, height: int = 32, rgb: tuple[int, int, int] = (72, 130, 210), salt: bytes = b"") -> bytes:
    """Create a valid non-trivial PNG (> 512 bytes when salted) for local image fixtures."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, level=0)) + _chunk(b"IEND", b"")
    return png + salt


def _write_tiny_png(path: Path, rgb: tuple[int, int, int] = (72, 130, 210), salt: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_png_bytes(width=32, height=32, rgb=rgb, salt=salt))
    return path


def _make_tone_wav(path: Path, dur: float = 2.5, freq: int = 330, volume_db: float = -16.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-af", f"volume={volume_db}dB",
            "-ar", "48000", "-ac", "2",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _make_mp4_with_audio(
    path: Path,
    dur: float = 2.0,
    freq: int | None = 300,
    volume_db: float = -16.0,
    color: str = "navy",
    w: int = 320,
    h: int = 180,
) -> Path:
    """Generate a compact local MP4 with either a controlled-level tone or silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if freq is None:
        audio_in = f"anullsrc=r=48000:cl=stereo:d={dur}"
        af = "anull"
    else:
        audio_in = f"sine=frequency={freq}:duration={dur}"
        af = f"volume={volume_db}dB"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:d={dur}:r=24",
            "-f", "lavfi", "-i", audio_in,
            "-af", af,
            "-t", f"{dur:.3f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _measure_audio_lufs(path: Path, ss: float | None = None, duration: float | None = None) -> dict[str, float]:
    """Measure integrated LUFS and max_volume (dB) over an exact audio window via atrim + loudnorm + volumedetect."""
    trim_chain = ""
    if ss is not None and duration is not None:
        trim_chain = f"atrim=start={ss:.3f}:duration={duration:.3f},asetpts=PTS-STARTPTS,"
    elif ss is not None:
        trim_chain = f"atrim=start={ss:.3f},asetpts=PTS-STARTPTS,"
    elif duration is not None:
        trim_chain = f"atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,"

    p_ln = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", f"{trim_chain}loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    m_json = re.search(r"\{[\s\S]*\"input_i\"[\s\S]*\}", p_ln.stderr)
    input_i = -99.0
    if m_json:
        raw_i = json.loads(m_json.group(0)).get("input_i", "-inf")
        try:
            input_i = float(raw_i)
        except (TypeError, ValueError):
            input_i = -99.0

    p_vd = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", f"{trim_chain}volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", p_vd.stderr)
    m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", p_vd.stderr)
    return {
        "input_i": input_i,
        "max_volume": float(m_max.group(1)) if m_max else -91.0,
        "mean_volume": float(m_mean.group(1)) if m_mean else -91.0,
    }


class _BaseContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_dehardcode_"))
        self.runs: list[str] = []
        self.upload_ids: list[str] = []
        self.extra_paths: list[Path] = []

    def tearDown(self) -> None:
        for rid in self.runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)
        for uid in self.upload_ids:
            try:
                uploads.delete_upload(uid)
            except Exception:
                pass
        for ep in self.extra_paths:
            if ep.is_dir():
                shutil.rmtree(ep, ignore_errors=True)
            else:
                ep.unlink(missing_ok=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _track_run(self, state: dict[str, Any]) -> dict[str, Any]:
        self.runs.append(state["run_id"])
        return state

    def _register_upload(self, path: Path, **kwargs: Any) -> dict[str, Any]:
        entry = uploads.register_upload_file(path, **kwargs)
        self.upload_ids.append(entry["upload_id"])
        return entry


# =============================================================================
# Pillar 1: Multi-Speaker Dialogue & ref_audios Alignment (Breakpoint 1)
# =============================================================================


class TestAudioDialogueBindingContracts(_BaseContractTest):
    def test_free_create_binds_only_speaking_characters_audio_per_shot(self) -> None:
        """In a 2-character free_create run, each shot must bind ONLY its active speaker(s)' audio
        at PLAN time (never stuffing silent bystanders' voice tracks into ref_audios or prompt)."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                slot_args={"Slot_A": "char_doubao", "Slot_B": "char_naiwa"},
                topic="深夜便利店偶遇",
                enable_audio=True,
                script_shots=[
                    {
                        "title": "第1镜：豆包独白",
                        "speaker": "豆包",
                        "dialogue": "关东煮最后两串我全包了。",
                        "duration_sec": 5,
                    },
                    {
                        "title": "第2镜：奶蛙独白",
                        "speakers": ["奶蛙"],
                        "dialogue": "等等，萝卜留我一根！",
                        "duration_sec": 5,
                    },
                    {
                        "title": "第3镜：双人接梗",
                        "dialogue_lines": [
                            {"speaker": "豆包", "text": "那你帮我拿饮料。"},
                            {"speaker": "奶蛙", "text": "成交！"},
                        ],
                        "duration_sec": 6,
                    },
                ],
            )
        )
        sh1, sh2, sh3 = st["video_shots"]

        # Shot 1: only 豆包 speaks
        self.assertEqual(sh1.get("speakers"), ["豆包"])
        sh1_aud_packs = [a.get("pack_id") for a in sh1.get("ref_audios", []) if not a.get("inactive_for_shot")]
        self.assertEqual(sh1_aud_packs, ["char_doubao"], f"Silent bystander audio leaked into shot_01: {sh1_aud_packs}")

        # Shot 2: only 奶蛙 speaks -> must bind char_naiwa as [参考音频1], NEVER char_doubao
        self.assertEqual(sh2.get("speakers"), ["奶蛙"])
        sh2_aud_packs = [a.get("pack_id") for a in sh2.get("ref_audios", []) if not a.get("inactive_for_shot")]
        self.assertEqual(sh2_aud_packs, ["char_naiwa"], f"Silent bystander audio leaked into shot_02: {sh2_aud_packs}")
        self.assertNotIn("[参考音频2]", sh2.get("prompt", ""))

        # Shot 3: multi-speaker dialogue_lines -> both speakers recorded and both voices bound
        self.assertEqual(sh3.get("speakers"), ["豆包", "奶蛙"])
        sh3_aud_packs = [a.get("pack_id") for a in sh3.get("ref_audios", []) if not a.get("inactive_for_shot")]
        self.assertEqual(sh3_aud_packs, ["char_doubao", "char_naiwa"])

    def test_script_stage_does_not_bind_silent_bystander_audio(self) -> None:
        """When script stage attaches voice tracks to a multi-character shot with a single speaker,
        only the declared speaker's audio may be bound (not every character in ref_images)."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_huaqiang_maigua",
                variant_id="shell_rewrite_prop",
                slot_args={"Slot_Buyer": "char_doubao", "Slot_Seller": "char_naiwa"},
                topic="深夜借充电宝",
                max_shots=2,
            )
        )
        # Clear ref_audios on shot_01 to exercise the script-stage audio attachment branch directly
        st["video_shots"][0]["ref_audios"] = []
        if isinstance(st["video_shots"][0].get("shot_spec"), dict):
            st["video_shots"][0]["shot_spec"]["audio_enabled"] = False
        orchestrator.save_run_state(st)

        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": st["video_shots"][0]["shot_id"],
                        "speaker": "奶蛙",
                        "new_dialogue": "这充电宝满电吗？",
                        "enable_audio": True,
                    }
                ]
            },
        )
        sh = patched["video_shots"][0]
        active_packs = [a.get("pack_id") for a in sh.get("ref_audios", []) if not a.get("inactive_for_shot")]
        self.assertEqual(
            active_packs,
            ["char_naiwa"],
            f"Silent bystander char_doubao must not be attached when only 奶蛙 speaks: {active_packs}",
        )

    def test_submission_prompt_never_emits_dangling_audio_index_on_custom_prompt(self) -> None:
        """When inactive_for_shot removes audio #1 on a custom-prompt / non-shot_spec shot,
        executor._submission_prompt must either reindex [参考音频2] -> [参考音频1] or raise ValueError;
        it must NEVER emit a prompt referencing [参考音频2] when only 1 audio track is active."""
        img_a = _write_tiny_png(self.tmp / "a.png", (200, 80, 80), salt=b"A" * 600)
        aud_a = _make_tone_wav(self.tmp / "aud_a.wav", dur=2.0, freq=260)
        aud_b = _make_tone_wav(self.tmp / "aud_b.wav", dur=2.0, freq=420)

        shot = {
            "shot_id": "shot_custom_01",
            "custom_prompt_override": True,
            "speakers": ["角色乙"],
            "ref_images": [
                {
                    "pack_id": "char_a",
                    "owner_name": "角色甲",
                    "role_tag": "三视图",
                    "local_path": str(img_a),
                    "uploaded_url": "https://cdn.example/a.png",
                }
            ],
            "ref_audios": [
                {
                    "pack_id": "char_a",
                    "canonical_name": "角色甲",
                    "local_path": str(aud_a),
                    "uploaded_url": "https://cdn.example/a.wav",
                    "desc": "甲干声",
                    "inactive_for_shot": True,
                },
                {
                    "pack_id": "char_b",
                    "canonical_name": "角色乙",
                    "local_path": str(aud_b),
                    "uploaded_url": "https://cdn.example/b.wav",
                    "desc": "乙干声",
                    "inactive_for_shot": False,
                },
            ],
            "prompt": (
                "中景双人对话，[参考图1]（角色甲）静静倾听，"
                "角色乙使用[参考音频2]（角色乙干声）开口说：“方案已经定好了。”"
            ),
        }

        try:
            submitted = executor._submission_prompt(shot, shot["ref_images"], state=None)
        except ValueError:
            # Strict mismatch rejection is an acceptable contract outcome
            return

        # If accepted/reindexed, there is only 1 active audio submitted -> [参考音频2] MUST NOT dangle!
        self.assertNotIn(
            "[参考音频2]",
            submitted,
            f"Dangling [参考音频2] survived submission when only 1 active audio is submitted:\n{submitted}",
        )
        self.assertIn("[参考音频1]", submitted)

    def test_script_dialogue_with_audio_disabled_does_not_force_dub_reshoot(self) -> None:
        """Filling caption/dialogue text on a pure-music MV shot without opting into dubbing
        (or with enable_audio=False) must NOT silently mutate generation_mode or enable_audio."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                slot_args={"Slot_B": "char_doubao"},
                max_shots=2,
            )
        )
        sh_before = st["video_shots"][0]
        orig_mode = sh_before["generation_mode"]
        self.assertFalse((sh_before.get("shot_spec") or {}).get("audio_enabled"))

        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": sh_before["shot_id"],
                        "new_dialogue": "（字幕内心独白）原来这就是命运的玩笑",
                        "enable_audio": False,
                    }
                ]
            },
        )
        sh_after = patched["video_shots"][0]
        self.assertEqual(sh_after["generation_mode"], orig_mode)
        self.assertFalse(
            (sh_after.get("shot_spec") or {}).get("audio_enabled"),
            "Silent MV shot was silently flipped to audio_enabled=True despite enable_audio=False",
        )
        self.assertEqual(sh_after.get("ref_audios", []), [])


# =============================================================================
# Pillar 2: External Character Reference -> img2img Closure (Breakpoint 2)
# =============================================================================


class TestExternalCharacterImg2ImgContracts(_BaseContractTest):
    def test_preview_image_downloader_prioritizes_clean_character_art_over_bili_covers(self) -> None:
        """_download_character_preview_images must prioritize clean character illustration hints
        over Bilibili video cover thumbnails (which typically have heavy title overlays)."""
        cover_png = _make_png_bytes(width=40, height=24, rgb=(240, 210, 40), salt=b"COVER" * 200)
        art_png = _make_png_bytes(width=32, height=48, rgb=(245, 245, 250), salt=b"CLEANART" * 200)

        def fake_fetch(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "wiki-art.example" in url:
                return 200, {"content-type": "image/png"}, art_png, url
            return 200, {"content-type": "image/png"}, cover_png, url

        bili_details = [
            {"title": "【爆笑】新番角色盘点全解析", "pic": "https://i0.hdslb.com/bfs/archive/cover1.png", "url": "https://www.bilibili.com/video/BV1xx411c7mD"},
            {"title": "角色强度榜 TOP10", "pic": "https://i0.hdslb.com/bfs/archive/cover2.png", "url": "https://www.bilibili.com/video/BV1xx411c7mE"},
        ]
        image_url_hints = [
            "https://wiki-art.example/characters/azure_knight_sheet.png",
            "https://wiki-art.example/characters/azure_knight_front.png",
        ]

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            previews = web_research._download_character_preview_images(
                bili_details=bili_details,
                image_url_hints=image_url_hints,
                fetch_fn=fake_fetch,
                max_images=2,
            )

        for p in previews:
            if p.get("local_path"):
                self.extra_paths.append(Path(p["local_path"]))

        self.assertGreaterEqual(len(previews), 1)
        first_url = previews[0].get("image_url") or ""
        self.assertIn(
            "wiki-art.example",
            first_url,
            f"Expected clean character art hint first, but got B站 video cover first: {previews}",
        )

    def test_preview_image_ref_token_resolves_into_add_ref_image_and_unknown_dict_not_silently_dropped(self) -> None:
        """1) Downloaded preview images must expose a stable semantic ref token (e.g. research_img:<id>)
           that resolves directly via add_ref_image(source_refs=[token]) into concrete img2img refs.
        2) Passing an unrecognized dict like {'url': 'https://...'} to _resolve_source_ref_specs
           must NEVER be silently dropped into an empty list."""
        art_png = _make_png_bytes(width=36, height=48, rgb=(120, 180, 230), salt=b"REFIMG" * 200)

        def fake_fetch(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            return 200, {"content-type": "image/png"}, art_png, url

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            previews = web_research._download_character_preview_images(
                bili_details=[],
                image_url_hints=["https://wiki-art.example/characters/crimson_mage.png"],
                fetch_fn=fake_fetch,
                max_images=2,
            )

        self.assertEqual(len(previews), 1)
        p0 = previews[0]
        if p0.get("local_path"):
            self.extra_paths.append(Path(p0["local_path"]))

        # Must expose a semantic reference token (NOT require raw absolute filesystem paths)
        ref_token = str(p0.get("ref_token") or p0.get("ref_id") or p0.get("image_ref") or "").strip()
        self.assertTrue(
            ref_token and not ref_token.startswith("/") and ":" in ref_token,
            f"Preview image lacks a semantic ref token (e.g. research_img:<id>): {p0}",
        )

        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="红衣法师雨夜定妆",
                max_shots=1,
            )
        )
        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "add_ref_image",
            {
                "title": "红衣法师白底定妆图",
                "role_tag": "角色定妆",
                "source_refs": [ref_token],
                "prompt": "参考[参考图1]的外貌与服饰特征，清洗为纯白背景正面定妆图，无图面文字。",
                "bind_to_shots": ["shot_01"],
            },
        )
        design = patched["design_image_stage"][-1]
        self.assertEqual(len(design["ref_images"]), 1)
        self.assertTrue(orchestrator._is_concrete_ref(design["ref_images"][0]))
        self.assertTrue(design.get("require_source_refs"))

        # Adversarial check: unrecognized dict with 'url' must NOT be silently discarded
        bad_spec = [{"url": "https://nonexistent.invalid/external_char.png"}]
        try:
            res = orchestrator._resolve_source_ref_specs(patched, bad_spec)
        except ValueError:
            res = None
        if res is not None:
            self.assertTrue(
                len(res) == 1 and orchestrator._is_concrete_ref(res[0]),
                f"source_refs dict with 'url' was silently dropped instead of resolving or raising: {res}",
            )

    def test_world_adapt_never_emits_broken_zero_ref_stylize_task_for_imageless_char(self) -> None:
        """When world_adapt(stylize_characters=True) encounters a character without concrete visual refs
        and no style_frame_refs, it must NOT emit a malformed '参考 。' prompt with require_source_refs=True
        and empty ref_images."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="无图原创角色测试",
                max_shots=1,
            )
        )
        # Inject an imageless bound character directly (simulating a text-only character)
        st["bound_characters"] = [
            {
                "pack_id": "adhoc_ghost01",
                "canonical_name": "雾影旅人",
                "visual_domain": "二维动漫",
                "has_local_media": False,
            }
        ]
        st["video_shots"][0]["ref_images"] = []
        st["video_shots"][0]["shot_spec"] = {
            "mode": "定妆图生视频",
            "slot_bindings": {"Slot_A": [{"pack_id": "adhoc_ghost01", "name": "雾影旅人"}]},
        }
        orchestrator.save_run_state(st)

        try:
            patched = orchestrator.patch_run_stage(
                st["run_id"],
                "world_adapt",
                {
                    "target_style_name": "水彩绘本风",
                    "target_style_desc": "柔和手绘水彩绘本质感",
                    "stylize_characters": True,
                },
            )
        except ValueError:
            # Explicit fail-fast rejection when character has no reference image is valid!
            return

        # If not rejected, it must NOT produce a broken empty-ref task with '参考 。' or contradictory require_source_refs=True
        for d in patched.get("design_image_stage", []):
            if d.get("replaces_pack_id") == "adhoc_ghost01":
                self.assertNotIn("参考 。", d.get("prompt", ""))
                self.assertFalse(
                    d.get("require_source_refs") and not d.get("ref_images"),
                    f"Contradictory world_adapt task: require_source_refs=True with empty ref_images: {d}",
                )


# =============================================================================
# Pillar 3: LLM Prompt Sovereignty & Clean Repair (Breakpoint 3 + Category 2)
# =============================================================================


class TestPromptSovereigntyAndRepairContracts(_BaseContractTest):
    def test_qc_repair_never_injects_negative_defect_boilerplate_into_prompt(self) -> None:
        """Neither shot_spec shots, non-shot_spec shots, nor design image tasks may mechanically
        append '严格修正上一版问题/瑕疵：{negative_issue}' into generative prompts."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                slot_args={"Slot_B": "char_doubao"},
                max_shots=2,
            )
        )
        # Add a non-shot_spec shot and a design image task
        st = orchestrator.patch_run_stage(
            st["run_id"],
            "add_shots",
            {
                "shots": [
                    {
                        "title": "补充镜头",
                        "prompt": "中景，[参考图1]在街角回眸微笑。",
                        "duration_sec": 5,
                    }
                ]
            },
        )
        st = orchestrator.patch_run_stage(
            st["run_id"],
            "add_ref_image",
            {
                "ref_id": "design_bg_01",
                "title": "街角空镜",
                "prompt": "干净的傍晚街角空镜，无人物无文字。",
                "bind_to_shots": ["shot_01"],
            },
        )

        spec_sid = st["video_shots"][0]["shot_id"]
        free_sid = st["video_shots"][-1]["shot_id"]
        neg_issue = "上一版右手六指畸形、画面多出路人且脸部出现塑料油光"

        # 1) Repair WITH clean positive prompt must replace cleanly without negative leakage
        clean_prompt = "中景平稳推镜，[参考图1]（豆包）自然舒展双手轻握伞柄，柔和哑光质感，画面干净无多余路人。"
        p_ok = orchestrator.patch_run_stage(
            st["run_id"],
            "qc_repair",
            {"shot_id": spec_sid, "issue": neg_issue, "prompt": clean_prompt},
        )
        sh_ok = next(s for s in p_ok["video_shots"] if s["shot_id"] == spec_sid)
        self.assertIn("自然舒展双手轻握伞柄", sh_ok["prompt"])
        for bad in ("六指", "畸形", "塑料油光", "严格修正上一版"):
            self.assertNotIn(bad, sh_ok["prompt"])

        # 2) Repair WITHOUT prompt on shot_spec shot, non-shot_spec shot, and design image:
        #    Must either require an explicit rewritten prompt (raise ValueError) OR keep prompt
        #    strictly free of raw negative defect boilerplate.
        for label, payload in [
            ("shot_spec", {"shot_id": spec_sid, "issue": neg_issue}),
            ("non_shot_spec", {"shot_id": free_sid, "issue": neg_issue}),
            ("design_image", {"design_id": "design_bg_01", "issue": neg_issue}),
        ]:
            # Reset custom_prompt_override on spec_sid so the shot_spec branch is exercised!
            if label == "shot_spec":
                cur = orchestrator.load_run_state(st["run_id"])
                cur["video_shots"][0].pop("custom_prompt_override", None)
                orchestrator.save_run_state(cur)
            try:
                res = orchestrator.patch_run_stage(st["run_id"], "qc_repair", payload)
            except ValueError:
                continue  # Strict rejection asking LLM for rewritten prompt is valid!

            if label == "design_image":
                target_prompt = next(d for d in res["design_image_stage"] if d["design_id"] == "design_bg_01")["prompt"]
            else:
                target_prompt = next(s for s in res["video_shots"] if s["shot_id"] == payload["shot_id"])["prompt"]
            for bad in ("六指", "畸形", "塑料油光", "严格修正上一版"):
                self.assertNotIn(
                    bad,
                    target_prompt,
                    f"qc_repair ({label}) polluted generative prompt with raw negative defect words:\n{target_prompt}",
                )

    def test_free_create_without_style_id_preserves_llm_prompt_and_never_forces_anime_cel(self) -> None:
        """free_create with no style_id and no library characters must NOT silently stamp
        style_anime_cel onto photorealistic / ink / clay prompts, and must preserve explicit LLM prompt."""
        explicit_prompt = (
            "35mm 胶片写实纪录片质感，冷暖对比微弱颗粒感：雨夜巷口蒸气缭绕的面馆木窗前，"
            "穿藏青色围裙的中年师傅低头捞面，镜头缓慢横移穿过水雾。"
        )
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="深夜拉面馆写实微电影",
                style_id="",
                script_shots=[
                    {
                        "title": "雨夜捞面",
                        "duration_sec": 6,
                        "prompt": explicit_prompt,
                    }
                ],
            )
        )
        self.assertNotEqual(st.get("style_id"), "style_anime_cel", "free_create forced style_anime_cel when style_id was omitted")
        sh = st["video_shots"][0]
        self.assertIn("35mm 胶片写实纪录片质感", sh["prompt"])
        self.assertIn("镜头缓慢横移穿过水雾", sh["prompt"])
        for anime_leak in ("赛璐璐", "番剧", "二次元", "style_anime_cel"):
            self.assertNotIn(anime_leak, sh["prompt"], f"Forced anime style leaked into photorealistic prompt:\n{sh['prompt']}")

    def test_script_stage_does_not_swallow_motion_prompt_or_corrupt_dialogue_on_direction_switch(self) -> None:
        """1) On a shot_spec shot, passing both short visual_action_note and full motion_prompt must NOT
           discard motion_prompt.
        2) Appended keyframe_scene_desc on a shot_spec shot must survive subsequent _sync_shot_ref_index_block().
        3) Switching scene_direction on a 4-direction blueprint must NOT blindly str.replace() across dialogue prose."""
        # Part A: shot_spec shot (free_create / Class 2B)
        st_spec = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_huaqiang_maigua",
                variant_id="shell_rewrite_prop",
                slot_args={"Slot_Buyer": "char_doubao", "Slot_Seller": "char_naiwa"},
                topic="深夜借充电宝",
                max_shots=1,
            )
        )
        sid_spec = st_spec["video_shots"][0]["shot_id"]
        p_spec = orchestrator.patch_run_stage(
            st_spec["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": sid_spec,
                        "visual_action_note": "简短备注：客厅翻找",
                        "motion_prompt": "0-3s主角蹲在沙发旁翻找靠垫，3-6s起身指着玄关喊出关键线索。",
                        "keyframe_scene_desc": "低机位广角起幅，前景散落两个抱枕与半杯冰美式",
                    }
                ]
            },
        )
        sh_spec = p_spec["video_shots"][0]
        self.assertIn("翻找靠垫", sh_spec["prompt"], "Short visual_action_note swallowed full motion_prompt")
        self.assertIn("指着玄关喊出关键线索", sh_spec["prompt"])

        # Subsequent index sync must NOT wipe keyframe_scene_desc
        orchestrator._sync_shot_ref_index_block(sh_spec, p_spec)
        self.assertIn("半杯冰美式", sh_spec["prompt"], "keyframe_scene_desc was wiped on subsequent _sync_shot_ref_index_block")

        # Part B: Class 3 4-direction switch must NOT corrupt spoken dialogue via bare .replace()
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_dafeiyu_pet_comedy",
                variant_id="short_2scene",
                topic="客厅找钥匙",
            )
        )
        sid = st["video_shots"][0]["shot_id"]
        orchestrator.patch_run_stage(
            st["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": sid,
                        "scene_direction": "朝东",
                        "new_dialogue": "大肥鱼：钥匙肯定掉在朝东那排柜子底下了！",
                    }
                ]
            },
        )
        p2 = orchestrator.patch_run_stage(
            st["run_id"],
            "script",
            {"items": [{"shot_id": sid, "scene_direction": "朝南"}]},
        )
        sh2 = p2["video_shots"][0]
        self.assertIn(
            "掉在朝东那排柜子底下了",
            sh2["prompt"],
            f"Bare .replace(old_dir, new_dir) corrupted spoken dialogue when switching scene direction:\n{sh2['prompt']}",
        )

    def test_world_adapt_does_not_globally_ban_headsets(self) -> None:
        """world_adapt character stylization must NOT hardcode '无多余配饰或耳麦' onto every character."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_trouble_maker",
                variant_id="highlight_3shot",
                slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            )
        )
        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "world_adapt",
            {
                "target_style_name": "未来歌姬赛博风",
                "target_style_desc": "高对比赛博霓虹厚涂质感，保留角色头戴式通信耳机与荧光配饰",
                "stylize_characters": True,
            },
        )
        char_designs = [d for d in patched.get("design_image_stage", []) if d.get("role_tag") == "角色转绘"]
        self.assertTrue(char_designs)
        for d in char_designs:
            self.assertNotIn(
                "耳麦",
                d.get("prompt", ""),
                f"world_adapt hardcoded Trouble-Maker-specific '耳麦' ban into global character prompt:\n{d['prompt']}",
            )

    def test_add_shots_empty_scene_does_not_inject_character_appearance_prefix(self) -> None:
        """When add_shots creates a 0-character pure scenery shot with an uploaded scene image,
        it must NOT blindly prepend '保持角色外观、服装、头身比例' onto the prompt."""
        scene_png = _write_tiny_png(self.tmp / "rain_alley.png", (30, 40, 60), salt=b"ALLEY" * 200)
        up = self._register_upload(scene_png, filename="rain_alley.png", role_tag="场景参考图")
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                slot_args={"Slot_A": "char_doubao"},
                topic="雨夜短片",
                max_shots=1,
            )
        )
        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "add_shots",
            {
                "shots": [
                    {
                        "title": "纯雨夜空镜",
                        "characters": [],
                        "extra_refs": [f"upload:{up['upload_id']}"],
                        "prompt": "慢推镜头穿过空无一人的雨夜石板巷，水面映出路灯光晕。",
                        "duration_sec": 4,
                    }
                ]
            },
        )
        added = patched["video_shots"][-1]
        self.assertNotIn(
            "保持角色外观、服装、头身比例",
            added["prompt"],
            f"add_shots injected misleading character-appearance prefix into 0-character scenic shot:\n{added['prompt']}",
        )

    def test_shot_compiler_preserves_rich_style_and_scene_descriptions_without_short_truncation(self) -> None:
        """shot_compiler must NOT silently chop style descriptions at 64 chars or scene descriptions at 48 chars."""
        long_scene = (
            "黄昏余晖斜射的滨海石阶小巷，两侧粉刷斑驳的白墙爬满盛开的三角梅与常春藤，"
            "画面远景是一座红色砖石灯塔与停泊着三艘木质渔船的浅湾码头。"
        )
        long_style = (
            "复古手绘水粉绘本质感，低饱和暖橘高光与群青冷阴影形成富有层次的戏剧性明暗对比，"
            "厚重纸面带有清晰水彩沉淀颗粒肌理、轮廓线条松弛自然且四周保留柔和胶片暗角。"
        )
        shot = {
            "shot_id": "shot_01",
            "generation_mode": "定妆图生视频",
            "shot_state": "generate",
            "ref_images": [],
            "ref_audios": [],
            "shot_spec": {
                "mode": "定妆图生视频",
                "scene_mode": "replace_scene",
                "style_mode": "style_transfer",
                "target_style_name": "水粉绘本",
                "target_style_desc": long_style,
                "scene_override_desc": long_scene,
                "motion_and_camera": "缓慢横移全景展示石阶与码头。",
                "slot_bindings": {},
                "audio_enabled": False,
            },
        }
        shot_compiler.recompile_shot(shot)
        self.assertIn("三艘木质渔船的浅湾码头", shot["prompt"], f"Scene description truncated prematurely:\n{shot['prompt']}")
        self.assertIn("柔和胶片暗角", shot["prompt"], f"Style description truncated prematurely:\n{shot['prompt']}")


# =============================================================================
# Pillar 4: Anti-Overfitting Retrieval/QC & Strict Param Validation (Cat 1 & 3)
# =============================================================================


class TestAntiOverfittingAndStrictValidationContracts(_BaseContractTest):
    def test_ordinary_niang_nouns_not_misclassified_as_anime_personas(self) -> None:
        """Everyday Chinese nouns ending in '娘' must NOT trigger anime-persona character research,
        and catalog_search must act as a pure retriever without Python NLU heuristics."""
        cat = catalog.LocalCatalogProvider()
        res = cat.search("拍一条古镇日常短片，丈母娘和厨娘在灶台边包粽子", top_k=5)
        self.assertNotIn("unmatched_character_queries", res)
        self.assertNotIn("needs_character_research", res)
        self.assertNotIn("query_intent_class", res)

        for q in ("丈母娘做红烧肉家常教程", "江南绣娘苏绣针法介绍", "海边渔娘晒网风景"):
            self.assertFalse(
                web_research._is_character_reference_query(q, "auto"),
                f"web_research falsely classified ordinary query '{q}' as anime character query",
            )

    def test_catalog_non_genshin_character_with_verified_facts_never_gets_genshin_prefix(self) -> None:
        """Indexing a non-Genshin character pack that has verified_facts and empty persona_summary
        must NEVER hardcode a '《原神》· ' prefix."""
        fake_chars = {
            "char_test_orbital_pilot": {
                "pack_id": "char_test_orbital_pilot",
                "canonical_name": "苍穹机师",
                "entry_type": "单角色",
                "aliases": ["苍穹机师", "轨道领航员"],
                "visual_domain": "三维卡通",
                "safety_risk_tier": "low",
                "asset_readiness": "ready",
                "audio_readiness": "missing",
                "supports_dub_reshoot": False,
                "persona_summary": "",
                "verified_facts": {"所属": "近地轨道救援队", "职业": "重装机甲驾驶员"},
                "appearance_features": "银灰色飞行夹克与头戴战术目镜",
                "views": [],
                "preloaded_audio": [],
                "style_variants": [],
                "retrieval": {"trigger_scenarios": [], "negative_boundaries": []},
            }
        }
        with mock.patch.object(catalog, "load_all_characters", return_value=fake_chars):
            cat = catalog.LocalCatalogProvider()
            res = cat.search("苍穹机师", entity_types=["character"], top_k=5)
        char_doc = next(d for d in res["results"] if d["id"] == "char_test_orbital_pilot")
        self.assertNotIn(
            "原神",
            char_doc.get("summary", ""),
            f"Non-Genshin character was mislabeled with hardcoded '《原神》' prefix: {char_doc['summary']}",
        )
        self.assertIn("近地轨道救援队", char_doc.get("summary", ""))

    def test_catalog_intent_keywords_do_not_treat_hardware_nouns_as_dialogue_intent(self) -> None:
        """Pure catalog search must NOT run Python keyword NLU / mismatch_warnings on user prose
        (so '显卡'/'算力卡' or negated '不要说话' never inject bogus dialogue mismatch warnings),
        and must expose structured metadata (sound_mode, negative_boundaries, trigger_scenarios) directly to LLM."""
        cat = catalog.LocalCatalogProvider()
        res = cat.search("用非凡之爱拍一段赛博显卡与算力卡视觉变身纯音乐卡点MV，不要说话", top_k=5)
        self.assertNotIn("detected_intents", res)
        self.assertNotIn("decision", res)
        bp_hit = next((d for d in res["results"] if d["id"] == "bp_feifan_zhi_ai"), None)
        self.assertIsNotNone(bp_hit)
        self.assertNotIn("mismatch_warnings", bp_hit)
        self.assertEqual(bp_hit.get("sound_mode"), "纯音乐后期贴回")
        self.assertTrue(bp_hit.get("negative_boundaries"))
        self.assertTrue(bp_hit.get("trigger_scenarios"))

    def test_dialogue_match_generalizes_to_unseen_homophones_and_rejects_half_dropped_or_scrambled(self) -> None:
        """score_dialogue_match must generalize beyond memorized Genshin/filter test nouns,
        reject non-homophones like 过!=费, be sensitive to word order, and reject half-dropped speech."""
        # 1) Unseen ordinary Chinese homophone ASR typos -> should score high & match
        s_hom = video_read.score_dialogue_match(
            "今天天气真不错咱们去公园散步吧",
            "金天添气真不错咱门去工园散步吧",
        )
        self.assertTrue(
            s_hom["matches"] and (s_hom["match_ratio"] or 0.0) >= 0.70,
            f"Failed to generalize homophone matching to unseen ordinary words: {s_hom}",
        )

        # 2) Non-homophone pair ('过' guo vs '费' fei) must NOT get homophone credit
        s_non = video_read.score_dialogue_match("过过过过", "费费费费")
        self.assertLess(
            s_non["match_ratio"] or 0.0,
            0.25,
            f"Non-homophone '过' vs '费' received bogus credit from test-fitted homophone table: {s_non}",
        )

        # 3) Completely reversed / scrambled word order must NOT score near 1.0 like pure bag-of-chars
        s_rev = video_read.score_dialogue_match(
            "你先把手里的箱子放下再转身离开",
            "开离身转再下放子箱的里手把先你",
        )
        self.assertLess(
            s_rev["match_ratio"] or 0.0,
            0.55,
            f"Bag-of-chars matcher gave high score to completely reversed gibberish: {s_rev}",
        )

        # 4) Missing 65% of the expected sentence must NOT pass QC (recall = 7/20 = 0.35)
        s_drop = video_read.score_dialogue_match(
            "今晚八点准时在天台集合把加密硬盘交给我",
            "今晚八点天台集合",
        )
        self.assertFalse(
            s_drop["matches"],
            f"QC passed a shot that dropped >60% of its dialogue: {s_drop}",
        )

    def test_strict_param_validation_rejects_typos_and_invalid_ids(self) -> None:
        """Per Red Line #1 ('不猜参、不私自改错'), mistyped IDs must raise clear errors rather than
        silently falling back to free_create, default variants, fake adhoc characters, or all cast."""
        # 1) Mistyped blueprint_id -> must raise, NOT silently create a free_create run with typo as topic
        with self.assertRaises((ValueError, KeyError, FileNotFoundError)):
            st_bad_bp = orchestrator.init_run_plan(blueprint_id="bp_nonexistent_typo_9876")
            self._track_run(st_bad_bp)

        # 2) Mistyped variant_id on valid blueprint -> must raise, NOT silently pick first variant
        with self.assertRaises((ValueError, KeyError)):
            st_bad_var = orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="nonexistent_variant_9876",
                slot_args={"Slot_B": "char_doubao"},
            )
            self._track_run(st_bad_var)

        # 3) Mistyped editing_preset_id -> must raise, NOT silently fall back
        with self.assertRaises((ValueError, KeyError)):
            st_bad_ep = orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                editing_preset_id="edit_nonexistent_9876",
                slot_args={"Slot_B": "char_doubao"},
            )
            self._track_run(st_bad_ep)

        # 4) Mistyped library pack_id ('char_douba' instead of 'char_doubao') -> must raise, NOT fabricate adhoc_xxxx
        with self.assertRaises((ValueError, KeyError, FileNotFoundError,OperationError)):
            st_bad_char = orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                slot_args={"Slot_B": "char_douba"},
            )
            self._track_run(st_bad_char)

        # 5) Single-character generic string '包' must NOT ambiguously match '豆包' via s_low in nl
        try:
            res_single = orchestrator._resolve_slot_character_flexible("包")
        except (ValueError, KeyError, FileNotFoundError):
            res_single = []
        self.assertFalse(
            any(c.get("pack_id") == "char_doubao" for c in res_single),
            f"Single-char input '包' erroneously matched char_doubao via unconstrained substring match: {res_single}",
        )

        # 6) reorder_shots with invalid shot_id & add_shots with unmatched characters -> must raise!
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                slot_args={"Slot_A": "char_doubao", "Slot_B": "char_naiwa"},
                topic="校验测试",
                max_shots=2,
            )
        )
        with self.assertRaises((ValueError, KeyError)):
            orchestrator.patch_run_stage(st["run_id"], "reorder_shots", {"shot_ids": ["shot_02", "shot_typo_999"]})

        with self.assertRaises((ValueError, KeyError)):
            orchestrator.patch_run_stage(
                st["run_id"],
                "add_shots",
                {
                    "shots": [
                        {
                            "title": "错绑角色镜",
                            "characters": ["char_nonexistent_ghost_999"],
                            "prompt": "测试角色校验",
                            "duration_sec": 4,
                        }
                    ]
                },
            )

        # 7) _align_named_image_tags with colliding unnamed tag must raise, NOT silently pop(0)
        refs = [
            {"owner_name": "甲", "label": "甲"},
            {"owner_name": "乙", "label": "乙"},
            {"owner_name": "丙", "label": "丙"},
        ]
        # [参考图1]（乙）remaps 1 -> 2, while unnamed [参考图2] collides with target slot 2!
        with self.assertRaises(ValueError):
            orchestrator._align_named_image_tags("主体是[参考图1]（乙），背景参考[参考图2]", refs)

    def test_catalog_character_transport_prefixes_are_normalized(self) -> None:
        # Catalog entity prefixes are transport metadata, not part of the
        # stable character ID. They are normalized without another user turn.
        with mock.patch.object(orchestrator,'expand_character_pack',return_value=[{'pack_id':'char_doubao'}]) as expand, \
             mock.patch.object(orchestrator,'_attach_locked_views',side_effect=lambda value,**kwargs:value):
            for prefixed in ("character:char_doubao", "catalog:character:char_doubao", "material:character:char_doubao"):
                resolved=orchestrator._resolve_slot_character_flexible(prefixed)
                self.assertEqual(resolved,[{'pack_id':'char_doubao'}],prefixed)
            self.assertEqual([call.args[0] for call in expand.call_args_list],['char_doubao']*3)

    def test_uploads_never_guess_scene_from_filename_or_overwrite_bgm_with_voice(self) -> None:
        """1) A character image whose filename contains '舞台' (with role_tag='角色参考图') must NOT
           be misclassified as layer_role='scene'.
        2) Binding an uploaded character voice clip via bind_uploads must NOT overwrite film BGM
           (aligned_audio_track).
        3) Multiple uploaded videos must NOT silently wrap around via modulo onto extra shots."""
        char_png = _write_tiny_png(self.tmp / "舞台打歌服_角色甲.png", (180, 90, 140), salt=b"STAGECHAR" * 200)
        up_img = self._register_upload(char_png, filename="舞台打歌服_角色甲.png", role_tag="角色参考图")

        voice_wav = _make_tone_wav(self.tmp / "char_voice_sample.wav", dur=3.0, freq=360)
        up_voice = self._register_upload(voice_wav, filename="角色干声_测试.wav", role_tag="角色干声")

        vid1 = _make_mp4_with_audio(self.tmp / "clip_a.mp4", dur=1.2, freq=220, color="blue")
        vid2 = _make_mp4_with_audio(self.tmp / "clip_b.mp4", dur=1.2, freq=330, color="green")
        up_v1 = self._register_upload(vid1, filename="clip_a.mp4", role_tag="参考视频")
        up_v2 = self._register_upload(vid2, filename="clip_b.mp4", role_tag="参考视频")

        # 1) Filename containing '舞台' must NOT set layer_role='scene'
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="角色打歌服测试",
                custom_refs=[up_img["upload_id"]],
                max_shots=1,
            )
        )
        img_ref = next(r for r in st["video_shots"][0]["ref_images"] if r.get("upload_id") == up_img["upload_id"])
        self.assertNotEqual(
            img_ref.get("layer_role"),
            "scene",
            f"Character image '{up_img['filename']}' was misclassified as scene solely from filename substring '舞台'",
        )

        # 2) bind_uploads with character voice clip must NOT overwrite existing BGM aligned_audio_track
        st_mv = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                slot_args={"Slot_B": "char_doubao"},
                max_shots=2,
            )
        )
        orig_bgm = dict(st_mv["post_assembly"]["aligned_audio_track"])
        st_mv_after = orchestrator.patch_run_stage(
            st_mv["run_id"],
            "bind_uploads",
            {"upload_ids": [up_voice["upload_id"]]},
        )
        self.assertEqual(
            st_mv_after["post_assembly"]["aligned_audio_track"].get("local_path"),
            orig_bgm.get("local_path"),
            "bind_uploads overwrote film BGM (aligned_audio_track) with a 3s character voice upload!",
        )

        # 3) 2 uploaded videos attached to 3 shots must NOT modulo-wrap video 1 onto shot 3
        st_3 = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="双视频三镜测试",
                max_shots=3,
            )
        )
        orchestrator._attach_custom_uploads_to_shots(st_3["video_shots"], [], [up_v1, up_v2])
        shot3_clip = st_3["video_shots"][2].get("source_clip_asset_id")
        self.assertNotEqual(
            shot3_clip,
            f"upload://{up_v1['upload_id']}",
            "Extra shot 3 silently wrapped around via modulo to duplicate uploaded video 1!",
        )

    def test_script_duration_update_preserves_auto_minus_one_and_reroutes_short_clips(self) -> None:
        """Updating duration_sec in stage='script' must re-resolve routes via adapter policy rather than
        blindly overwriting every route tier's params['duration'] with max(2, min(15, ...))."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_feifan_zhi_ai",
                variant_id="chorus_highlight_6shot",
                slot_args={"Slot_B": "char_doubao"},
                max_shots=2,
            )
        )
        sh = st["video_shots"][0]
        # Find any route tier that originally used auto_minus_one (-1)
        auto_tiers = [
            tier
            for tier, rc in (sh.get("adapter_routes") or {}).items()
            if isinstance(rc, dict) and (rc.get("params") or {}).get("duration") == -1
        ]
        # Force one route tier to -1 if policy doesn't currently emit -1 on this blueprint,
        # OR verify on a blueprint/shot that genuinely has auto_minus_one!
        policy = loader.load_adapter_policy()
        expected_routes_at_9s = orchestrator._resolve_video_routes(
            policy,
            str(sh.get("generation_mode") or "原片视觉换角"),
            st.get("effective_safety_risk_tier", "standard"),
            9.0,
            st.get("resolution", orchestrator.DEFAULT_VIDEO_RESOLUTION),
            st.get("aspect_ratio", "16:9"),
            st.get("sound_mode", "纯音乐后期贴回"),
        )
        patched = orchestrator.patch_run_stage(
            st["run_id"],
            "script",
            {"items": [{"shot_id": sh["shot_id"], "duration_sec": 9.0}]},
        )
        sh_after = patched["video_shots"][0]
        for tier, exp_rc in expected_routes_at_9s.items():
            if tier in sh_after.get("adapter_routes", {}):
                actual_dur = sh_after["adapter_routes"][tier]["params"].get("duration")
                exp_dur = exp_rc["params"].get("duration")
                self.assertEqual(
                    actual_dur,
                    exp_dur,
                    f"Route tier '{tier}' duration={actual_dur} broke policy expectation {exp_dur} (e.g. clobbered auto_minus_one=-1)",
                )
        if auto_tiers:
            for tier in auto_tiers:
                if expected_routes_at_9s.get(tier, {}).get("params", {}).get("duration") == -1:
                    self.assertEqual(sh_after["adapter_routes"][tier]["params"]["duration"], -1)

    def test_no_hardcoded_parody_topic_or_comedy_bridge_or_fixed_11s_timecode_on_short_shot(self) -> None:
        """Generic blueprint/style code must NOT hardcode '两人关系极差见面就打', '制造高反差破次元喜剧感',
        or '0-3s/3-7s/7-11s' on a short 5s shot."""
        # 1) Class 2C without topic must NOT inject hardcoded fight-for-snacks topic
        st_2c = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_feifan_parody_beat",
                variant_id="chorus_6beat",
                slot_args={"Slot_A": "char_doubao", "Slot_B": "char_naiwa"},
                topic="",
                max_shots=1,
            )
        )
        script_2c_txt = json.dumps(st_2c.get("script_stage") or {}, ensure_ascii=False)
        self.assertNotIn("两人关系极差见面就打", script_2c_txt)
        self.assertNotIn("抢零食互坑", script_2c_txt)

        # 2) Cross-style bridge text must NOT hardcode '喜剧感' regardless of genre
        bp_stub = {
            "base_visual_style": "写实真人",
            "base_visual_style_desc": "冷峻悬疑电影摄影",
            "default_cross_style_bridge": "保留角色原画风破次元贴入",
        }
        chars_stub = [{"visual_domain": "二维动漫"}]
        _, bridge_txt = orchestrator._style_bridge_text(bp_stub, chars_stub, None)
        self.assertNotIn("喜剧感", bridge_txt, f"Hardcoded '喜剧感' leaked into cross-style bridge: {bridge_txt}")

        # 3) Class 3 shots must NOT hardcode fixed '0-3s/3-7s/7-11s' timecode placeholder
        st_c3 = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="bp_dafeiyu_pet_comedy",
                variant_id="short_2scene",
                topic="清晨起床",
            )
        )
        self.assertGreater(len(st_c3["video_shots"]), 0)
        for sh in st_c3["video_shots"]:
            self.assertNotIn(
                "0-3s/3-7s/7-11s",
                sh.get("prompt", ""),
                f"Class 3 shot still contains hardcoded '0-3s/3-7s/7-11s' placeholder:\n{sh['prompt']}",
            )


# =============================================================================
# Pillar 5: Post-Assembly Audio Fidelity, Cross-Segment Variants & Config (Cat 4)
# =============================================================================


class TestPostAudioAndRuntimeConsistencyContracts(_BaseContractTest):
    def test_post_assemble_never_injects_sine_wave_placeholder_sfx_when_real_file_missing(self) -> None:
        """When an SFX cue references a pending_upload:// placeholder without a real local audio file,
        post_assemble must skip it honestly rather than synthesizing a 220Hz/880Hz sine beep into the film."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="纯静默音效校验",
                enable_audio=True,
                max_shots=1,
            )
        )
        silent_clip = _make_mp4_with_audio(self.tmp / "silent_shot.mp4", dur=2.0, freq=None)
        st["video_shots"][0]["generated_local_path"] = str(silent_clip)
        st["video_shots"][0]["status"] = "completed"
        st["post_assembly"]["aligned_audio_track"] = None
        st["post_assembly"]["sfx_cues"] = [
            {"asset_id": "sfx_slap_melon", "at_shot_id": "shot_01", "offset_ms": 400, "volume_db": -2.0},
            {"asset_id": "sfx_question", "at_shot_id": "shot_01", "offset_ms": 1000, "volume_db": -2.0},
        ]
        orchestrator.save_run_state(st)

        # Also test WITH a silent BGM track so both branches of post_assemble are covered!
        silent_bgm = _make_tone_wav(self.tmp / "silent_bgm.wav", dur=3.0, freq=440, volume_db=-90.0)
        st["post_assembly"]["aligned_audio_track"] = {"local_path": str(silent_bgm), "title": "silent_bgm"}
        orchestrator.save_run_state(st)

        rep = post_assemble.post_assemble(
            run_id=st["run_id"],
            editing_preset_id="edit_kichiku_punch",
            profile_resolution="480p",
        )
        self.assertEqual(
            rep.get("sfx_cues_applied"),
            [],
            f"Missing SFX assets were faked and reported as applied: {rep.get('sfx_cues_applied')}",
        )
        stats = _measure_audio_lufs(Path(rep["output_video"]))
        self.assertLess(
            stats["max_volume"],
            -40.0,
            f"Synthetic sine-wave beep leaked into output video audio (max_volume={stats['max_volume']} dB)!",
        )

    def test_post_assemble_levels_inter_shot_dialogue_and_applies_preset_loudnorm_without_bgm(self) -> None:
        """Pure-dialogue assembly (no BGM) must:
        1) Level drastic volume jumps between consecutive dialogue shots;
        2) Apply the preset's configured loudnorm_lufs (e.g. -15.0 on edit_suspense_cctv) instead of
           bypassing loudnorm on the no-BGM branch or hardcoding -14."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="无BGM对白响度一致性测试",
                enable_audio=True,
                max_shots=2,
            )
        )
        # FFmpeg sine defaults to -20 dBFS -> volume -10 dB gives ~-32 LUFS (quiet), +14 dB gives ~-8 LUFS (loud)
        quiet_clip = _make_mp4_with_audio(self.tmp / "quiet_shot.mp4", dur=3.0, freq=280, volume_db=-10.0, color="navy")
        loud_clip = _make_mp4_with_audio(self.tmp / "loud_shot.mp4", dur=3.0, freq=340, volume_db=14.0, color="maroon")

        st["video_shots"][0]["generated_local_path"] = str(quiet_clip)
        st["video_shots"][0]["status"] = "completed"
        st["video_shots"][0]["duration_sec"] = 3.0
        st["video_shots"][1]["generated_local_path"] = str(loud_clip)
        st["video_shots"][1]["status"] = "completed"
        st["video_shots"][1]["duration_sec"] = 3.0
        for q in st["post_assembly"].get("video_sequence", []):
            q["target_duration_ms"] = 3000
        st["post_assembly"]["aligned_audio_track"] = None
        st["post_assembly"]["sfx_cues"] = []
        orchestrator.save_run_state(st)

        rep = post_assemble.post_assemble(
            run_id=st["run_id"],
            editing_preset_id="edit_suspense_cctv",  # overlay loudnorm_lufs = -15.0
            profile_resolution="480p",
        )
        out_mp4 = Path(rep["output_video"])
        half1 = _measure_audio_lufs(out_mp4, ss=0.3, duration=2.4)
        half2 = _measure_audio_lufs(out_mp4, ss=3.3, duration=2.4)
        overall = _measure_audio_lufs(out_mp4)

        # Input gap was ~24 LU (-32 vs -8); after per-clip dialogue leveling the gap should be <= 6 LU
        gap = abs(half1["input_i"] - half2["input_i"])
        self.assertLessEqual(
            gap,
            6.0,
            f"Inter-shot dialogue loudness jump was not leveled (shot1={half1['input_i']} LUFS, shot2={half2['input_i']} LUFS, gap={gap:.1f} LU)",
        )
        # Overall integrated loudness should approach preset's -15.0 LUFS (not raw -9/-20 or skipped)
        self.assertAlmostEqual(
            overall["input_i"],
            -15.0,
            delta=2.5,
            msg=f"No-BGM dialogue output ignored preset loudnorm_lufs=-15.0 (got {overall['input_i']} LUFS)",
        )

    def test_blended_plan_allows_explicit_character_variant_switch_across_segments(self) -> None:
        """In a multi-segment blended plan (e.g. normal form in segment 1, chibi/outfit switch in segment 2),
        an explicit '#variant' in segment 2 must NOT be overwritten by segment 1's global pack_id pin."""
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                segments=[
                    {
                        "blueprint_id": "bp_feifan_zhi_ai",
                        "variant_id": "chorus_highlight_6shot",
                        "slots": {"Slot_B": "char_dafeiyu#default"},
                        "max_shots": 1,
                    },
                    {
                        "blueprint_id": "bp_trouble_maker",
                        "variant_id": "highlight_3shot",
                        "slots": {"Slot_Lead_A": "char_dafeiyu#chibi", "Slot_Lead_B": "char_naiwa"},
                        "max_shots": 1,
                    },
                ],
            )
        )
        seg1_shot = st["video_shots"][0]
        seg2_shot = st["video_shots"][1]

        seg1_dfy = next(r for r in seg1_shot["ref_images"] if r.get("pack_id") == "char_dafeiyu")
        seg2_dfy = next(r for r in seg2_shot["ref_images"] if r.get("pack_id") == "char_dafeiyu")

        self.assertEqual(seg1_dfy.get("variant_id", "default"), "default")
        self.assertEqual(
            seg2_dfy.get("variant_id"),
            "chibi",
            f"Segment 2 explicit '#chibi' variant was overwritten by segment 1 lock: {seg2_dfy}",
        )

    def test_resolution_defaults_and_design_image_route_resolution_consistency(self) -> None:
        """1) Fallback resolution in orchestrator / edit_script when state lacks 'resolution' must match
           DEFAULT_VIDEO_RESOLUTION ('720p'), not '480p'.
        2) Design image submission must respect route-configured resolution instead of unconditionally
           hardcoding '2K'.
        3) Xiaobai's actual DSH prompt must not advertise budget_cap as a hard cap while executor ignores it."""
        # 1) Credit estimation fallback resolution
        est = orchestrator.estimate_plan_credits({"video_shots": [], "design_image_stage": []})
        self.assertEqual(
            est.get("resolution"),
            orchestrator.DEFAULT_VIDEO_RESOLUTION,
            f"estimate_run_credits fell back to {est.get('resolution')} instead of DEFAULT_VIDEO_RESOLUTION={orchestrator.DEFAULT_VIDEO_RESOLUTION}",
        )

        # 2) Design image route configured for '1K' must NOT be unconditionally overwritten to '2K'
        st = self._track_run(
            orchestrator.init_run_plan(
                blueprint_id="free_create",
                topic="生图分辨率校验",
                max_shots=1,
            )
        )
        st = orchestrator.patch_run_stage(
            st["run_id"],
            "add_ref_image",
            {
                "ref_id": "design_res_check",
                "title": "分辨率测试图",
                "prompt": "简洁纯色背景几何徽章",
                "bind_to_shots": ["shot_01"],
            },
        )
        design = st["design_image_stage"][-1]
        design["adapter_routes"]["primary"]["params"]["image_resolution"] = "1K"
        orchestrator.save_run_state(st)

        captured_params: list[dict[str, Any]] = []

        def fake_runner(cmd: list[str]) -> dict[str, Any]:
            if "generate" in cmd and "--params-json" in cmd:
                pf = Path(cmd[cmd.index("--params-json") + 1])
                captured_params.append(json.loads(pf.read_text(encoding="utf-8")))
                return {"ok": True, "data": {"task_id": "t_img_res", "node_id": 1, "result_urls": []}}
            return {"ok": True, "data": {}}

        executor._execute_single_design_image(
            run_id=st["run_id"],
            run_dir=orchestrator.run_dir_of(st["run_id"]),
            design=design,
            aspect_ratio="16:9",
            policy=loader.load_adapter_policy(),
            project_id=None,
            dry_run=False,
            runner=fake_runner,
        )
        self.assertTrue(captured_params)
        self.assertEqual(
            captured_params[0].get("image_resolution"),
            "1K",
            f"executor hardcoded image_resolution='2K' overriding route's '1K': {captured_params[0]}",
        )

        # 3) Contract consistency: index.ts must not promise '硬积分上限' unless executor enforces it
        index_src = (EXP_ROOT.parents[1] / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        exec_src = (EXP_ROOT / "core" / "executor.py").read_text(encoding="utf-8")
        claims_hard_cap = "硬积分上限" in index_src
        disables_cap = "budget_cap / credit pre-estimation blocking is disabled" in exec_src
        self.assertFalse(
            claims_hard_cap and disables_cap,
            "Contract contradiction: DSH prompt advertises budget_cap as a hard cap while executor disables budget_cap blocking.",
        )


if __name__ == "__main__":
    unittest.main()
