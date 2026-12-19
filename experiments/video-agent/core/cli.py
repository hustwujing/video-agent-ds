#!/usr/bin/env python3
"""Unified JSON CLI for UpDream Video Creation Agent deterministic core.

Executed behind Xiaobai's authenticated DSH/media-worker control plane.
"""

from __future__ import annotations

import argparse
import os
import base64
import json
import re
import sys
import traceback
from collections import deque
from pathlib import Path
from typing import Any

# Support direct execution (`python3 core/cli.py ...`) as well as `-m core.cli`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from core.catalog import LocalCatalogProvider
from core.edit_context import build_edit_context
from core.executor import check_updream_auth, create_updream_project, rename_updream_project, run_generation
from core.media_ops import extract_qc_sheet, extract_run_style_frame, preprocess_run_media
from core.orchestrator import (
    DEFAULT_VIDEO_RESOLUTION,
    authorize_run_generation,
    build_ui_view,
    build_working_memory,
    collect_available_voices,
    estimate_plan_credits,
    format_shot_ref_audios,
    format_shot_ref_images,
    format_shot_ref_videos,
    init_run_plan,
    list_runs,
    load_run_state,
    patch_run_stage,
)
from core.post_assemble import post_assemble
from core.post_audio import preflight as post_audio_preflight
from core.uploads import delete_upload, list_uploads, register_upload_file
from core.video_read import read_video
from core.web_research import analyze_confirmed_reference, discover_reference
from shared.errors import Failure, OperationError


def _emit(payload: Any, ok: bool = True) -> None:
    print(json.dumps({"ok": ok, "data": payload} if ok else {"ok": False, "error": payload}, ensure_ascii=False))


class JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        flags = list(dict.fromkeys(re.findall(r"--[a-z][a-z0-9-]{0,63}\b", message[:4096])))[:8]
        reason = "参数值或命令不符合要求"
        if "required" in message:
            reason = "缺少必填参数"
        elif "unrecognized arguments" in message:
            reason = "存在不支持的参数"
        elif "expected" in message:
            reason = "参数缺少对应值"
        detail = reason + ("（" + "、".join(flags) + "）" if flags else "")
        failure = Failure("cli_arguments_invalid", "命令参数不匹配：" + detail,
                          "input_validation", "保留排查编号检查执行参数，不要重复提交相同任务")
        _emit({**failure.public(), "type": "OperationError"}, ok=False)
        super().error(message)


def _emit_plan(state: dict[str, Any], *, catalog_adoptions=None) -> None:
    image_bindings = {
        sh["shot_id"]: format_shot_ref_images(sh)
        for sh in state["video_shots"]
    }
    video_bindings = {
        sh["shot_id"]: format_shot_ref_videos(sh)
        for sh in state["video_shots"]
    }
    audio_bindings = {
        sh["shot_id"]: format_shot_ref_audios(sh)
        for sh in state["video_shots"]
    }
    _emit({
        **state,
        **({'catalog_adoptions':catalog_adoptions} if catalog_adoptions is not None else {}),
        "available_voices": collect_available_voices(state),
        "shot_ref_images": image_bindings,
        "shot_ref_videos": video_bindings,
        "shot_ref_audios": audio_bindings,
    })


def _load_json_arg(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).read_text(encoding="utf-8"))
    return json.loads(raw)


def main() -> None:
    parser = JSONArgumentParser(description="UpDream Video Agent deterministic core CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_storyboard = sub.add_parser("storyboard-protocol")
    p_storyboard.add_argument("--action", choices=["prepare", "apply", "view", "handoff", "slots", "verify"], required=True)
    p_storyboard.add_argument("--input", required=True)

    p_writer = sub.add_parser('scriptwriter-protocol')
    p_writer.add_argument('--action', choices=['initialize', 'prepare', 'apply', 'edit', 'view'], required=True)
    p_writer.add_argument('--input', required=True)

    p_search = sub.add_parser("catalog-search")
    p_search.add_argument("--query", default="")
    p_search.add_argument("--types", default="blueprint,character")
    p_search.add_argument("--filters-json", default="{}")
    p_search.add_argument("--top-k", type=int, default=5)
    p_search.add_argument("--include-distractors", action="store_true")

    p_get = sub.add_parser("catalog-get")
    p_get.add_argument("--type", required=True, choices=["blueprint", "character", "editing_preset", "style"])
    p_get.add_argument("--id", required=True)

    p_gate = sub.add_parser('gate-resolve')
    p_gate.add_argument('--spec-json', required=True)
    p_gate.add_argument('--conversation-id', required=True)

    p_rdisc = sub.add_parser("reference-discover")
    p_rdisc.add_argument("--query", default="")
    p_rdisc.add_argument("--url", default="")
    p_rdisc.add_argument("--scope", default="auto", choices=["auto", "bilibili", "moegirl", "character", "web"])
    p_rdisc.add_argument("--context-hint", default="")
    p_rdisc.add_argument("--max-candidates", type=int, default=3)

    p_rdisc.add_argument('--task-type', default='')
    p_rdisc.add_argument('--preferred-sites', default='[]')
    p_rdisc.add_argument('--page', type=int, default=1)

    p_images = sub.add_parser('image-search')
    p_images.add_argument('--query', required=True)
    p_images.add_argument('--task-type', default='character_art')
    p_images.add_argument('--aspect-hint', default='any')
    p_images.add_argument('--style-hint', default='any')
    p_images.add_argument('--preferred-sites', default='[]')
    p_images.add_argument('--page', type=int, default=1)
    p_images.add_argument('--exclude-tokens', default='[]')
    p_images.add_argument('--exclude-keywords', default='[]')
    p_images.add_argument('--limit', type=int, default=4)
    p_images.add_argument('--enable-site-guided', choices=['true', 'false'], default='true')
    p_images.add_argument('--enable-vlm-filter', choices=['true', 'false'], default='true')

    p_rana = sub.add_parser("reference-analyze")
    p_rana.add_argument("--ref-id", default="")
    p_rana.add_argument("--user-confirmed", action="store_true")
    p_rana.add_argument("--creative-goal", default="")
    p_rana.add_argument("--max-shots", type=int, default=4)
    p_rana.add_argument("--start-sec", type=float, default=None)
    p_rana.add_argument("--end-sec", type=float, default=None)
    p_rana.add_argument("--asset-path", default="")
    p_rana.add_argument("--conversation-id", default="")
    p_rana.add_argument('--prepare-only', action='store_true')
    p_rana.add_argument('--prepared-input', default='')
    p_analysis_query = sub.add_parser('video-analysis-query')
    p_analysis_query.add_argument('--input', required=True)

    p_presets = sub.add_parser("editing-presets")
    p_presets.add_argument("--category", default="")

    p_import = sub.add_parser("template-import")
    p_import.add_argument("--source", required=True, help="Path to template .zip archive or directory")
    p_import.add_argument("--no-overwrite", action="store_true")
    p_import.add_argument("--include-raw-archives", action="store_true")
    p_import.add_argument("--no-upgrade-v3", action="store_true")
    p_import.add_argument("--no-llm", action="store_true")

    p_upgrade = sub.add_parser("template-upgrade")
    p_upgrade.add_argument("--source", required=True, help="Path to blueprint directory to upgrade to template.blueprint/v3")
    p_upgrade.add_argument("--no-llm", action="store_true")
    p_upgrade.add_argument("--force", action="store_true")

    p_auth = sub.add_parser("auth-status")
    _ = p_auth

    p_proj_init = sub.add_parser("project-init")
    p_proj_init.add_argument("--name", default="")

    p_proj_ren = sub.add_parser("project-rename")
    p_proj_ren.add_argument("--project", required=True)
    p_proj_ren.add_argument("--name", required=True)

    p_runs = sub.add_parser("run-list")
    _ = p_runs

    p_get_run = sub.add_parser("run-get")
    p_get_run.add_argument("--run-id", required=True)

    p_view_run = sub.add_parser("run-view")
    p_view_run.add_argument("--run-id", required=True)
    p_view_run.add_argument("--workspace-index", default="")

    p_wm = sub.add_parser("working-memory")
    p_wm.add_argument("--run-id", required=True)

    p_auth_gen = sub.add_parser("plan-authorize")
    p_auth_gen.add_argument("--run-id", required=True)
    p_auth_gen.add_argument("--scope", default="smoke", choices=["smoke", "batch", "design", "repair"])
    p_auth_gen.add_argument("--shots", default="")
    p_auth_gen.add_argument("--plan-version", type=int, default=None)

    p_init = sub.add_parser("plan-init")
    p_init.add_argument('--generation-settings-json', default='', help=argparse.SUPPRESS)
    p_init.add_argument("--blueprint", default="")
    p_init.add_argument("--variant", default="")
    p_init.add_argument("--slots-json", default="{}")
    p_init.add_argument("--topic", default="")
    p_init.add_argument("--resolution", default=DEFAULT_VIDEO_RESOLUTION, choices=["480p", "720p", "1080p"])
    p_init.add_argument("--style-id", default="")
    p_init.add_argument("--editing-preset", default="")
    p_init.add_argument("--budget-cap", type=int, default=5000)
    p_init.add_argument("--low-credit", action="store_true")
    p_init.add_argument("--max-shots", type=int, default=0)
    p_init.add_argument("--hook-title", default="")
    p_init.add_argument("--custom-refs-json", default="[]")
    p_init.add_argument("--segments-json", default="")
    p_init.add_argument("--plan-storyboards", default="")
    p_init.add_argument("--world-anchor-segment", type=int, default=0)
    p_init.add_argument("--aspect-ratio", default="")
    p_init.add_argument("--enable-audio", choices=["true", "false", ""], default="")
    p_init.add_argument("--project", default="")
    p_init.add_argument("--project-url", default="")
    p_init.add_argument("--project-name", default="")
    p_init.add_argument("--conversation-id", default="")
    p_init.add_argument("--research-ref-id", default="")
    p_init.add_argument("--script-shots-json", default="")
    p_init.add_argument("--script-doc-json", default="")
    p_init.add_argument("--staging-bible-json", default="")
    p_init.add_argument("--hero-smoke-shot", default="")

    p_sf = sub.add_parser("extract-style-frame")
    p_sf.add_argument("--run-id", default="")
    p_sf.add_argument("--source", required=True, help="generated:<shot_id> (active Take), original:<shot_id>, shot_id (original first), blueprint:<id>:<shot_id>, upload:<id> or local file")
    p_sf.add_argument("--timestamp-sec", type=float, default=None)
    p_sf.add_argument("--ratio", type=float, default=0.5)
    p_sf.add_argument("--frame-id", default="")
    p_sf.add_argument("--label", default="")

    p_up_add = sub.add_parser("upload-add")
    p_up_add.add_argument("--path", required=True)
    p_up_add.add_argument("--filename", default="")
    p_up_add.add_argument("--role-tag", default="参考素材")
    p_up_add.add_argument("--note", default="")
    p_up_add.add_argument("--mime", default="")
    p_up_add.add_argument("--conversation-id", default="")

    p_up_list = sub.add_parser("upload-list")
    p_up_list.add_argument("--conversation-id", default="")

    p_up_del = sub.add_parser("upload-delete")
    p_up_del.add_argument("--upload-id", required=True)
    p_up_del.add_argument("--conversation-id", default="")

    p_patch = sub.add_parser("plan-patch")
    p_patch.add_argument("--run-id", required=True)
    p_patch.add_argument("--stage", required=True)
    p_patch.add_argument("--payload-json", required=True)

    p_storyboard_replace = sub.add_parser("plan-storyboard-replace")
    p_storyboard_replace.add_argument("--run-id", required=True)
    p_storyboard_replace.add_argument("--payload-json", required=True)

    p_prep = sub.add_parser("media-preprocess")
    p_prep.add_argument("--run-id", required=True)
    p_prep.add_argument("--shots", default="")
    p_prep.add_argument("--upload", action="store_true")
    p_prep.add_argument("--project", default="")
    p_prep.add_argument("--dry-run", action="store_true")

    p_gen = sub.add_parser("run-generation")
    p_gen.add_argument("--run-id", required=True)
    p_gen.add_argument("--phase", default="smoke", choices=["design", "smoke", "batch", "repair"])
    p_gen.add_argument("--shots", default="")
    p_gen.add_argument("--confirmed", action="store_true")
    p_gen.add_argument("--dry-run", action="store_true")
    p_gen.add_argument("--project", default="")
    p_gen.add_argument("--max-concurrency", type=int, default=3)

    p_qc = sub.add_parser("extract-qc")
    p_qc.add_argument("--run-id", required=True)
    p_qc.add_argument("--shots", default="")

    p_vread = sub.add_parser("video-read")
    p_vread.add_argument("--source", required=True)
    p_vread.add_argument("--run-id", default="")
    p_vread.add_argument("--mode", default="qc_audit", choices=["qc_audit", "understand", "compare"])
    p_vread.add_argument("--focus", default="")
    p_vread.add_argument("--source-kind", default="auto", choices=["auto", "generated", "source"])
    p_vread.add_argument("--no-refs", action="store_true")
    p_vread.add_argument("--provider", default="")
    p_vread.add_argument("--expected-character-count", type=int, default=None)
    p_vread.add_argument("--offline-only", action="store_true")

    p_post = sub.add_parser("post-assemble")
    p_post.add_argument("--run-id", required=True)
    p_post.add_argument("--editing-preset", default="")
    p_post.add_argument("--bgm", default="")
    p_post.add_argument("--hook-title", default="")
    p_post.add_argument("--resolution", default="", choices=["", "480p", "720p", "1080p"])
    p_post.add_argument("--fallback-source", action="store_true")

    p_audio = sub.add_parser("post-audio-preflight")
    p_audio.add_argument("--run-id", required=True)
    p_audio.add_argument("--workspace-index", required=True)

    p_ectx = sub.add_parser("edit-context")
    p_ectx.add_argument("--run-id", default="")
    p_ectx.add_argument("--upload-id", action="append", default=[])
    p_ectx.add_argument("--workspace-index", default="")

    args = parser.parse_args()

    try:
        if args.cmd == "catalog-search":
            types = [t.strip() for t in args.types.split(",") if t.strip()]
            if os.getenv("XIAOBAI_SERVICE") == "edit-cli":
                from shared.catalog_service import search
                _emit(search(args.query,types,_load_json_arg(args.filters_json),args.top_k))
            else:
                _emit(LocalCatalogProvider().search(query=args.query,entity_types=types,
                    filters=_load_json_arg(args.filters_json),top_k=args.top_k,
                    include_distractors=args.include_distractors))
        elif args.cmd == "catalog-get":
            if os.getenv("XIAOBAI_SERVICE") == "edit-cli":
                from shared.catalog_service import get
                _emit(get(args.type,args.id))
            else:_emit(LocalCatalogProvider().get(args.type,args.id))
        elif args.cmd == 'gate-resolve':
            from .gate_resolver import resolve_assets
            _emit(resolve_assets(json.loads(args.spec_json), conversation_id=args.conversation_id))
        elif args.cmd == "reference-discover":
            _emit(
                discover_reference(
                    query=args.query,
                    url=args.url,
                    scope=args.scope,
                    context_hint=args.context_hint,
                    max_candidates=args.max_candidates,
                    task_type=args.task_type, preferred_sites=_load_json_arg(args.preferred_sites), page=args.page,
                )
            )
        elif args.cmd == 'image-search':
            from core.image_search import search_images
            _emit(search_images(
                query=args.query, task_type=args.task_type, aspect_hint=args.aspect_hint, style_hint=args.style_hint,
                preferred_sites=_load_json_arg(args.preferred_sites), page=args.page,
                exclude_tokens=_load_json_arg(args.exclude_tokens), limit=args.limit,
                exclude_keywords=_load_json_arg(args.exclude_keywords),
                enable_site_guided=args.enable_site_guided == 'true', enable_vlm_filter=args.enable_vlm_filter == 'true',
            ))
        elif args.cmd == "reference-analyze":
            from core.video_analysis_protocol import control_file
            control = control_file(args.prepared_input) if args.prepared_input else {}
            ref_id=args.ref_id
            if args.asset_path:
                uploaded=register_upload_file(args.asset_path,filename=Path(args.asset_path).name,role_tag='参考视频',
                                              conversation_id=args.conversation_id)
                ref_id='upload:'+uploaded['upload_id']
            if args.prepare_only:
                if not args.user_confirmed:raise ValueError('视频准备需要原用户确认')
                from core.web_research import prepare_reference_source
                _emit(prepare_reference_source(ref_id,start_sec=args.start_sec,end_sec=args.end_sec))
            else:_emit(
                analyze_confirmed_reference(
                    ref_id=ref_id,
                    user_confirmed=bool(args.user_confirmed),
                    creative_goal=args.creative_goal,
                    max_shots=args.max_shots,
                    start_sec=args.start_sec,
                    end_sec=args.end_sec,
                    prepared=control.get('prepared'), profile=control.get('profile',''),
                    video_recommendation=control.get('video_recommendation'),
                    focus=control.get('focus',''), model_call_limit=control.get('model_call_limit'),
                )
            )
        elif args.cmd == 'video-analysis-query':
            from core.video_analysis_protocol import query_file
            _emit(query_file(args.input))
        elif args.cmd == "editing-presets":
            if os.getenv("XIAOBAI_SERVICE") == "edit-cli":
                from shared.catalog_service import presets
                _emit(presets(args.category or None))
            else:_emit(LocalCatalogProvider().list_editing_presets(args.category or None))
        elif args.cmd == "template-import":
            from core.template_importer import import_template_package
            _emit(
                import_template_package(
                    args.source,
                    overwrite=not args.no_overwrite,
                    include_raw_archives=args.include_raw_archives,
                    auto_upgrade_v3=not args.no_upgrade_v3,
                    use_llm=not args.no_llm,
                )
            )
        elif args.cmd == "template-upgrade":
            from core.template_upgrader import upgrade_blueprint_to_v3
            _emit(
                upgrade_blueprint_to_v3(
                    args.source,
                    use_llm=not args.no_llm,
                    force=args.force,
                )
            )
        elif args.cmd == "auth-status":
            _emit(check_updream_auth())
        elif args.cmd == "project-init":
            _emit(create_updream_project(name=args.name or None))
        elif args.cmd == "project-rename":
            _emit(rename_updream_project(project_id=args.project, name=args.name))
        elif args.cmd == "run-list":
            _emit(list_runs())
        elif args.cmd == "run-get":
            state = load_run_state(args.run_id)
            # Budget is a derived estimate from the bound pricing policy, not
            # an authoritative receipt or a permanently valid cached quote.
            state['budget'] = estimate_plan_credits(state)
            _emit(state)
        elif args.cmd == "run-view":
            available=None
            if args.workspace_index:
                from core.loader import WORKSPACE_ROOT
                names=set(json.loads(Path(args.workspace_index).read_text()))
                def available(value):
                    if not value:return False
                    path=Path(value)
                    if path.is_relative_to(WORKSPACE_ROOT):return path.relative_to(WORKSPACE_ROOT).as_posix() in names
                    return path.is_file()
            _emit(build_ui_view(load_run_state(args.run_id),available))
        elif args.cmd == "working-memory":
            _emit(build_working_memory(args.run_id))
        elif args.cmd == "plan-authorize":
            sids = [s.strip() for s in args.shots.split(",") if s.strip()] or None
            _emit(authorize_run_generation(args.run_id, scope=args.scope, shot_ids=sids, plan_version=args.plan_version))
        elif args.cmd == "storyboard-protocol":
            from core.storyboard_director import protocol_file
            _emit(protocol_file(args.action, Path(args.input)))
        elif args.cmd == 'scriptwriter-protocol':
            from core.script_writer import protocol_file
            _emit(protocol_file(args.action, Path(args.input)))
        elif args.cmd == "plan-init":
            en_aud = True if args.enable_audio == "true" else (False if args.enable_audio == "false" else None)
            segs = json.loads(args.segments_json) if args.segments_json else None
            from core.plan_storyboards import load_inputs
            board = load_inputs(args.plan_storyboards,args.conversation_id) if args.plan_storyboards else {}
            artifact = board.get('artifact',{})
            sc_shots = json.loads(args.script_shots_json) if args.script_shots_json else artifact.get('script_shots')
            if board and sc_shots and args.max_shots and args.max_shots < len(sc_shots):
                raise ValueError('最大镜头数不能裁剪已提交的分镜')
            state = init_run_plan(
                blueprint_id=args.blueprint,
                variant_id=args.variant,
                slot_args=_load_json_arg(args.slots_json),
                topic=args.topic,
                resolution=args.resolution,
                style_id=args.style_id,
                editing_preset_id=args.editing_preset,
                budget_cap=args.budget_cap,
                low_credit=args.low_credit,
                max_shots=args.max_shots or None,
                hook_title=args.hook_title,
                custom_refs=json.loads(args.custom_refs_json) if args.custom_refs_json else [],
                aspect_ratio=args.aspect_ratio,
                enable_audio=en_aud,
                segments=board.get('segments',segs),
                world_anchor_segment=args.world_anchor_segment or None,
                updream_project_id=args.project,
                updream_project_url=args.project_url,
                updream_project_name=args.project_name,
                conversation_id=args.conversation_id,
                research_ref_id=args.research_ref_id,
                script_shots=sc_shots,
                script_doc=json.loads(args.script_doc_json) if args.script_doc_json else artifact.get('script_doc'),
                staging_bible=json.loads(args.staging_bible_json) if args.staging_bible_json else artifact.get('staging_bible'),
                hero_smoke_shot=args.hero_smoke_shot,
                generation_settings=json.loads(args.generation_settings_json) if args.generation_settings_json else None,
                _persist='identity' not in board,
            )
            if 'identity' in board:
                from core.orchestrator import save_run_state
                state.update(board['identity'])
                save_run_state(state)
            _emit_plan(state)
        elif args.cmd == "extract-style-frame":
            _emit(
                extract_run_style_frame(
                    run_id=args.run_id,
                    source=args.source,
                    timestamp_sec=args.timestamp_sec,
                    ratio=args.ratio,
                    frame_id=args.frame_id or None,
                    label=args.label or None,
                )
            )
        elif args.cmd == "upload-add":
            _emit(
                register_upload_file(
                    src_path=args.path,
                    filename=args.filename or None,
                    role_tag=args.role_tag,
                    note=args.note,
                    mime_hint=args.mime,
                    conversation_id=args.conversation_id,
                )
            )
        elif args.cmd == "upload-list":
            _emit(list_uploads(conversation_id=args.conversation_id or None))
        elif args.cmd == "upload-delete":
            _emit(
                {
                    "deleted": delete_upload(args.upload_id, conversation_id=args.conversation_id or None),
                    "upload_id": args.upload_id,
                }
            )
        elif args.cmd == "plan-patch":
            from core.catalog_adoptions import compile_patch
            payload = _load_json_arg(args.payload_json)
            state, adoptions = compile_patch(args.run_id, args.stage, payload)
            _emit_plan(state,catalog_adoptions=adoptions)
        elif args.cmd == "plan-storyboard-replace":
            from core.orchestrator import replace_storyboard_revision
            _emit_plan(replace_storyboard_revision(args.run_id, _load_json_arg(args.payload_json)),catalog_adoptions=[])
        elif args.cmd == "media-preprocess":
            shots = [s.strip() for s in args.shots.split(",") if s.strip()] or None
            _emit(
                preprocess_run_media(
                    run_id=args.run_id,
                    shot_ids=shots,
                    upload=args.upload,
                    project_id=args.project or None,
                    dry_run=args.dry_run,
                )
            )
        elif args.cmd == "run-generation":
            shots = [s.strip() for s in args.shots.split(",") if s.strip()] or None
            _emit(
                run_generation(
                    run_id=args.run_id,
                    phase=args.phase,
                    shot_ids=shots,
                    confirmed=args.confirmed,
                    dry_run=args.dry_run,
                    project_id=args.project or None,
                    max_concurrency=args.max_concurrency,
                )
            )
        elif args.cmd == "extract-qc":
            shots = [s.strip() for s in args.shots.split(",") if s.strip()] or None
            _emit(extract_qc_sheet(args.run_id, shot_ids=shots))
        elif args.cmd == "video-read":
            _emit(
                read_video(
                    source=args.source,
                    run_id=args.run_id or None,
                    mode=args.mode,
                    focus=args.focus or None,
                    source_kind=args.source_kind,
                    include_refs=not args.no_refs,
                    provider=args.provider or "auto",
                    expected_character_count=args.expected_character_count,
                    offline_fallback=args.offline_only,
                )
            )
        elif args.cmd == "post-audio-preflight":
            _emit(post_audio_preflight(args.run_id, args.workspace_index))
        elif args.cmd == "post-assemble":
            _emit(
                post_assemble(
                    run_id=args.run_id,
                    editing_preset_id=args.editing_preset or None,
                    bgm_override=args.bgm or None,
                    hook_title=args.hook_title or None,
                    profile_resolution=args.resolution or None,
                    fallback_to_source_clips=args.fallback_source,
                )
            )
        elif args.cmd == "edit-context":
            index=json.loads(Path(args.workspace_index).read_text()) if args.workspace_index else None
            _emit(build_edit_context(run_id=args.run_id or None,upload_ids=args.upload_id,workspace_index=index))
    except OperationError as exc:
        _emit({**exc.failure.public(),"type":"OperationError"},ok=False)
        sys.exit(1)
    except Exception as exc:
        frames=[{'file':Path(frame.f_code.co_filename).name,'function':frame.f_code.co_name,'line':line}
                for frame,line in deque(traceback.walk_tb(exc.__traceback__),maxlen=8)]
        _emit({"message": str(exc)[:4096], "type": type(exc).__name__, "frames":frames}, ok=False)
        sys.exit(1)


if __name__ == "__main__":
    main()
