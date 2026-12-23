from shared.error_diagnostics import exception_details
import codecs
import json
import re
import tempfile
from time import monotonic,time
from threading import Lock
from pathlib import Path

import template_original
import media_tools
from shared import db, edit_runtime, sandbox_agents, turns, telemetry as obs
from shared.runtime_config import value as configured
from shared import direct_channel, direct_design, direct_video_refs
from shared.business import MEDIA, checked_id, options, run_cli, run_id
from shared.errors import Failure, OperationError, MediaPlanBusy, WorkspaceChanged, from_exception, safe_reason
from shared.documents import DOCUMENT_TYPES, parse
from shared.discovery_contract import IMAGE_TASK_TYPES, TASK_TYPES, MAX_RESULTS, MAX_REFERENCE_RESULTS, MAX_PAGE, MAX_SITES, MAX_EXCLUSIONS, MAX_EXCLUDE_KEYWORDS, MAX_KEYWORD_LENGTH
from shared.interactions import MAX_OPTIONS, OPTION_SCHEMA
from shared.script_contract import SUMMARY_SCHEMA
from shared.script_edits import WRITER_VIDEO_SPECS
from shared.objects import ObjectStore, public
from shared.settings import MAX_INPUT_FILES
from shared.task_contract import SUBMISSION_FIELDS, SUBMISSION_GUIDE
from shared.vision import recognize
from shared.workspace import asset_filename, file_info, hydrate_named, metadata, read_state, references, workspace_key

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
NUMBER = {"type":"number"}
BOOLEAN = {"type": "boolean"}
OBJECT = {"type": "object"}
IDS = {"type": "array", "items": STRING}
SEARCH_FIELDS = {
    "subject": {"type":"string","maxLength":80,"description":"重查沿用，保留作品限定。"},
    "query": {"type": "string", "maxLength": 1000},
    "preferred_sites": {"type": "array", "maxItems": MAX_SITES,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                        "description": "公开站点名或网页地址，不含用户名、密码、查询参数或片段。"},
    "page": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE, "default": 1,
             "description": "新词重置 page=1，同词按返回的下一页。多源部分失败先说明返回的 user_message。"},
}
PHASE = {"enum": ["design", "smoke", "batch", "repair", "post"]}
REPORT_STAGES = {
    "understanding": "正在梳理你的需求",
    "finding_references": "正在查找创作参考",
    "reviewing_assets": "正在查看参考素材",
    "planning": "正在整理创作方案",
    "storyboarding": "正在设计分镜",
    "revising": "正在调整方案",
    "checking_results": "正在核对生成结果",
}
TOOL_STAGES = {
    "deliver_original": "正在保存参考视频原文件",
    "asset_list": "正在读取对话素材清单",
    "read_file": "正在打开文件",
    "workspace_list": "正在读取工作区文件清单",
    "edit_context": "正在读取剪辑素材和环境信息",
    "agent_edit": "正在准备自定义处理",
    "job_status": "正在查询后台任务",
}
RUN = {"run_id": STRING}
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
                   ".srt", ".vtt", ".ass", ".log", ".xml", ".snapshot"}
READ_BYTES = 16 * 1024
TURN_BLOCKING_ERRORS = {"material_view_access_denied","material_reference_unbound","material_path_conflict",
                        "material_runtime_dependencies_unavailable","sandbox_retry_requires_user"}
CORRECTABLE_TOOL_ERRORS={"invalid_input"}
TRANSIENT_TOOL_ERRORS={"catalog_busy","catalog_unavailable","database_unavailable","state_service_unavailable","vision_busy","vision_failed","vision_timeout"}
SHOT_INPUT = {"type": "object", "properties": {
    **{key: STRING for key in ('shot_id', 'title', 'prompt', 'visual_action', 'speaker', 'dialogue', 'voice_direction')},
    'duration_sec': NUMBER,
    'enable_audio': BOOLEAN,
    'dialogue_mode': {'enum': ['spoken', 'inner_monologue', 'voiceover', 'none'],
                      'description': 'none 无对白，可配乐或环境音。其余须台词。'},
    'present_slots': {**IDS, 'maxItems': 100, 'description': '出镜 slots；[] 空镜，省略全员。画外音另填。'},
    **{key: {'type': ['boolean', 'null']} for key in ('native_bgm', 'native_subtitles', 'requires_source_video')},
}, "additionalProperties": True}
PLAN = {"blueprint": STRING, "variant": STRING,
        "send_original_clip_audio": {**BOOLEAN, "description": "仅已核实的模板路线，同意完整音轨外发后新建传 true，静音输出。"},
        "slots": {**OBJECT, "description": "槽位对象，勿用数组。原创 {主角:{name,adhoc:true,appearance}}。库内填已选完整 ref_token 字符串 char:角色ID#造型，禁展示名或选项 id。外图 {research_img:已选 research_img:图片ID,name:角色名}。上传 {asset_id:附件ID,name:角色名} 并列入 asset_ids。核实单人纯底高清无水印同风格非封面才可 direct_use_verified。"},
        "topic": STRING,
        "resolution": {"type": "string", "enum": ["480p", "720p", "1080p"],
                       "description": "省略沿用计划默认，不转换写法。"},
        "style_id": STRING, "editing_preset": STRING, "max_shots": INTEGER, "hook_title": STRING,
        "aspect_ratio": STRING, "enable_audio": BOOLEAN, "segments": {"type":"array", "maxItems":100, "items":OBJECT,
            "description":"每段可传 blueprint_id、topic、slots 和本会话分镜编号及版本。"}, "asset_ids": IDS,
        "script_shots": {"type":"array", "maxItems":100, "items":SHOT_INPUT}, "script_doc": SUMMARY_SCHEMA, "hero_smoke_shot": STRING, "research_ref_id": STRING,
        "staging_bible": OBJECT, "storyboard_task_id": STRING, "storyboard_revision": INTEGER}
GEN = {**RUN, "phase": PHASE, "shot_ids": IDS}
INPUT_REFS = {"type": "array", "items": {"type": "object", "properties": {"ref": STRING, "role": STRING},
              "required": ["ref"], "additionalProperties": False}}
TASK = {
    "title": STRING, "instruction": STRING, "input_mode": {"enum": ["none", "selected"]},
    "result_mode": {"enum": ["text", "files"], "description": "text 正文，files 文件。"},
    "expected_artifacts": {**IDS, "maxItems": 32,
        "description": "files 列 1–32 个文件名，长 1–120 字符，禁目录、空白、前导点，忽略大小写去重。"},
    "input_refs": INPUT_REFS, **RUN, "upload_ids": IDS, "workspace_paths": IDS, "continue_after": BOOLEAN,
}


def schema(name, description, properties, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(required), "additionalProperties": False}}


SCHEMAS = [
    *media_tools.schemas(schema),
    schema('ask_user', '发卡停等。纯文字澄清用 clarify_choice/text，省略 ref_token。图/视频必填实际 ref_token，禁止传 cover_ref_token。catalog_assets 默认 image/multi，单造型只列该项，逐个复制 catalog_get 的 ref_token。design_review 传 run_id、image，单张也用 selection_mode=multi，设计去重，ref_token=design:编号，禁用 asset:，用户确认或明确跳过才申请视频。剧本用 run_id 或原稿 script_task_id、script_version，不混用、不授权付费。换批按原卡 refresh_of、expected_revision。',
           {'gate_type': {'enum': ['catalog_assets','reference_select','style_select','script_confirm','clarify_choice','design_review']},
            'title': {'type':'string','minLength':1,'maxLength':160},
            'description': {'type':'string','maxLength':2000},
            'media_modality': {'enum':['text','image','video','script']},
            'selection_mode': {'enum':['single','multi','confirm']},
            'options': {'type':'array','maxItems':MAX_OPTIONS,'items':OPTION_SCHEMA,
                        'description':'非剧本卡必填1–12项。每项必填 id、label。纯文字省略 ref_token。'},
            'allow_custom': BOOLEAN,
            'allow_upload': {'type':'boolean','description':'上传任意附件须 allow_custom=true。'},
            'allow_refresh': BOOLEAN,
            'run_id': {**STRING, 'description':'换批时省略，自动继承原卡。'},
            'script_task_id': STRING, 'script_version': INTEGER,
            'refresh_of': STRING, 'expected_revision': INTEGER,
            'parallel': {'type':'array','items':OBJECT,'minItems':1,'maxItems':3,
                         'description':'多个独立问题一次发齐，附加 1–3 张不同标题的卡，总计最多 12 项。'},
            'research_group_id': {'type':'string','description':'按 research_groups 的 group_id 分卡。'}}, ['gate_type','title']),
    schema("report_progress", "长任务开始和切换阶段时报告进度。",
           {"stage": {"enum": list(REPORT_STAGES)}}, ["stage"]),
    schema("catalog_search", "检索视频模板、角色、小队和剪辑预设，返回系统 ID。",
           {"query": STRING, "types": IDS, "top_k": INTEGER}, ["query"]),
    schema("catalog_get", '默认造型复制 ref_token，其他复制 style_variants 对应令牌，勿拼 ID。有画风预览用 style:ID，否则文本卡。',
           {"type": {"enum": ["blueprint", "character", "style", "editing_preset"]}, "id": STRING}, ["type", "id"]),
    schema("editing_presets", "列出剪辑预设。", {"category": STRING}),
    schema("image_search", "按用途搜图，新词 page=1。异步完成后用 ask_user 展示候选。",
           {**SEARCH_FIELDS, "query": {**SEARCH_FIELDS["query"], "minLength": 1},
            "task_type": {"enum": list(IMAGE_TASK_TYPES)},
            "aspect_hint": {"enum": ["any", "portrait", "landscape", "square"]},
            "style_hint": {"enum": ["any", "anime", "illustration", "photo", "transparent"]},
            "exclude_keywords": {"type": "array", "maxItems": MAX_EXCLUDE_KEYWORDS,
                                 "description": "标题、文件名、网址排除词，换批保留。引用填 exclude_tokens。",
                                 "items": {"type": "string", "minLength": 1, "maxLength": MAX_KEYWORD_LENGTH}},
            "exclude_tokens": {"type": "array", "maxItems": MAX_EXCLUSIONS,
                               "items": {"type": "string", "pattern": "^(?:research_img:[0-9a-f]{12}|[0-9a-f]{40})$"}},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "default": 4},
            "enable_site_guided": BOOLEAN, "enable_vlm_filter": BOOLEAN}, ["query"]),
    schema("reference_discover", '原片、角色分查，缺项或指定才联网。热梗 bilibili，跨站 web，陌生角色 character。传 query 或 url。视频候选须展示确认后分析。',
           {**SEARCH_FIELDS, "url": {"type": "string", "maxLength": 2048},
            "scope": {"enum": ["auto", "bilibili", "moegirl", "character", "web"]},
            "context_hint": {"type": "string", "maxLength": 1000},
            "max_candidates": {"type": "integer", "minimum": 1, "maximum": MAX_REFERENCE_RESULTS, "default": 3},
            "probe": {"type":"boolean","description":"仅查证，不阻塞立项。采用须按组展示并确认。"}, "direct_analyze": BOOLEAN, "task_type": {"enum": ["", *TASK_TYPES]}}),
    schema("reference_analyze", "分析用户已经明确确认的参考候选并生成结构化分镜。必须来自后续用户消息或视频参考选择卡片的实际选项；user_confirmed 本身不构成授权。",
           {"ref_id":STRING,"asset_id":STRING,"user_confirmed":BOOLEAN,"creative_goal":STRING,"max_shots":INTEGER,"start_sec":NUMBER,"end_sec":NUMBER},["user_confirmed"]),
    schema('video_analysis_a2a', '拆镜 create 传 asset_id 或 ref_id、user_confirmed=true，问题写 creative_goal，可加 max_shots。get 读 task_id。query 传 question，授权 refine 传起止秒及 focus，二者与 cancel 都带 task_id、expected_revision。勿重发。',
           {'action':{'enum':['create','get','query','refine','cancel']},'task_id':STRING,'revision':INTEGER,
            'expected_revision':INTEGER,'ref_id':STRING,'asset_id':STRING,'user_confirmed':BOOLEAN,
            'creative_goal':STRING,'max_shots':INTEGER,'start_sec':NUMBER,'end_sec':NUMBER,
            'question':STRING,'focus':STRING},['action']),
    schema("director_storyboard_a2a", "多人／长段／自由分镜每次一步。原创分镜只传 action=create、文本 brief 和 context 对象，画幅、时长、镜头数等条件放 context 内；可选 reference_images（每项仅 asset_id 或 path）。编剧稿改传 script_task_id、script_version，省略 context。反问先查上下文再 ask_user。完成后按回执绑定，传 storyboard_task_id、storyboard_revision。plan_init 必须省略 script_shots、script_doc、staging_bible，包括 null、空对象和空数组；plan_patch 修订必须使用 stage=\"script\"、payload={}，其他修改单独提交。结果未知禁重建重发。",
           {"action": {"enum": ["create", "reply", "revise", "get"]}, "task_id": STRING,
            "expected_revision": INTEGER, "brief": STRING, "message": STRING, "answers": OBJECT,
            "feedback": STRING, "context": OBJECT, "script_task_id": STRING, "script_version": INTEGER,
            "reference_images": {
                "type": "array", "maxItems": 4,
                "description": "仅 create，至多 4 张非空图，各 ≤8 MiB，勿传整条记录。",
                "items": {"type": "object", "minProperties": 1, "maxProperties": 1,
                          "additionalProperties": False,
                          "properties": {
                              "asset_id": {"type": "string", "minLength": 1,
                                           "description": "当前对话 asset_list 返回的图片 id"},
                              "path": {"type": "string", "minLength": 1,
                                       "description": "当前 workspace_list 返回的图片相对路径"}}}}}, ["action"]),
    schema('script_writer_a2a', '编剧不产媒体。create 用 brief，reply 补答，revise 用 feedback，局改加 editable_line_ids。edit 免模型，二选一：dialogue_edits 改词或 script_edits 改 title/concept_direction/highlights、dialogue_ops。op=update/delete/insert 绑定 line_id，新增用原 scene_id、新唯一 line_id、text、原角色 slot_id、delivery（spoken/voiceover/inner_monologue）。to_video 传 video_specs。修改带 task_id、expected_revision。get 读当前或指定 artifact_version。只问主导演，结果未知禁重建重发。',
           {'action': {'enum': ['create', 'reply', 'revise', 'edit', 'to_video', 'get']},
            'task_id': STRING, 'expected_revision': INTEGER, 'artifact_version': INTEGER,
            'brief': {**OBJECT, 'description': '旧作改稿仅传 run_id、plan_version、intent。新作 intent 原需求，production_mode=script/video，needs_storyboard 布尔。must_keep 逐字列站位、谁对谁做什么、先后与声音要求，must_avoid 列禁项。原词 locked_dialogue:[{slot_id,text,delivery?}]。'},
            'message': STRING, 'answers': OBJECT, 'feedback': STRING,
            'editable_line_ids': {'type': 'array', 'items': STRING, 'maxItems': 1024},
            'dialogue_edits': {'type': 'array', 'maxItems': 1024, 'items': {
                'type': 'object', 'properties': {'line_id': STRING, 'text': STRING},
                'required': ['line_id', 'text'], 'additionalProperties': False}},
            'script_edits': OBJECT, 'video_specs': WRITER_VIDEO_SPECS}, ['action']),
    schema("plan_init", "topic 立项，asset_ids 选附件。独立分镜照 present_slots 绑定。编剧稿仅绑 required_asset_slots，列表为空时省略 slots。手写 script_doc 概要、script_shots 分镜，禁止自确认。定稿传 storyboard_task_id、storyboard_revision，必须省略 script_shots、script_doc、staging_bible，包括 null、空对象和空数组。其他修改单独提交。混编分段引用，顶层仅补无任务自由段，全片重确认。",
           PLAN),
    schema("plan_patch", '定妆 stage=add_ref_image，payload={design_id,title,role_tag:角色名,prompt,bind_to_shots:[镜头ID]}。bind_uploads 直连视频必传 shot_ids，普通传 asset_ids，普通音频必填 audio_role，角色干声 voice 可选 shot_ids，背景音乐 bgm 全片一条。设计图单张静态图片用 payload.source_refs=[{asset_id:本对话附件ID}]，禁链接和上传编号。格式错误不代表丢失。char: 须已选。视频 21:9 等按所选通道可售规格校验，不支持须说明，禁改选。保留画风不免多外角定妆。勿自行启用 allow_raw_research_characters。分镜修订传 storyboard_task_id、storyboard_revision，stage="script"、payload={}，必须省略 script_shots、script_doc、staging_bible，包括 null、空对象和空数组。其他修改单独提交。',
           {**RUN, "stage": STRING, "payload": OBJECT, "script_version": STRING,
            "storyboard_task_id": STRING, "storyboard_revision": INTEGER}, ["run_id", "stage", "payload"]),
    schema("run_list", "列出本对话计划。", {}),
    schema("run_get", "读取计划、镜头状态、费用概览和产物。", RUN),
    schema("asset_list", "列素材与下载地址，after 续 next_cursor。", {"after": STRING,"limit": INTEGER}),
    schema("read_file", '限对话文本、PDF、Word 和识图。asset_id 或 path，next_offset 续读。PDF 可指定 page，图片填 question。已知清单首传 image_batch，仍逐张识别。',
           {"asset_id": STRING, "path": STRING, "offset": INTEGER, "question": STRING, "page": INTEGER,
            "image_batch": {"type":"array","items":{"type":"object","properties":{"asset_id":STRING,"path":STRING},"additionalProperties":False}}}),
    schema("workspace_list", '查文件路径和大小。',
           {"prefix": STRING, "after": STRING, "limit": INTEGER}),
    schema("edit_context", '取输入引用，按 contract 传 run_sandbox_task.input_refs。', RUN),
    schema("request_approval", "图、视频分开确认和返修。图可先做，shot_ids 用 design_id；视频和合片先确认剧本。post 仅整片，省略 shot_ids。",
           {**GEN, "summary": STRING}, ["run_id", "phase", "summary"]),
    schema("run_generation", "提交异步生成，必须有对应用户确认。dry_run 只预览。",
           {**GEN, "approval_id": STRING, "dry_run": BOOLEAN}, ["run_id", "phase"]),
    schema("post_assemble", "异步按计划合片及混音，返回任务号。",
           {**RUN, "editing_preset": STRING,
            "resolution": {"type": "string", "enum": ["480p", "720p", "1080p"],
                           "description": "省略沿用合片配置，不转换写法。"},
            "hook_title": STRING,
            "fallback_source": BOOLEAN,"approval_id":STRING}, ["run_id"]),
    schema("extract_qc", '异步抽帧或验图，shot_ids 可填设计编号。优先于沙箱。', {**RUN, "shot_ids": IDS}, ["run_id"]),
    schema("media_preprocess", "异步前置媒体预处理。", {**RUN, "shot_ids": IDS}, ["run_id"]),
    schema("extract_style_frame", "异步从原片或镜头提取可复用的画风参考帧。", {**RUN,"source":STRING,"timestamp_sec":NUMBER,"ratio":NUMBER,"frame_id":STRING,"label":STRING},["run_id","source"]),
    schema("video_read", "按 asset_id、workspace_list 返回的 path 或镜头 source 异步读取一个视频。",
           {**RUN, "asset_id": STRING, "path": STRING, "source": STRING,
            "mode": {"enum": ["qc_audit", "understand", "compare"]},"expected_character_count":INTEGER}),
    schema("run_sandbox_task", SUBMISSION_GUIDE + "仅限无专用工具的处理。仅结果卡已完整回答且无需验收才 continue_after=false。", TASK, SUBMISSION_FIELDS),
    schema("update_sandbox_task", "按用户要求修改任务。", {"job_id": STRING, "instruction": STRING, "upload_ids": IDS, "workspace_paths": IDS, "input_refs": INPUT_REFS, "result_mode": {"enum": ["text", "files"]}, "expected_artifacts": IDS}, ["job_id", "instruction"]),
    schema("cancel_sandbox_task", "按用户要求取消。cancelling 只表示请求已登记，须等待终态；不保证上游停止或费用退回。", {"job_id": STRING}, ["job_id"]),
    schema("job_status", "查询本对话异步任务的状态。", {"job_id": STRING}, ["job_id"]),
    schema("cancel_job", "请求取消当前对话的后台生成、分析、合片或剪辑任务。cancelling 只表示请求已登记，须等待终态；不保证上游停止或费用退回。", {"job_id":STRING},["job_id"]),
]
if template_original.enabled():
    SCHEMAS.append(schema('deliver_original', '本轮 catalog_get 后按需直发原片。',
                          {'blueprint_id': STRING}, ['blueprint_id']))
    ask_schema = next(tool for tool in SCHEMAS if tool['name'] == 'ask_user')
    ask_schema['inputSchema']['properties']['original_blueprint_id'] = {
        'type':'string', 'description':'单选文字 clarify_choice 追加可用原片。'}
BY_NAME = {tool["name"]: tool["inputSchema"] for tool in SCHEMAS}


def validate(name, args):
    schema = BY_NAME.get(name)
    if schema is None:
        raise ValueError("该工具不可用；自定义处理请使用 run_sandbox_task 交给沙箱 Agent")
    missing = set(schema["required"]) - set(args)
    if missing:
        raise ValueError("缺少工具参数：" + "、".join(sorted(missing)))
    for index, key in enumerate(args, 1):
        if key not in schema["properties"]:
            # Unknown keys may themselves contain arbitrary text or credentials.
            fields = "、".join(schema["properties"])
            raise ValueError(f"{name} 第 {index} 个顶层参数不受支持，请移除或修正。允许的参数为 {fields}")
    types = {"array": list, "object": dict, "string": str, "integer": int, "boolean": bool,"number":(int,float)}
    if len(json.dumps(args, ensure_ascii=False)) > 160000:
        raise ValueError("工具参数过大")
    for key, value in args.items():
        definition = schema["properties"][key]
        expected = definition.get("type")
        if expected and (type(value) not in types[expected] if isinstance(types[expected],tuple) else type(value) is not types[expected]):
            raise ValueError(f"{key} 类型无效")
        if "enum" in definition and value not in definition["enum"]:
            allowed = "、".join(json.dumps(option, ensure_ascii=False) for option in definition["enum"])
            raise ValueError(f"{key} 选项无效；可选值：{allowed}")
        if expected == "array" and "items" in definition and any(type(item) is not types[definition["items"].get("type","string")] for item in value):
            raise ValueError(f"{key} 元素类型无效")


def _character_options(result, pack):
    """Only advertise exact card tokens from the version loaded for this turn."""
    from shared.catalog_selection import MAX_VARIANTS, parse

    if result.get('pack_id') != pack or result.get('id') != pack:
        raise ValueError('角色详情未绑定准确角色，请重新核对素材')
    if result.get('is_index_only'):
        return {k: v for k, v in result.items() if k != 'ref_token'}
    variants = result.get('style_variants') or []
    if (not isinstance(variants, list) or len(variants) > MAX_VARIANTS
            or any(type(row) is not dict or type(row.get('variant_id')) is not str for row in variants)):
        raise ValueError('角色造型列表超过确认范围')

    def token(variant):
        ref = f'char:{pack}#{variant}'
        if parse(ref) != (pack, variant):
            raise ValueError('角色造型编号无效')
        return ref

    return dict(result, ref_token=token('default'),
                style_variants=[dict(row, ref_token=token(row['variant_id'])) for row in variants])


def cancellation_result(status):
    status = status or "closed"
    messages = {
        "cancelling": "已登记取消请求，任务尚未结束",
        "cancelled": "任务已取消",
        "completed": "任务已经完成",
        "failed": "任务已经失败",
        "closed": "没有可取消的任务",
    }
    if status == "cancelling":
        guidance = ("已提交的外部任务可能仍在执行并产生费用。等待原任务的终态通知，"
                    "不能宣称已停止、已止损或已退款；不要重复取消或循环查询等待。"
                    "原任务结束前不要修改其方案或重提，后续生成仍遵循原确认与授权规则。")
    elif status in {"completed", "failed"}:
        guidance = "本次取消未改变原结果。取消请求不证明上游未扣费或已退款，不构成重新提交的授权。"
    else:
        guidance = "只按返回状态说明结果；取消不证明上游停止执行、未扣费或已退款，不构成重新提交的授权。"
    return {"status": status, "message": messages[status], "guidance": guidance}


def _refresh_spec(source, request, args):
    """Bind only the current trusted input, never an inferred latest card."""
    spec = dict(args)
    if source == 'interaction' and request.get('action') == 'refresh':
        context = request
    elif source == 'media' and 'interaction_refresh' in request:
        context = request['interaction_refresh']
    else:
        return spec
    if not isinstance(context, dict) or not isinstance(context.get('refresh_spec'), dict):
        raise ValueError('卡片刷新上下文不完整，请重新读取原卡片')
    original = context['refresh_spec']
    # An empty search may need a different, text-only clarification.
    if (source == 'media' and spec.get('gate_type') == 'clarify_choice'
            and original.get('media_modality') in {'image', 'video'}
            and spec.get('media_modality', 'text') == 'text'
            and 'refresh_of' not in spec and 'expected_revision' not in spec):
        result = request.get('result') or {}
        if not any(result.get(key) for key in ('video_candidates', 'images', 'preview_images')):
            return spec
    gate, revision = context.get('id'), context.get('revision')
    if (not isinstance(gate, str) or not re.fullmatch(r'[a-f0-9]{32}', gate)
            or type(revision) is not int or revision < 2):
        raise ValueError('卡片刷新编号或版本无效，请重新读取原卡片')
    if (spec.get('refresh_of', gate) != gate or type(spec.get('expected_revision', revision)) is not int
            or spec.get('expected_revision', revision) != revision):
        raise ValueError('刷新编号或版本与原卡片不一致，请按当前刷新请求更新')
    for key in ('gate_type', 'media_modality', 'selection_mode', 'run_id'):
        if key in spec and spec[key] != original.get(key):
            if key == 'run_id':
                raise ValueError('刷新不能改变原卡片的 run_id，请删除 run_id 字段，服务端将沿用 refresh_spec 的绑定')
            raise ValueError(f'刷新不能改变原卡片的 {key}，请沿用 refresh_spec 中的值，未设置则省略')
    for key in ('media_modality', 'selection_mode', 'run_id', 'allow_refresh', 'allow_custom', 'allow_upload'):
        if key in original:
            spec.setdefault(key, original[key])
    if source == 'media' and spec.get('gate_type') in {'reference_select', 'style_select'}:
        groups = (request.get('result') or {}).get('research_groups', [])
        if not isinstance(groups, list) or len(groups) > 2:
            raise ValueError('刷新结果中的搜索组无效')
        matches = [g['group_id'] for g in groups if g['modality'] == spec.get('media_modality')]
        if matches:
            if len(matches) != 1 or spec.get('research_group_id', matches[0]) != matches[0]:
                raise ValueError('刷新必须使用本轮返回的搜索组')
            spec['research_group_id'] = matches[0]
    spec.update(refresh_of=gate, expected_revision=revision)
    return spec


class Tools:
    def __init__(self, conversation, turn, root, *, store=None, check=None,library_root=None):
        self.conversation = conversation
        self.cid = conversation["id"]
        self.lease = conversation["lease"]
        self.turn = turn["id"]
        self.source = turn.get("source")
        self.download_links_sent = False
        self.trace_id = turn.get("trace_id") or self.turn
        self.root_turn_id=turn.get("root_turn_id") or self.turn
        self.root_queued_at=turn.get("root_queued_at")
        self.root = root
        self.library_root=library_root
        self.store = store or ObjectStore()
        self.manifest = None
        self.check = check
        self.activity = Lock()
        self.progress_stage = None
        self.background_job = None
        self.background_jobs = {}
        self.waiting_interaction = None
        self.request = {}
        self.originals = {}
        self.original_sent = False
        self.documents = {}
        self.image_read_count = 0
        self.image_batch = None
        self.blocked_tools = {}
        self.failed_tool_calls = {}
        self.tool_correction_failures = {}
        self.tool_transient_failures = {}
        self.suppress_assistant = False
        self.script_patch_calls = 0
        self.inputs = {self.turn: self}
        self.input_lock = Lock()
        self.unsafe_tools = {}
        from working_memory import Memory
        self.memory = Memory(conversation.get('active_run'))

    @property
    def private_continuation(self):
        from shared.generation_public import private_continuation
        return getattr(self, 'source', None) == 'media' and private_continuation(self.request)

    def add_input(self, turn):
        with self.input_lock:
            if turn['id'] in self.inputs:
                return self.inputs[turn['id']]
            if len(self.inputs) >= configured('QUEUE_OWNER_LIMIT') + 1:
                raise RuntimeError('Director input context limit exceeded')
            context = Tools(self.conversation, turn, self.root, store=self.store,
                            check=self.check, library_root=self.library_root)
            context.request = db.decode(turn['payload']) or {}
            context.unsafe_tools = self.unsafe_tools
            context.memory = self.memory
            self.inputs[turn['id']] = context
            return context

    def for_input(self, input_id=None):
        with self.input_lock:
            context = self.inputs.get(input_id or self.turn)
        if context is None:
            raise ValueError('当前消息不属于此会话的有效投递')
        return context

    def cli(self, command, root, *, check=None):
        return run_cli(command, root, check=check or self.check)

    def context_memory(self, input_id=None, *, deadline=None):
        context = self.for_input(input_id)
        if deadline is None:
            return context.memory.read()
        return context.memory.refresh(context.cid, context.lease, store=context.store,
            deadline=min(deadline, monotonic()+configured('DSH_WORKING_MEMORY_REFRESH_SECONDS')),
            check=context.check)

    def restore_metadata(self, workspace, selected=None):
        manifest = db.decode(workspace) or {}
        if manifest == self.manifest:
            return
        previous = self.manifest or {}
        changed = {name: ref for name, ref in metadata(manifest).items() if ref != previous.get(name)}
        self.store.hydrate(changed, self.root, portable=True)
        for name in metadata(previous).keys() - manifest.keys():
            (self.root / name).unlink(missing_ok=True)
        for name in previous.keys() - metadata(previous).keys():
            if previous[name] != manifest.get(name):
                (self.root / name).unlink(missing_ok=True)
        selected = selected or self.conversation.get('active_run')
        if selected:
            name = f'runs/{checked_id(selected)}/run_state.json'
            # Only a file hydrated from this exact committed object is eligible.
            # A failed CLI may have changed another local file without publishing it.
            if name in changed:
                from shared import run_state
                self.memory.publish(run_state.read(self.root / name), ref=changed[name])
        self.manifest = manifest

    @staticmethod
    def _input_rejection(failure):
        return Failure('tool_same_input_rejected',
            '相同参数已经校验失败：' + (safe_reason(failure.message) or '参数无效'),
            'input_validation','根据原错误修改参数，不能原样重复调用')

    def call(self,name,args,*,user_script_edit=False):
        if self.private_continuation:
            raise OperationError(Failure('generation_diagnostic_read_only', '生成诊断回合不执行工具',
                                         'authorization', '请仅根据公开错误说明结果，等待用户下一条消息'))
        # A new tool attempt ends the prior correction interval. Only a fresh,
        # retryable side-effect-free failure may open another one.
        self.suppress_assistant=False
        blocked = self.unsafe_tools.get(name) or self.blocked_tools.get(name)
        if name in {'script_writer_a2a', 'director_storyboard_a2a'} and args.get('action') == 'get':
            blocked = None  # Original reads/recovery never create another model request.
        if name == 'video_analysis_a2a' and args.get('action') in {'get','cancel'}:
            blocked = None
        if blocked:
            obs.event("tool.retry.blocked", operation=name, error_code=blocked.code,
                      error_phase=blocked.phase, side_effect_state=blocked.side_effect_state,
                      reason=safe_reason(blocked.message), retry_limit=0,
                      **({'model_completed': blocked.side_effect_state == 'completed'}
                         if name in {'director_storyboard_a2a', 'script_writer_a2a'} else {}))
            raise OperationError(Failure(
                blocked.code, blocked.message, blocked.phase,
                blocked.guidance if name in {'director_storyboard_a2a', 'script_writer_a2a'}
                else '本轮请勿重复调用；' + safe_reason(blocked.guidance),
                False, blocked.side_effect_state,
            ))
        fingerprint=db.fingerprint([name,args])
        rejected = self.failed_tool_calls.get(name, {})
        if fingerprint in rejected:
            original = rejected[fingerprint]
            if original:
                if isinstance(original, Failure):
                    event = 'tool.correction.blocked' if original.phase == 'input_validation' else 'tool.retry.blocked'
                    obs.event(event,operation=name,error_code=original.code,error_phase=original.phase,
                              reason='same_arguments',side_effect_state='none',retry_limit=0)
                    raise OperationError(original)
                code, phase = original
                obs.event('tool.retry.blocked',operation=name,error_code=code,error_phase=phase,
                          reason='same_arguments',side_effect_state='none',retry_limit=0)
                raise OperationError(Failure(code,'相同请求此前未能完成',phase,
                    '先核对原失败原因和最新工作区，不要原样重复调用'))
            obs.event('tool.correction.blocked',operation=name,error_code='tool_same_input_rejected',
                      error_phase='input_validation',reason='same_arguments',retry_limit=0)
            raise OperationError(Failure('tool_same_input_rejected','相同参数已经校验失败','input_validation',
                '根据上一条错误修改参数，不能原样重复调用'))
        try:
            if self.library_root is None:return self._call(name,args,user_script_edit=user_script_edit)
            from shared.library_paths import bound
            with bound(self.library_root):return self._call(name,args,user_script_edit=user_script_edit)
        except (OperationError, ValueError) as error:
            failure=from_exception(error)
            if failure.side_effect_state!='none':
                self.unsafe_tools[name]=failure
                self.blocked_tools[name]=failure
                obs.event('tool.retry.blocked',operation=name,error_code=failure.code,
                          error_phase=failure.phase, side_effect_state=failure.side_effect_state,
                          reason=safe_reason(failure.message), retry_limit=0,
                          **({'model_completed': failure.side_effect_state == 'completed'}
                             if name in {'director_storyboard_a2a', 'script_writer_a2a'} else {}))
            elif failure.code in TURN_BLOCKING_ERRORS:self.blocked_tools[name]=failure
            elif (failure.code in CORRECTABLE_TOOL_ERRORS and failure.phase=='input_validation'
                  and failure.side_effect_state=='none'):
                self.failed_tool_calls.setdefault(name,{})[fingerprint] = self._input_rejection(failure)
                count=self.tool_correction_failures.get(name,0)+1;self.tool_correction_failures[name]=count
                limit=configured('DSH_TOOL_CORRECTION_RETRIES')
                obs.event('tool.correction.allowed' if count<=limit else 'tool.correction.blocked',operation=name,
                          error_code=failure.code,failed_attempt=count,retry_limit=limit)
                if count<=limit:self.suppress_assistant=True
                else:self.blocked_tools[name]=Failure('tool_correction_exhausted','本轮参数修正次数已用完：' + safe_reason(failure.message),
                    'input_validation','向用户说明仍缺少的参数，等待下一轮补充')
            elif failure.retryable and failure.code in TRANSIENT_TOOL_ERRORS:
                count=self.tool_transient_failures.get(name,0)+1;self.tool_transient_failures[name]=count
                limit=configured('DSH_TOOL_TRANSIENT_RETRIES')
                obs.event('tool.transient_retry.allowed' if count<=limit else 'tool.transient_retry.blocked',operation=name,
                          error_code=failure.code,failed_attempt=count,retry_limit=limit)
                if count<=limit:self.suppress_assistant=True
                else:self.blocked_tools[name]=Failure('tool_transient_retry_exhausted','本轮临时错误重试次数已用完',
                    failure.phase,'稍后继续原任务，不要创建新的外部任务')
            elif not failure.retryable:
                # Keep bounded public context only for validated machine identifiers.
                original = self._input_rejection(failure)
                if failure.phase != 'input_validation':
                    fields = (failure.code, failure.phase)
                    if all(isinstance(s,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}',s) for s in fields):
                        original = Failure(failure.code,safe_reason(failure.message),failure.phase,
                                           '不要原样重复调用；' + safe_reason(failure.guidance))
                    else:
                        original = ('execution_failed','execution')
                self.failed_tool_calls.setdefault(name,{})[fingerprint] = original
            raise

    def _call(self, name, args, *, user_script_edit=False):
        if name == 'deliver_original' and not template_original.enabled():
            raise template_original.disabled_error()
        validate(name, args)
        if name in media_tools.NAMES:
            return media_tools.call(self, name, args)
        if (self.source == 'interaction' and self.request.get('question_group') and
                self.request.get('group_complete') is False and self.request.get('action') != 'refresh' and
                name in {'plan_init','plan_patch','run_generation','post_assemble','request_approval','run_sandbox_task',
                         'script_writer_a2a','director_storyboard_a2a'} and args.get('action') != 'get'):
            raise ValueError('此条仅记录单项选择，整组尚未收齐，请等待最终回执再执行')
        if name == "ask_user":
            return self.ask_user(args)
        if name == 'director_storyboard_a2a':
            from storyboard import Runtime
            return Runtime(self).call(args)
        if name == 'script_writer_a2a':
            from scriptwriter import Runtime
            return Runtime(self).call(args)
        if name == 'video_analysis_a2a':
            from shared import video_analysis
            video_analysis.validate(args)
            if args['action'] in {'get','cancel'}:
                return video_analysis.submit(self.cid,self.lease,self.turn,args)
            media_args = {key:args[key] for key in video_analysis.CREATE_FIELDS if key in args} if args['action']=='create' else {}
            return self.submit('reference_analyze',None,media_args,analysis_operation=args)
        if name == "run_sandbox_task":
            name = "agent_edit"
        if (name == "agent_edit" and self.request.get("kind") in {"agent_edit", "edit_script"}
                and self.request.get("status") == "failed"):
            raise OperationError(Failure(
                "sandbox_retry_requires_user", "后台任务未能完成，已停止自动重试", "retry_policy",
                "当前任务已失败，须用户明确要求重试才能新建任务。说明原失败原因；此限制不代表连续失败或重试次数耗尽，不得据此猜测历史失败次数",
            ))
        runtime_materials=(name in {"run_get","run_list","plan_init","plan_patch","edit_context","run_generation"}
                           or name == 'request_approval' and args.get('phase') == 'post')
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, self.turn, self.lease)
            if name == "report_progress":
                stage = args["stage"]
                if stage != self.progress_stage:
                    db.event(cur, self.cid, "turn.progress",
                             {"status": "working", "message": REPORT_STAGES[stage]}, self.turn)
                    self.progress_stage = stage
                return {"reported": True}
            if name in {"update_sandbox_task", "cancel_sandbox_task", "cancel_job"}:
                from shared import media
                job_id = checked_id(args["job_id"])
                if name=='cancel_job':
                    cur.execute('SELECT id FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0',(job_id,self.cid))
                    return cancellation_result(media.cancel(cur,self.cid,job_id) if cur.fetchone() else 'closed')
                if name == "cancel_sandbox_task":
                    cur.execute("SELECT id FROM media_jobs WHERE id=%s AND conversation_id=%s AND kind='agent_edit' AND is_deleted=0",
                                (job_id, self.cid))
                    return cancellation_result(media.cancel(cur, self.cid, job_id) if cur.fetchone() else "closed")
                instruction = args["instruction"].strip()
                uploads = args.get("upload_ids", [item["id"] for item in self.request.get("attachments", [])])
                if not instruction or len(instruction) > 24000 or len(set(uploads)) > MAX_INPUT_FILES:
                    raise ValueError("请提供修改要求并检查附件数量")
                return sandbox_agents.update(cur, self.cid, self.turn, job_id, instruction, list(dict.fromkeys(uploads)),
                                             args.get("expected_artifacts"),
                                             extra={k: args[k] for k in ("workspace_paths", "input_refs", "result_mode") if k in args})
            current = db.fence(cur, self.cid, self.lease)
            if runtime_materials:
                from shared.materials import pin_runtime_dependencies
                pin_runtime_dependencies(cur,self.cid,'turn',self.turn)
            if name == "read_file":
                source = self.resolve_text_file(cur, current, args)
                if 'image_batch' in args:
                    entries=args['image_batch']
                    if not isinstance(entries,list) or not 1<=len(entries)<=configured('VISION_REVIEW_BATCH_LIMIT'):
                        raise ValueError('图片清单数量无效或超过识别分组上限')
                    refs=[]
                    for entry in entries:
                        if not isinstance(entry,dict) or set(entry)-{'asset_id','path'} or any(not isinstance(value,str) for value in entry.values()):raise ValueError('图片清单只能包含附件 ID 或工作区路径')
                        _,media_type,ref=self.resolve_text_file(cur,current,entry)
                        if not media_type.startswith('image/'):raise ValueError('图片清单中包含非图片文件')
                        identity=ref.get('object_id') or ref['sha256']
                        if identity not in refs:refs.append(identity)
                    self.declare_image_batch(refs)
                if source[1].startswith('image/') and self.image_batch and (source[2].get('object_id') or source[2]['sha256']) not in self.image_batch['refs']:
                    self.image_batch=None
            if name in TOOL_STAGES:
                db.event(cur, self.cid, "turn.progress", {"status": "working", "message": TOOL_STAGES[name]}, self.turn)
                self.progress_stage = None
        if runtime_materials and configured('LIBRARY_SYNC_ENABLED'):
            from shared.library_paths import attach_task_refs,current as current_material_view
            attach_task_refs(self.library_root or current_material_view(),'turn',self.turn)
        if name == 'deliver_original':
            receipt = template_original.deliver(self, checked_id(args['blueprint_id']))
            self.original_sent = True
            self.suppress_assistant = True
            return receipt
        if name == "workspace_list":
            return self.workspace_list(db.decode(current["workspace"]) or {}, args)
        if name == "read_file":
            return self.read_attachment(*source, args.get("offset", 0), args.get("question"), args.get("page"))
        selected = args.get("run_id") or current["active_run"]
        if selected:
            selected = run_id(selected)
        if (name in ('request_approval', 'run_generation') and args.get('phase') != 'post'
                and (name == 'request_approval' or args.get('dry_run'))):
            if direct_channel.current() is None:
                raise ValueError('直连生成目录未就绪，未创建订单')
            if name == 'request_approval':
                return self.approval(selected, args)
            import direct_sales
            return direct_sales.prepare(self, selected, args, preview=True)
        if name == "request_approval":
            self.restore_metadata(current["workspace"], selected)
            return self.approval(selected, args)
        if name == "agent_edit":
            return self.submit(name, selected, {**args,"continue_after":args.get('continue_after',True),
                                                "harness": self.request.get("sandbox_harness")})
        if name=='run_generation' and args.get('approval_id'):
            args=self.approved_generation_args(selected,args)
        if name in MEDIA and not args.get("dry_run"):
            return self.submit(name, selected, args)
        if name == "asset_list":
            after=args.get('after','');size=args.get('limit',100)
            if not isinstance(after,str) or (after and (len(after)!=32 or any(c not in '0123456789abcdef' for c in after))):raise ValueError('素材分页游标无效')
            if type(size) is not int or not 1<=size<=200:raise ValueError('素材分页数量须为 1–200')
            with db.tx() as cur:
                cur.execute("SELECT id,name,media_type FROM assets WHERE conversation_id=%s AND is_deleted=0 AND id>%s ORDER BY id LIMIT %s", (self.cid,after,size+1))
                rows=cur.fetchall()
            return {'reference_policy': '列表内为本对话已登记附件，切换页面不改变编号。已选搜索图和 JPG 可直接用 source_refs 申请普通定妆编辑，按当前校验结果判断，不能凭历史错误要求重传。',
                    'assets':[{**row,'url':f"./api/conversations/{self.cid}/assets/{row['id']}"} for row in rows[:size]],
                    'next_cursor':rows[size-1]['id'] if len(rows)>size else None}
        if name == "job_status":
            with db.tx() as cur:
                cur.execute("SELECT status,kind,result FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0",
                            (args["job_id"], self.cid))
                row = cur.fetchone()
            if not row:
                raise ValueError("任务不存在")
            from shared.generation_public import video_result
            return {**row, "result": video_result(row["kind"], db.decode(row["result"]))}
        # plan() hydrates only when it needs local V6 compilation. Direct
        # references read one bounded immutable recipe after the SQL checks.
        if name in {"run_get", "run_list", "edit_context", "run_generation"}:
            self.restore_metadata(current["workspace"], selected)
        if name in {"plan_init", "plan_patch"}:
            return self.plan(name, selected, args, user_script_edit=user_script_edit)
        if name=='catalog_search':
            from shared.catalog_gate import gate,Busy
            from shared.catalog_service import search
            try:
                with gate.acquire():
                    result=search(args['query'],args.get('types',['blueprint','character']),{},max(1,min(20,args.get('top_k',5))))
            except Busy as error:raise OperationError(Failure('catalog_busy',str(error),'admission','稍后重新检索素材',True)) from None
            except OperationError:raise
            except Exception as error:
                obs.event('catalog.contract_failed',error_type=type(error).__name__, **exception_details(error))
                raise OperationError(Failure('catalog_unavailable','素材检索暂时未完成','catalog',
                    '系统会在本轮有限重试；仍未完成时保留排查编号并稍后继续',True)) from error
            with db.tx() as cur:
                turns.assert_running(cur,self.cid,self.turn,self.lease)
                db.fence(cur,self.cid,self.lease)
                from shared.catalog_selection import remember_search
                remember_search(cur,self.cid,result)
            return result
        if name=='catalog_get':
            from shared.catalog_service import get_located,get_version
            result,item_id,discovered_version=get_located(args['type'],checked_id(args['id']))
            with db.tx() as cur:
                turns.assert_running(cur,self.cid,self.turn,self.lease)
                from shared.materials import pin_current
                item=pin_current(cur,self.cid,'turn',self.turn,item_id)
            if item:
                if item['bound_version']!=discovered_version:
                    result=get_version(args['type'],args['id'],item_id,item['bound_version'])
                from shared.library_paths import attach_task_refs,current
                attach_task_refs(current(),'turn',self.turn)
            if args['type'] == 'character':
                return _character_options(result, args['id'])
            if args['type'] == 'blueprint':
                key = args['id']
                self.originals.pop(key, None)
                demo = template_original.inspect_demo(item, key, self.check)
                if demo:
                    self.originals[key] = demo
                    result['original_delivery'] = dict(available=True, duration_sec=round(demo.duration, 3),
                        description='完整示范视频原文件，非剪辑版。用户明确要原片时使用 deliver_original')
                else:
                    reason = '未开启原片直发' if not template_original.enabled() else '当前版本无可直发的示范视频'
                    result['original_delivery'] = dict(available=False, reason=reason, guidance='不得提供原样交付选项')
            return result
        if name=='editing_presets':
            from shared.catalog_service import presets
            return presets(args.get('category'))
        command = [name.replace("_", "-")]
        if name in {"run_get", "edit_context"}:
            if selected:
                command += ["--run-id", selected]
            if name == "edit_context":
                index = self.root / ".workspace-index.json"
                index.write_text(json.dumps(list(self.manifest), ensure_ascii=False))
                command += ["--workspace-index", str(index)]
        elif name == "run_generation":
            raise ValueError("请选择图片或视频生成阶段")
        result = public(self.cli(command, self.root), self.root)
        if name == 'run_get':
            from shared.script_confirmation import decorate
            with db.tx() as cur:
                turns.assert_running(cur, self.cid, self.turn, self.lease)
                result = decorate(cur, self.cid, result)
            from shared.direct_design import plan_notice
            if notice := plan_notice(result):
                result['video_preflight_notice'] = notice
        if name == "edit_context":
            from shared.task_inputs import describe
            result["capabilities"] = edit_runtime.profile()
            result = describe(result, self.manifest)
        return result

    def approved_generation_args(self,selected,args):
        """The confirmation card is authoritative for the generation scope."""
        with db.tx() as cur:
            cur.execute('SELECT run_id,phase,scope FROM approvals WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                        (args['approval_id'],self.cid));approval=cur.fetchone()
        if not approval or approval['run_id']!=(selected or '') or approval['phase']!=args.get('phase'):
            return args
        scope=db.decode(approval['scope']) or {}
        if not isinstance(scope,dict):return args
        shots=scope.get('shot_ids')
        if not isinstance(shots,list) or any(not isinstance(shot,str) for shot in shots):return args
        normalized={**args,'shot_ids':shots}
        if args.get('shot_ids',[])!=shots:
            obs.event('generation.scope.normalized',approval_id=args['approval_id'],requested_count=len(args.get('shot_ids',[])),approved_count=len(shots))
        return normalized

    def resolve_text_file(self, cur, current, args):
        aid, path = args.get("asset_id"), args.get("path")
        if bool(aid) == bool(path):
            raise ValueError("请选择一个附件 ID 或工作区相对路径")
        if aid:
            cur.execute("SELECT name,media_type,object_ref FROM assets WHERE conversation_id=%s AND id=%s AND is_deleted=0",
                        (self.cid, checked_id(aid)))
            row = cur.fetchone()
            if row is None:
                raise ValueError("当前对话没有该附件")
            name = asset_filename(row["name"])
            return name, row["media_type"], db.decode(row["object_ref"])
        key = workspace_key(path)
        ref = (db.decode(current["workspace"]) or {}).get(key)
        if ref is None:
            raise ValueError("当前对话工作区没有该文件")
        return key, file_info(key, ref)["media_type"], ref

    def declare_image_batch(self,refs):
        refs=tuple(refs)
        if not self.image_batch or self.image_batch['refs']!=refs or len(self.image_batch['completed'])==len(refs):
            self.image_batch={'id':db.ident(),'refs':refs,'order':[],'completed':set()}

    def image_position(self,ref):
        identity=ref.get('object_id') or ref['sha256']
        self.image_read_count+=1
        batch=self.image_batch
        if batch and len(batch['completed'])==len(batch['refs']):self.image_batch=None;batch=None
        if batch and identity in batch['refs']:
            if identity not in batch['order']:batch['order'].append(identity)
            return {'image_index':batch['order'].index(identity)+1,'image_total':len(batch['refs']),
                    'image_batch_id':batch['id'],'images_completed':len(batch['completed'])}
        return {'image_index':self.image_read_count,'image_total':None,'image_batch_id':None}

    def read_attachment(self, name, media_type, ref, offset, question=None, page=None):
        kind = Path(name).suffix.lower()
        image = media_type.startswith("image/")
        shots=re.findall(r'shot_(\d+)',name) if re.search(r'(?:vread|qc_sheet)_shot_',name) else []
        if shots:
            subject='第'+'、'.join(str(int(number)) for number in dict.fromkeys(shots))+'镜画面'
        elif re.search(r'ref_img_(\d+)',name):subject='参考图'+str(int(re.search(r'ref_img_(\d+)',name).group(1)))
        else:subject='图片' if image else '文档'
        read_id=db.ident();started=monotonic();last_phase=None;phase_start=started;ui_phase=None;ui_start=started
        position=self.image_position(ref) if image else {}
        prefix=('第'+str(position['image_index'])+('/'+str(position['image_total']) if position.get('image_total') else '')+'张 · ') if image else ''
        def progress(stage,**details):
            nonlocal last_phase,phase_start,ui_phase,ui_start
            if last_phase==stage:return
            if stage=='completed' and image and self.image_batch and self.image_batch['id']==position.get('image_batch_id'):
                self.image_batch['completed'].add(ref.get('object_id') or ref['sha256']);position['images_completed']=len(self.image_batch['completed'])
            now=monotonic();previous=last_phase;previous_ms=round((now-phase_start)*1000)
            phase_start=now;last_phase=stage
            labels={'opening':'正在打开'+subject,'preparing':'正在准备'+subject+'检查',
                    'connecting':'正在准备'+subject+'检查','uploading':'正在准备'+subject+'检查',
                    'waiting_response':'正在识别'+subject+'，等待结果',
                    'inference':'推理中，正在分析'+subject+'的内容和细节',
                    'responding':'正在整理'+subject+'识别结果','checking':'正在检查'+subject+'中的角色和细节',
                    'reviewing':'正在整理'+subject+'检查结果','completed':subject+'检查完成',
                    'failed':'暂时没能完成'+subject+'检查'}
            if not image:
                labels.update(preparing='正在整理文档内容',reviewing='正在整理文档识别结果',completed='文档内容已读取',failed='暂时没能完成文档读取')
            display_phase='preparing' if stage in {'opening','preparing','connecting','uploading'} else 'reviewing' if stage in {'responding','reviewing'} else stage
            if ui_phase!=display_phase:ui_phase=display_phase;ui_start=now
            payload={**details,**position,'display_phase':display_phase,'display_phase_elapsed_ms':round((now-ui_start)*1000),'file_read_id':read_id,'file_name':name,'image_label':subject,
                     'status':'working','phase':stage,'stage':('image_' if image else 'document_')+stage,
                     'message':prefix+labels[stage],
                     'elapsed_ms':round((now-started)*1000),'phase_started_at':details.get('phase_started_at',int(time()*1000)),
                     'stage_status':'completed' if stage=='completed' else 'failed' if stage=='failed' else 'running'}
            obs.event('file.read.phase',object_sha256=ref.get('sha256'),previous_phase=previous,previous_phase_ms=previous_ms,**payload)
            with db.tx() as cur:
                turns.assert_running(cur,self.cid,self.turn,self.lease)
                db.event(cur,self.cid,'turn.progress',payload,self.turn)
        if page is not None and (kind != ".pdf" or not 1 <= page <= 100000):
            raise ValueError("页码必须为 PDF 的有效正整数")
        if kind in DOCUMENT_TYPES or image:
            if image and offset:
                raise ValueError("图片识别不使用读取偏移")
            if question and len(question) > 2000:
                raise ValueError("图片识别问题最多 2000 字符")
            identity = ref.get("object_id") or ref["sha256"]
            cache_key = (identity, kind, page)
            output = self.documents.get(cache_key)
            if output is None:
                with tempfile.TemporaryDirectory(dir=self.root.parent) as directory:
                    source = Path(directory) / ("source" + (kind if not image else ".img"))
                    progress('opening')
                    self.store.get(ref, source)
                    progress('preparing')
                    parsed = parse(source, "image" if image else kind, page=page, check=self.check)
                    if image:
                        try:
                            with obs.bind(file_read_id=read_id,image_label=subject,object_sha256=ref.get('sha256'),**position):
                                content=recognize(parsed,question,progress=progress,request_id=read_id)
                            if self.image_batch and (ref.get('object_id') or ref['sha256']) in self.image_batch['refs']:
                                self.image_batch['completed'].add(ref.get('object_id') or ref['sha256'])
                        except OperationError:
                            progress('failed')
                            raise
                        return {"name": name, "content": content, "kind": "image", "size_bytes": ref["size"], "next_offset": None}
                    if kind == ".pdf" and not offset:
                        with parsed.open("rb") as stream:
                            has_text = any(chunk.strip() for chunk in iter(lambda: stream.read(READ_BYTES), b""))
                        if not has_text:
                            preview = parse(source, "pdf-image", page=page or 1, check=self.check)
                            return {"name": name, "content": recognize(preview, question,progress=progress,request_id=read_id), "kind": "scanned_pdf_page",
                                    "page": page or 1, "size_bytes": ref["size"], "next_offset": None}
                    output = self.root.parent / (identity + kind + "-" + str(page or 0) + ".txt")
                    parsed.replace(output)
                    self.documents[cache_key] = output
            size = output.stat().st_size
            if not size:
                raise OperationError(Failure("document_no_text", "未提取到可搜索的文字，可能是扫描版文件",
                                             "document_read", "可上传需要识别的页面截图"))
            if not 0 <= offset <= size:
                raise ValueError("读取偏移超出正文范围")
            with output.open("rb") as stream:
                stream.seek(offset)
                data = stream.read(READ_BYTES)
            progress('completed')
            return self.decode_text(name, size, offset, data)
        if not media_type.startswith("text/") and kind not in TEXT_EXTENSIONS:
            if media_type.startswith("video/"):
                raise ValueError("视频不能按文档直接读取，请使用视频验收工具")
            raise ValueError("此文件不支持直接读取；仅支持 UTF-8 文本、PDF、Word 和图片。压缩包、音频及其他自定义文件处理请交给沙箱 Agent")
        size = ref["size"]
        if not 0 <= offset <= size:
            raise ValueError("读取偏移超出文件范围")
        if not size:
            self.store.verify_size(ref)
        end = min(size, offset + READ_BYTES)
        data = b"".join(self.store.iter_bytes(ref, offset, end - 1)) if end > offset else b""
        return self.decode_text(name, size, offset, data)

    @staticmethod
    def decode_text(name, size, offset, data):
        end = offset + len(data)
        decoder = codecs.getincrementaldecoder("utf-8-sig" if offset == 0 else "utf-8")()
        try:
            content = decoder.decode(data, final=end == size)
        except UnicodeError:
            raise ValueError("文件不是可读的 UTF-8 文本，或起始位置无效。续读请使用 next_offset") from None
        if "\x00" in content:
            raise ValueError("文件包含二进制内容，无法按文本读取")
        pending, _ = decoder.getstate()
        return {"name": name, "content": content, "size_bytes": size,
                "next_offset": end - len(pending) if end < size else None}

    @staticmethod
    def workspace_list(manifest, args):
        prefix = workspace_key(args["prefix"].rstrip("/")) if args.get("prefix") else ""
        after = workspace_key(args["after"]) if args.get("after") else ""
        limit = max(1, min(100, args.get("limit", 40)))
        names = [name for name in sorted(manifest) if name > after
                 and (not prefix or name == prefix or name.startswith(prefix + "/"))]
        return {"files": [file_info(name, manifest[name]) for name in names[:limit]],
                "next_after": names[limit - 1] if len(names) > limit else None}

    def import_plan_assets(self, asset_ids, *, check, deadline, binding=None):
        import plan_uploads
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, self.turn, self.lease)
            rows = plan_uploads.assets(cur, self.cid, asset_ids)
        plan_uploads.check_role(rows, binding)
        return rows, plan_uploads.register(self, rows, check=check, deadline=deadline)

    @staticmethod
    def bind_slot_assets(slots,mapping):
        if not isinstance(slots,dict):return slots
        result={}
        for slot,spec in slots.items():
            if isinstance(spec,str) and spec.startswith('asset:'):
                asset_id=spec.split(':',1)[1]
                if asset_id not in mapping:raise ValueError('角色槽位附件必须同时列在 asset_ids 中')
                result[slot]={'upload_id':mapping[asset_id]};continue
            if not isinstance(spec,dict):result[slot]=spec;continue
            bound=dict(spec)
            if bound.get('asset_id'):
                asset_id=bound.pop('asset_id')
                if asset_id not in mapping:raise ValueError('角色槽位附件必须同时列在 asset_ids 中')
                bound['upload_id']=mapping[asset_id]
            if bound.get('asset_ids') is not None:
                asset_ids=bound.pop('asset_ids')
                if not isinstance(asset_ids,list) or any(asset_id not in mapping for asset_id in asset_ids):
                    raise ValueError('角色槽位附件必须同时列在 asset_ids 中')
                bound['upload_ids']=[mapping[asset_id] for asset_id in asset_ids]
            result[slot]=bound
        return result

    def plan(self, name, selected, args, *, user_script_edit=False, model_settings=False,
             approval_id=None):
        from shared.media import active_media
        import plan_uploads
        input_assets = {}
        upload_deadline = monotonic() + configured('DSH_TOOL_TIMEOUT_SECONDS')
        def plan_check():
            if self.check:
                self.check()
            if monotonic() >= upload_deadline:
                raise OperationError(Failure('plan_timeout','方案处理已到时限，尚未发布本次修改',
                                             'plan_compile','请重新读取方案后重试',False,'none'))
        import segment_storyboards
        from shared import script_confirmation, generation_scope
        segment_refs = segment_storyboards.references(args) if name == 'plan_init' else {}
        segment_inputs = {}
        board_file = {}
        storyboard_task = None
        script_snapshot = None
        script_equivalent = False
        frozen_generation = None
        if args.get('storyboard_task_id'):
            if name == 'plan_init':
                if any(field in args for field in ('script_shots', 'script_doc', 'staging_bible')):
                    raise ValueError('注入分镜任务时不要同时手写分镜、创作概要或场景布局')
            elif args.get('stage') != 'script' or args.get('payload') != {}:
                raise ValueError('注入分镜任务仅支持 stage=script、payload={}；其他修改单独提交')
        staged_template = ()
        video_refs = None
        if name == 'plan_patch' and args.get('stage') == 'bind_uploads':
            video_refs = direct_video_refs.request(args.get('payload'),limit=configured('GENERATION_SCOPE_TARGET_LIMIT'))
        attachments = direct_design.declared(args) if name == 'plan_patch' else []
        if name == 'plan_patch' and args.get('stage') == 'batch':
            from shared.research_selection import _design_operations
            if any(op.get('stage') == 'bind_uploads' for op in _design_operations(args)):
                raise ValueError('请单独绑定附件，不能在批量修改中使用上传编号')
        if bool(args.get('storyboard_task_id')) != ('storyboard_revision' in args):
            raise ValueError('分镜任务编号与修订版本必须同时提供')
        with db.tx() as cur:
            current = db.fence(cur, self.cid, self.lease)
            if active_media(cur, self.cid):
                raise MediaPlanBusy("请等当前媒体任务结束后再修改计划")
            key = db.fingerprint([name, args] + ([approval_id] if approval_id else []))
            cur.execute("SELECT result FROM tool_receipts WHERE turn_id=%s AND call_key=%s AND is_deleted=0", (self.turn, key))
            receipt = cur.fetchone()
            if receipt:
                return db.decode(receipt["result"])
            if video_refs and video_refs[1]:
                if direct_channel.current() is None:
                    raise ValueError('当前未开放直连视频生成，不能绑定原件')
                input_assets = plan_uploads.video_assets(cur,self.cid,current['owner_id'],args['payload'],video_refs[1])
            if attachments:
                if direct_channel.current() is None:
                    raise ValueError('当前未开放直连设计图，不能使用平台原件生成')
                from shared.direct_references import sources
                sources(cur, current['owner_id'], self.cid, attachments)
            if approval_id:
                editing_scope = db.decode(self.editable_approval(cur, selected, approval_id)['scope'])
            if name == 'plan_init' or model_settings:
                from shared.generation_settings import resolve
                frozen_generation = resolve(cur, current)
                if model_settings and (args.get('stage') != 'generation_models' or args.get('payload') != frozen_generation):
                    raise ValueError('生成模型设置在编译前已变化，请重新读取设置')
            from shared.research_selection import require_plan
            selected_character = require_plan(cur,self.cid,name,args)
            from shared.catalog_selection import require_tokens,explicit_tokens,binding_inputs
            catalog_inputs = binding_inputs(name,args)
            if name == 'plan_init':
                require_tokens(cur,self.cid,explicit_tokens(catalog_inputs))
            # Patches can reuse a locked costume or auto-select another style.
            # Their actual CLI receipt is checked inside the publication fence.
            if args.get('script_version') is not None:
                from shared.script_confirmation import read
                if read(cur, self.cid, selected)['plan_version'] != args['script_version']:
                    raise ValueError('剧本已更新，已保留你的修改；请基于最新版本重新提交')
            if segment_refs:
                segment_tasks = segment_storyboards.read(cur,self.cid,segment_refs)
            elif args.get('storyboard_task_id'):
                from shared import storyboards
                storyboard_task = storyboards.read(cur, self.cid, checked_id(args['storyboard_task_id']))
                if storyboard_task['revision'] != args['storyboard_revision']:
                    raise ValueError(f"分镜修订已变化：当前 {storyboard_task['revision']}，提交 {args['storyboard_revision']}")
        if segment_refs:
            args, segment_inputs, segment_snapshots = segment_storyboards.resolve(
                self,args,segment_refs,segment_tasks,plan_check)
            for record in segment_inputs.values():
                validate_plan_data(record['artifact'])
        if storyboard_task:
            from storyboard import Runtime
            storyboard_runtime = Runtime(self)
            artifact, script_snapshot = storyboard_runtime.completed(storyboard_task)
            if script_snapshot:
                source = script_snapshot.get('run_source')
                if source and (name != 'plan_patch' or selected != source['run_id']):
                    raise ValueError('原作品改稿只能通过 plan_patch 回填原作品，不能创建或覆盖其他方案')
                if name == 'plan_init':
                    args = storyboard_runtime.production_inputs(args,script_snapshot)
                full_artifact = artifact
                artifact = storyboard_runtime.summary_artifact(artifact)
            args = {key: val for key, val in args.items() if key not in {'storyboard_task_id', 'storyboard_revision'}}
            if name == 'plan_init':
                args = {**args, **artifact}
            else:
                args = {**args, 'payload': {'items': artifact['script_shots'],
                                           'staging_bible': artifact['staging_bible'], 'script_doc': artifact['script_doc']}}
        validate_plan_data(args, reference_payload=args['payload'] if video_refs else None)
        if not video_refs:
            self.restore_metadata(current["workspace"], selected)
            original_manifest = self.manifest
            self.hydrate_research_assets(args)
            plan_uploads.hydrate(args,self.root,self.manifest or {},self.store,
                                 check=plan_check,deadline=upload_deadline)
        if video_refs:
            from shared.research_selection import require_design
            script_items = []
            original_manifest = db.decode(current['workspace']) or {}
            state, compiled_state, manifest, result = plan_uploads.compile_video_refs(
                self,run_id(selected),args['payload'],video_refs,current['owner_id'],original_manifest,
                check=plan_check,deadline=upload_deadline)
        elif name == "plan_init":
            for field in ("blueprint", "variant", "style_id", "editing_preset"):
                if args.get(field):
                    checked_id(args[field])
            shot_limit = configured('GENERATION_SCOPE_TARGET_LIMIT')
            maximum = args.get('max_shots', 0)
            if type(maximum) is not int or not 0 <= maximum <= shot_limit:
                raise ValueError(f"镜头数须为 0–{shot_limit}；0 表示保留方案完整镜头")
            if len(args.get('script_shots') or []) > shot_limit:
                raise ValueError(f"分镜数量超过本次方案上限 {shot_limit}")
            plan_args={key:value for key,value in args.items() if key!='asset_ids'}
            imported = {}
            if args.get('asset_ids'):
                input_assets, imported = self.import_plan_assets(args['asset_ids'], check=plan_check, deadline=upload_deadline)
            if 'slots' in plan_args:plan_args['slots']=self.bind_slot_assets(plan_args['slots'],imported)
            if segment_inputs:
                board_file = {'segments':plan_args.pop('segments'),'inputs':segment_inputs}
            elif storyboard_task:
                board_file = {'identity':{'storyboard_task_id':storyboard_task['task_id'],
                                          'storyboard_revision':storyboard_task['revision']},
                              'artifact':{key:plan_args.pop(key) for key in ('script_shots','staging_bible','script_doc')}}
            command = ["plan-init", "--conversation-id", self.cid] + options(
                plan_args,
                {key: "--" + key.replace("_", "-") for key in PLAN} |
                {"slots": "--slots-json", "segments": "--segments-json", "script_shots":"--script-shots-json", "script_doc": "--script-doc-json", "staging_bible": "--staging-bible-json"})
            if imported:
                command += ["--custom-refs-json", db.encode(list(imported.values()))]
            command += ['--generation-settings-json', db.encode(frozen_generation)]
        else:
            stages = {"script", "script_doc", "shot_states", "shot_refs", "add_ref_image", "add_design_image", "update_ref_image",
                                     "remove_ref_image", "add_shots", "remove_shots", "reorder_shots",
                                     "editing_preset", "image_settings", "post_audio", "subtitles", "qc_repair", "character_view", "select_take",
                                     "bind_uploads", "world_adapt", "style_transfer", "replace_slot", "batch"}
            if model_settings:
                stages.add('generation_models')
            if args["stage"] not in stages:
                raise ValueError("计划阶段无效。新增定妆图用 stage=add_ref_image，payload 提供 prompt、design_id 和 bind_to_shots 镜头编号列表。")
            payload = args["payload"]
            state = read_state(self.root, run_id(selected))
            if script_snapshot:
                lineage = state.get('script_lineage') or {}
                if state.get('segments') or state.get('conversation_id')!=self.cid:
                    raise ValueError('编剧分镜只支持当前会话的单一作品')
                if lineage and (lineage.get('script_task_id')!=script_snapshot['script_task_id']
                                or lineage.get('script_version',0)>script_snapshot['script_version']):
                    raise ValueError('分镜来自其他编剧任务或旧稿，不能覆盖当前作品')
                if not script_snapshot.get('run_source'):
                    raise ValueError('已有作品改稿需以原作品 run_id 和 plan_version 重新绑定当前版本')
            if script_snapshot and script_snapshot.get('run_source'):
                source = script_snapshot['run_source']
                if (state.get('plan_version')!=source['version'] or
                        script_confirmation.prepare(state)['content_hash']!=source['hash']):
                    raise ValueError('原方案已变化，不能用迟到分镜回填')
                if state.get('blueprint_id')!='free_create':
                    original_ids = [shot['shot_id'] for shot in state['video_shots']]
                    if [shot['shot_id'] for shot in artifact['script_shots']]!=original_ids:
                        raise ValueError('模板编剧回填必须逐镜覆盖原镜头，不能省略或改变顺序')
            if approval_id and editing_scope['domain'] == 'video':
                shots = {shot['shot_id']:shot for shot in state['video_shots']}
                for sid in editing_scope['shot_ids']:
                    shot = shots.get(sid)
                    if (not shot or shot.get('shot_state') != 'generate' or shot.get('active_task_id')
                            or shot.get('status') in ('completed','running')):
                        raise ValueError('待拍镜头已变化，请刷新当前方案')
                from shared.generation_settings import video_settings_patch
                modes = [shots[sid].get('generation_mode') for sid in editing_scope['shot_ids']]
                changes = {key: val for op in payload.get('operations', [])
                           for key, val in op['payload'].items() if key != 'shot_ids'}
                expected = video_settings_patch(editing_scope, changes, modes)
                if expected != {'stage':args['stage'], 'payload':payload}:
                    raise ValueError('视频规格修改范围与原确认不符，请刷新报价')
            from shared.research_selection import require_design
            require_design(args,state,selected_character=selected_character)
            if args['stage'] in ('select_take', 'batch'):
                from shared.workspace import require_take_selection
                require_take_selection(self.root, self.manifest, state, args)
            script_items = self.script_patch_items(args['stage'], payload)
            if script_items and not user_script_edit and not storyboard_task:
                self.require_script_batch(state, {'items':script_items}, self.script_patch_calls,
                                          configured('DSH_SCRIPT_PATCH_BATCH_SIZE'))
            if args["stage"] == "bind_uploads":
                if set(payload) - {"asset_ids", "shot_ids", "audio_role"}:
                    raise ValueError("绑定附件仅接受 asset_ids、shot_ids 和音频用途 audio_role")
                shot_ids = payload.get("shot_ids", [])
                if type(shot_ids) is not list or len(shot_ids) > configured('GENERATION_SCOPE_TARGET_LIMIT'):
                    raise ValueError("shot_ids 必须是有效的镜头 ID 列表")
                shot_ids = [checked_id(shot) for shot in shot_ids]
                if len(set(shot_ids)) != len(shot_ids) or set(shot_ids) - {shot["shot_id"] for shot in state.get("video_shots", [])}:
                    raise ValueError("当前方案找不到指定镜头或镜头编号重复")
                plan_uploads.check_targets(state, shot_ids, payload.get("audio_role"))
                input_assets, imported = self.import_plan_assets(payload.get("asset_ids"), binding=payload,
                                                                check=plan_check, deadline=upload_deadline)
                payload = {"upload_ids": list(imported.values()), "shot_ids": shot_ids,
                           **({"audio_role":payload["audio_role"]} if "audio_role" in payload else {})}
            names = references(state, self.root, self.manifest)
            hydrate_named(self.store, self.manifest, self.root, (
                name for name in names if file_info(name, self.manifest[name])["media_type"].startswith("image/")
            ))
            command = ["plan-patch", "--run-id", run_id(selected), "--stage", args["stage"],
                       "--payload-json", db.encode(payload)]
            if storyboard_task:
                command = ['plan-storyboard-replace', '--run-id', run_id(selected), '--payload-json', db.encode({
                    'task_id': storyboard_task['task_id'], 'revision': storyboard_task['revision'],
                    'expected_plan_version': state['plan_version'], 'expected_state_hash': db.fingerprint(state),
                    'artifact': artifact})]
        if not video_refs:
            with segment_storyboards.command_inputs(self.root, command, board_file) as scoped_command:
                result = public(self.cli(scoped_command, self.root, check=plan_check), self.root)
            plan_check()
            if storyboard_task:
                result['storyboard'] = {'task_id': storyboard_task['task_id'], 'revision': storyboard_task['revision']}
            if name == "plan_init":
                selected = result.get("run_id") or result.get("view", {}).get("run_id")
                if not selected:
                    raise RuntimeError("Missing compiled run")
            if script_snapshot:
                script_equivalent = storyboard_runtime.protocol('verify', {'run_id': selected,
                    'artifact': full_artifact, 'snapshot': script_snapshot})['equivalent']
            compiled_state = read_state(self.root, selected)
            try:
                plan_uploads.preserve_video_refs(state if name == 'plan_patch' else {},compiled_state)
            except ValueError:
                self.manifest = None
                raise
            if input_assets:
                plan_uploads.require_bound(input_assets, imported, compiled_state, payload if name == 'plan_patch' else None)
            if name == 'plan_init' and args.get('send_original_clip_audio') is True:
                import template_binding
                staged_template = template_binding.stage(self, compiled_state, selected, plan_check)
                if not staged_template:
                    raise ValueError('模板未声明原片传输用途，请核对已选择的镜头')
                result['template_originals_bound'] = True
            manifest = self.manifest | self.store.snapshot(self.root, portable=True, previous=self.manifest)
        if name != 'plan_init':
            require_design(args,state,selected_character=selected_character,compiled=compiled_state)
        if storyboard_task and name == 'plan_patch':
            result['storyboard']['scope'] = compiled_state['storyboard_revision_scope']
        creative = script_confirmation.prepare(compiled_state)
        generation = generation_scope.prepare(compiled_state, manifest, self.root)
        from working_memory import format_plan
        memory = format_plan(compiled_state)
        if notice := direct_design.plan_notice(compiled_state):
            result['video_preflight_notice'] = notice
        plan_check()
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, self.turn, self.lease)
            current = db.fence(cur, self.cid, self.lease)
            if (db.decode(current["workspace"]) or {}) != original_manifest:
                raise WorkspaceChanged("工作区已更新，请重新读取计划后再修改")
            if active_media(cur, self.cid):
                raise MediaPlanBusy("请等当前媒体任务结束后再修改计划")
            if approval_id:
                self.editable_approval(cur, selected, approval_id)
            if input_assets and plan_uploads.assets(cur, self.cid, list(input_assets)) != input_assets:
                raise ValueError('附件在编译期间已变化，请重新选择原件')
            if attachments:
                sources(cur, current['owner_id'], self.cid, attachments)
            if model_settings:
                from shared.generation_settings import resolve
                if resolve(cur, current) != frozen_generation:
                    raise ValueError('生成模型设置在编译期间已变化，请重新读取设置')
            from shared.research_selection import require_plan
            selected_character = require_plan(cur,self.cid,name,args)
            from shared.catalog_selection import require_tokens,compiled_tokens
            if name=='plan_init':
                required_catalog=compiled_tokens(compiled_state)
            else:
                required_catalog=result.get('catalog_adoptions')
                if not isinstance(required_catalog,list):
                    raise ValueError('计划编译缺少本次角色采用校验，尚未发布修改')
            require_tokens(cur,self.cid,required_catalog)
            if staged_template:
                template_binding.commit(cur, self, staged_template)
            if name != 'plan_init':
                require_design(args,state,selected_character=selected_character,compiled=compiled_state)
            if segment_refs:
                segment_storyboards.recheck(cur,self.cid,segment_refs,segment_tasks,segment_snapshots)
            if storyboard_task:
                from shared import storyboards
                latest = storyboards.read(cur, self.cid, storyboard_task['task_id'])
                if (latest['revision'] != storyboard_task['revision'] or latest['status'] != 'completed'
                        or latest['session_ref'] != storyboard_task['session_ref']):
                    raise ValueError('分镜方案在编译期间已更新，尚未发布，请读取最新修订')
            if script_snapshot and script_snapshot.get('run_source'):
                script_confirmation.recheck_source(cur,current,script_snapshot['run_source'])
                if not script_confirmation.validate_handoff(cur,self.cid,script_snapshot,require_confirmation=True):
                    raise ValueError('原作品改稿对应的编剧确认已失效')
            from shared.library_paths import revision
            cur.execute("UPDATE conversations SET workspace=%s,active_run=%s,library_revision=%s WHERE id=%s AND is_deleted=0",
                        (db.encode(manifest), selected, revision(),self.cid))
            if name=='plan_init':
                from shared.director_context import clear_writer
                clear_writer(cur,self.cid)
            from shared.workspace_projection import replace as replace_workspace_projection
            replace_workspace_projection(cur,self.cid,manifest)
            script_confirmation.sync(cur,self.cid,creative)
            if script_snapshot and name == 'plan_init' and compiled_state.get('blueprint_id') != 'free_create':
                script_equivalent = False
            if script_snapshot:
                result['script_confirmation_inherited'] = script_confirmation.inherit(cur, self.cid, creative,
                    script_snapshot, equivalent=script_equivalent)
            generation_scope.sync(cur,self.cid,generation,
                                  invalidate_all=bool(storyboard_task and name == 'plan_patch'))
            from shared import interactions
            interactions.invalidate(cur,self.cid)
            cur.execute("INSERT INTO tool_receipts(turn_id,call_key,result,conversation_id) VALUES (%s,%s,%s,%s)", (self.turn, key, db.encode(result),self.cid))
            db.event(cur, self.cid, "plan.updated", {"run_id": selected, "action": name}, self.turn)
        # The direct edit staged a portable object only. The next metadata read
        # will hydrate the changed run from its committed reference.
        if not video_refs:
            self.manifest = manifest
        self.memory.replace(memory, run_id=selected, ref=manifest.get(f'runs/{selected}/run_state.json'))
        if name=='plan_patch' and script_items and not user_script_edit:self.script_patch_calls+=1
        return result

    def hydrate_research_assets(self,args):
        from shared.research_selection import plan_tokens,require_input_sources
        from shared.discovery_contract import IMAGE_INDEX_MAX_BYTES
        tokens=[token.removeprefix('research_img:') for token in plan_tokens(args) if token.startswith('research_img:')]
        documents=[]
        ref_id=args.get('research_ref_id') if isinstance(args,dict) else None
        if ref_id:
            safe=checked_id(ref_id);path=self.root/'runs/_research'/(safe+'.analysis.json')
            if not path.is_file():raise ValueError('当前对话没有已确认的参考分析结果')
            documents.append(json.loads(path.read_text()))
        index=self.root/'runs/_research/cache/images_index.json'
        values={}
        if index.is_file():
            with index.open('rb') as stream:raw=stream.read(IMAGE_INDEX_MAX_BYTES+1)
            if len(raw)>IMAGE_INDEX_MAX_BYTES:raise ValueError('研究图片索引超过字节上限')
            values=json.loads(raw)
        require_input_sources(args,values,self.root)
        if tokens:
            documents.extend(values[token] for token in tokens if token in values)
        names=set(references(documents,self.root,self.manifest or {}))
        if names:hydrate_named(self.store,self.manifest,self.root,names)

    def interaction_edit(self, request):
        """Only called for an API-persisted interaction turn, never by the model."""
        if request.get('script_task_id'):
            result = self.call('script_writer_a2a', {'action': 'edit', 'task_id': request['script_task_id'],
                'expected_revision': request['script_revision'], 'script_edits': request['script_edits']})
            return self.ask_user({'gate_type': 'script_confirm', 'title': '请确认修改后的剧本',
                'script_task_id': result['task_id'], 'script_version': result['artifact_version'], 'allow_custom': True})
        self.call('plan_patch', {'run_id': request['run_id'], 'stage': 'script_doc',
                          'payload': request['script_edits'], 'script_version': request['script_version']},
                  user_script_edit=True)
        return self.ask_user({'gate_type': 'script_confirm', 'title': '请确认修改后的剧本',
                             'run_id': request['run_id'], 'allow_custom': True})

    def editable_approval(self, cur, selected, approval_id):
        """Caller holds the original conversation fence before reading consent."""
        cur.execute("SELECT id,status,run_id,phase,scope,summary FROM approvals "
                    "WHERE id=%s AND conversation_id=%s AND is_deleted=0", (checked_id(approval_id), self.cid))
        approval = cur.fetchone()
        if not approval or approval['run_id'] != selected or approval['status'] != 'pending':
            raise ValueError('这张确认卡已经失效，请刷新方案')
        from shared.generation_scope import require_current
        require_current(cur, self.cid, selected, db.decode(approval['scope']))
        return approval

    def studio_action(self, request):
        action, args = request["action"], request["args"]
        selected = run_id(args.get("run_id"))
        with db.tx() as cur:
            current = db.fence(cur, self.cid, self.lease)
            if current["active_run"] != selected:
                raise ValueError("当前方案已变更，请刷新后重试")
            approval = None
            if action == "revise_approval":
                approval = self.editable_approval(cur, selected, args['approval_id'])
        if action == "revise_approval":
            updates = args.get("updates", {})
            scope = db.decode(approval['scope'])
            if 'direct_batch' in scope:
                raise ValueError('请先暂缓本次确认，调整方案后重新获取直连报价')
            if scope.get('domain') == 'image':
                if (not isinstance(updates, dict) or not updates or set(updates) - {
                        'aspect_ratio', 'image_resolution', 'image_quality'}):
                    raise ValueError('请填写有效的图片规格')
                self.plan('plan_patch', selected, {'run_id': selected, 'stage': 'image_settings',
                    'payload': {'design_ids': scope['shot_ids'], **updates}},
                    approval_id=approval['id'])
                return self.approval(selected, {'phase': approval['phase'], 'summary': approval['summary'],
                                               'shot_ids': scope['shot_ids']})
            from shared.generation_settings import video_settings_patch
            patch = video_settings_patch(scope, updates)
            self.plan("plan_patch", selected, {"run_id":selected, **patch}, approval_id=approval['id'])
            from shared.script_confirmation import read
            with db.tx() as cur:
                confirmed = read(cur, self.cid, selected)['script_confirmed']
            if not confirmed:
                return self.ask_user({'gate_type':'script_confirm', 'title':'请确认调整规格后的剧本',
                                      'run_id':selected, 'allow_custom':True})
            return self.approval(selected, {"phase":approval["phase"], "summary":approval["summary"],
                                            "shot_ids":scope["shot_ids"]})
        if action=='post_assemble' and not args.get('approval_id'):
            return self.approval(selected,{'phase':'post','summary':'确认进入后期合片并生成最终成片','shot_ids':[]})
        if action not in {"plan_patch", "video_read", "post_assemble"}:
            raise ValueError("无效的 Studio 操作")
        return self.call(action, args)

    def refresh_generation_settings(self, selected):
        from shared import generation_scope, generation_settings
        with db.tx() as cur:
            parent = turns.assert_running(cur, self.cid, self.turn, self.lease)
            settings = generation_settings.resolve(cur, parent)
            prepared = generation_scope.read(cur, self.cid, selected)
        if settings != prepared['targets'].get('generation_settings'):
            self.plan('plan_patch', selected, {'stage':'generation_models', 'payload':settings}, model_settings=True)

    def approval(self, selected, args):
        if args.get('phase') != 'post':
            if direct_channel.current() is None:
                raise ValueError('直连生成目录未就绪，未创建订单')
            import direct_sales
            selected = run_id(selected)
            self.refresh_generation_settings(selected)
            return direct_sales.prepare(self, selected, args)
        if args['phase'] == 'post' and args.get('shot_ids'):
            raise ValueError('后期合片只支持整片范围；请移除 shot_ids 后创建确认卡，无需修改方案或重复提交生成任务')
        selected = run_id(selected)
        state = self.cli(["run-get","--run-id",selected],self.root)
        from shared import generation_scope
        prepared = generation_scope.prepare(read_state(self.root,selected),self.manifest,self.root)
        frozen = generation_scope.freeze(prepared,'post','post',['post'])
        quote = dict(estimated_credits=0, items=[dict(id='post', name='后期合片', credits=0)],
                     phase='post', domain='post', resolution=state.get('resolution'),
                     aspect_ratio=state.get('aspect_ratio'), enable_audio=None)
        self.require_filled_script(state,args)
        summary = args["summary"][:500].strip()
        if not summary:
            raise ValueError("需要说明这次生成的内容")
        from shared.script_contract import require_current_takes
        require_current_takes(state)
        from shared.post_audio import input_paths
        checked_workspace = db.fingerprint(self.manifest)
        names = sorted(set(references(input_paths(state), self.root, self.manifest)))
        index = self.root / '.post-audio-index.json'
        index.write_text(json.dumps(names, ensure_ascii=False), encoding='utf-8')
        audio = self.cli(['post-audio-preflight', '--run-id', selected, '--workspace-index', str(index)], self.root)
        quote['audio_availability'] = audio
        notice = ''.join(audio['warnings'])
        if notice: summary = (notice + '\n' + summary)[:500]
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, self.turn, self.lease)
            row = db.fence(cur, self.cid, self.lease)
            from shared.script_confirmation import require_confirmed
            require_confirmed(cur,self.cid,selected)
            current_workspace = db.fingerprint(db.decode(row['workspace']))
            if current_workspace != checked_workspace:
                raise WorkspaceChanged('工作区已更新，请重新读取方案并核对后期音频后再请求确认')
            if current_workspace!=db.fingerprint(self.manifest):
                raise WorkspaceChanged('报价期间工作区已更新，请重新读取方案')
            generation_scope.require_current(cur,self.cid,selected,frozen)
            scope=frozen
            dedupe=db.fingerprint([self.turn,selected,args['phase'],scope])
            cur.execute("SELECT id,scope,status FROM approvals WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0 LIMIT 2",(self.cid,dedupe))
            matches=cur.fetchall()
            if len(matches)>1:raise RuntimeError('Approval idempotency projection contains duplicates')
            if matches:
                item=matches[0]
                return {"approval_id": item["id"], "status": item["status"], "quote": quote}
            approval_limit=configured('APPROVAL_ACTIVE_LIMIT')
            cur.execute("SELECT id FROM approvals FORCE INDEX(ix_approval_conv) WHERE conversation_id=%s AND status IN ('pending','approved') AND is_deleted=0 ORDER BY id LIMIT %s",
                        (self.cid,approval_limit))
            if len(cur.fetchall())>=approval_limit:raise ValueError('当前方案的确认记录较多，请先修改方案使旧确认失效后再继续')
            approval_id = db.ident()
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (approval_id, self.cid, selected, args["phase"],dedupe, summary, db.encode(scope)))
            from shared.materials import inherit
            inherit(cur,'turn',self.turn,'approval',approval_id,self.cid)
            payload = {"id": approval_id, "phase": args["phase"], "run_id": selected, "summary": summary, "quote": quote}
            db.event(cur, self.cid, "approval.required", payload, self.turn)
        return {"approval_id": approval_id, "status": "pending", "quote": quote}

    @staticmethod
    def compiled_script(shot):
        spec=shot.get('shot_spec') if isinstance(shot.get('shot_spec'),dict) else {}
        mode=str(shot.get('dialogue_mode') or spec.get('dialogue_mode') or '').strip().lower()
        if spec.get('audio_enabled') is False or mode=='none':return True
        if str(shot.get('dialogue_text') or '').strip():return True
        lines=shot.get('dialogue_lines') or spec.get('dialogue_lines') or []
        return any(isinstance(line,dict) and str(line.get('text') or line.get('dialogue') or '').strip() for line in lines)

    @classmethod
    def require_script_batch(cls,state,payload,prior_calls,batch_size):
        items=payload.get('items') or payload.get('scenes') or payload.get('shots') or []
        if not isinstance(items,list):return
        if len(items)>batch_size:raise ValueError(f'单次剧本补丁最多包含 {batch_size} 个镜头，请按配置分批提交')
        incoming={str(item.get('shot_id') or item.get('beat_id') or item.get('scene_id') or '')
                  for item in items if isinstance(item,dict)}
        remaining=[shot['shot_id'] for shot in state.get('video_shots',[])
                   if shot.get('shot_state')=='generate' and not cls.compiled_script(shot) and shot.get('shot_id') not in incoming]
        if batch_size > 1 and prior_calls >= 1 and len(items) == 1 and remaining:
            raise ValueError(f'本轮还有多个镜头缺少剧本，请按每批最多 {batch_size} 个镜头提交同一个 script items 列表；最后一批可为单镜：'+', '.join(remaining))

    @staticmethod
    def script_patch_items(stage, payload):
        operations = ([{'stage':stage, 'payload':payload}] if stage != 'batch' else
                      payload.get('operations') or payload.get('ops') or [])
        if not isinstance(operations, list) or not 1 <= len(operations) <= 32:
            raise ValueError('计划补丁一次最多包含 32 个操作')
        items = []
        for operation in operations:
            if not isinstance(operation, dict) or operation.get('stage') == 'batch':
                raise ValueError('计划补丁不能嵌套 batch')
            data = operation.get('payload') or {}
            if not isinstance(data, dict):raise ValueError('计划补丁 payload 必须是对象')
            if operation.get('stage') == 'script_doc':
                from shared.script_contract import validate_edits
                rows = validate_edits(data).get('shots_outline') or []
            elif operation.get('stage') == 'script':
                rows = data.get('items') or data.get('scenes') or data.get('shots') or []
            else:continue
            if not isinstance(rows, list):raise ValueError('剧本镜头必须是列表')
            items.extend(rows)
        return items

    @staticmethod
    def require_filled_script(state,args):
        if args.get('phase') not in {'smoke','batch'}:return
        summary=state.get('summary') or {}
        needs=bool(summary.get('has_script_stage') or state.get('script_stage'))
        # A stage label is not proof that structured dialogue reached the
        # executable shots. Only compiled shot fields can authorize paid work.
        if not needs:return
        generated=[shot for shot in state.get('video_shots',[]) if shot.get('shot_state')=='generate']
        requested=set(args.get('shot_ids') or [])
        if requested:targets=[shot for shot in generated if shot.get('shot_id') in requested]
        elif args['phase']=='smoke':
            hero=summary.get('hero_smoke_shot_id');targets=[shot for shot in generated if shot.get('shot_id')==hero][:1]
        else:targets=[shot for shot in generated if shot.get('status')!='completed']
        targets=targets or generated[:1]
        missing=[]
        for shot in targets:
            if not Tools.compiled_script(shot):missing.append(str(shot.get('shot_id') or ''))
        if missing:
            raise ValueError('以下待拍镜头还没有写清具体台词、说话人与动作：'+', '.join(missing)+
                             '。请先用 plan_patch(stage="script") 补全，避免角色念占位文字或朗读分镜说明')

    def ask_user(self, args):
        from shared import interactions
        media_deadline = monotonic() + configured('DSH_TOOL_TIMEOUT_SECONDS') - 15
        if 'parallel' in args:
            primary = dict(args)
            extra = primary.pop('parallel')
            if not isinstance(extra, list) or not 1 <= len(extra) < interactions.MAX_ACTIVE:
                raise ValueError('parallel 须附加 1 至 3 个独立问题')
            cards = [primary, *extra]
            for item in cards:
                if not isinstance(item, dict) or 'parallel' in item or item.get('gate_type') not in interactions.PARALLEL_KINDS:
                    raise ValueError('仅独立选择可并行，不允许嵌套、剧本或设计审看')
                validate('ask_user', item)
                if any(key in item for key in ('refresh_of', 'expected_revision', 'original_blueprint_id')):
                    raise ValueError('原片直发和刷新必须单独处理')
            if sum(len(item.get('options', [])) for item in cards) > interactions.MAX_OPTIONS:
                raise ValueError('并行选择总计最多 12 项')
            prepared = [self._prepare_card(item, media_deadline) for item in cards]
            with db.tx() as cur:
                saved = interactions.create_group(cur, self.cid, self.turn, self.lease, prepared)
            self.waiting_interaction = next((item['id'] for item in saved if item['status'] in interactions.ACTIVE), None)
            return {'question_group': saved[0]['question_group'], 'cards': [
                {key:item[key] for key in ('id','title','revision','status')} for item in saved]}
        spec, resolved, workspace = self._prepare_card(args, media_deadline)
        with db.tx() as cur:
            card = interactions.create(cur, self.cid, self.turn, self.lease, spec, workspace=workspace, resolved=resolved)
        if card['status'] in interactions.ACTIVE:
            self.waiting_interaction = card['id']
        return card

    def _prepare_card(self, args, media_deadline):
        from shared import interactions, interaction_media, script_confirmation
        def media_check():
            if self.check:
                self.check()
            if monotonic() >= media_deadline:
                from shared.errors import Failure, OperationError
                raise OperationError(Failure('interaction_media_timeout', '选项预览准备已达到本次时限',
                    'interaction_preview', '保留当前选择，核查原预览准备结果', False, 'none'))
        spec = template_original.prepare_card(_refresh_spec(self.source, self.request, args), self.originals)
        if spec['gate_type'] == 'catalog_assets':
            spec.setdefault('media_modality', 'image')
            spec.setdefault('selection_mode', 'multi')
        modality = spec.setdefault('media_modality', 'script' if spec['gate_type'] == 'script_confirm' else 'text')
        # Bound and whitelist all fields before any filesystem or remote work.
        placeholders = {item.get('id'): {'media': [{'kind': modality}]} for item in spec.get('options', [])
                        if isinstance(item, dict) and isinstance(item.get('id'), str)}
        if modality == 'script':
            placeholders.update(script_doc={'title': 'validation'}, plan_version='0' * 64)
            if 'script_task_id' in spec:
                placeholders.update(script_artifact={'scenes': []}, script_hash='0' * 64,
                    script_version=spec.get('script_version'), script_revision=1)
        interactions.normalize(spec, placeholders)
        design_review = spec['gate_type']=='design_review'
        needs_lookup = not design_review and modality in {'image', 'video'} and any(
            not str(item.get('ref_token', '')).startswith('asset:') for item in spec['options'])
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, self.turn, self.lease)
            current = db.fence(cur, self.cid, self.lease)
            workspace = db.decode(current['workspace']) or {}
            if needs_lookup:
                from shared.materials import pin_runtime_dependencies
                pin_runtime_dependencies(cur, self.cid, 'turn', self.turn)
            if design_review:
                from shared.design_reviews import resolve
                resolved = resolve(cur,self.cid,spec)
            elif modality == 'script':
                if spec.get('script_task_id'):
                    from shared import scriptwriters
                    writer_task = scriptwriters.read(cur, self.cid, spec['script_task_id'])
                    if writer_task['status'] != 'completed' or writer_task['artifact_version'] != spec['script_version']:
                        raise ValueError('编剧稿件已变化或未完成，请读取最新版本')
                else:
                    resolved = script_confirmation.read(cur, self.cid, spec['run_id'])
            elif modality in {'image', 'video'}:
                tokens = [item['ref_token'] for item in spec['options'] if str(item.get('ref_token', '')).startswith('asset:')]
                attachments = interaction_media.assets(cur, self.cid, tokens)
                resolved = {item['id']: attachments[item['ref_token']] for item in spec['options'] if item.get('ref_token') in attachments}
            else:
                resolved = {}
        if modality == 'script' and spec.get('script_task_id'):
            from scriptwriter import Runtime
            from shared.script_pages import freeze
            runtime = Runtime(self)
            resolved = script_confirmation.writer_card(writer_task, runtime.current_session(writer_task))
            resolved = freeze(resolved, runtime.store, self.root, deadline=media_deadline, check=media_check)
        if modality in {'image', 'video'}:
            if needs_lookup and configured('LIBRARY_SYNC_ENABLED'):
                from shared.library_paths import attach_task_refs, current as current_material_view
                attach_task_refs(self.library_root or current_material_view(), 'turn', self.turn)
            self.restore_metadata(current['workspace'])
            remaining = [item for item in spec['options'] if item['id'] not in resolved]
            if remaining:
                lookup = {**spec, 'options': remaining}
                raw = public(self.cli(['gate-resolve', '--spec-json', db.encode(lookup), '--conversation-id', self.cid], self.root,
                                      check=media_check), self.root)
                resolved.update(interaction_media.freeze(raw, lookup, workspace, self.store,
                                                        check=media_check, deadline=media_deadline))
            for media in resolved.values():
                if not any(item['kind'] == modality or modality == 'video' and item['kind'] == 'source' for item in media['media']):
                    raise ValueError('选项媒体类型与卡片不匹配')
        media_check()
        return spec, resolved, db.fingerprint(workspace)

    def submit(self, name, selected, args, *, analysis_operation=None):
        from shared.media import submit
        from shared.media_workspace import KINDS
        key = db.fingerprint([name, selected, args] + ([analysis_operation] if analysis_operation else []))
        if self.background_job:
            known = list(self.background_jobs.values())
            duplicate = any(item['key'] == key for item in known)
            pair = (configured('MEDIA_RESEARCH_PARALLEL_ENABLED') and len(known) == 1
                    and ((name == 'reference_analyze' and known[0]['kind'] in KINDS - {'reference_analyze'})
                         or (known[0]['kind'] == 'reference_analyze' and name in KINDS - {'reference_analyze'})))
            if not duplicate and not pair:
                raise ValueError("本轮已提交后台任务；仅可配对一个独立搜索与一个视频解析，请等待任务卡更新")
        if name == 'run_generation':
            if direct_channel.current() is None:
                raise ValueError('直连生成目录未就绪，未创建订单')
            import direct_sales
            result = direct_sales.prepare(self, selected, args, submit=True)
        else:
            result = submit(self.cid, self.lease, self.turn, name, selected, args,analysis_operation=analysis_operation)
        if result["status"] in {"queued", "running"}:
            self.background_jobs.setdefault(result['job_id'], {'key': key, 'kind': name})
            self.background_job = self.background_job or result["job_id"]
        return result

    def should_yield(self, input_id=None):
        context = self.for_input(input_id)
        if context.waiting_interaction is not None:
            return 'interaction'
        if context.original_sent:
            return 'original'
        return 'job' if context.background_job is not None else False


def validate_plan_data(value, *, reference_payload=None):
    """Protect paths and upstream project identity from editable plan content."""
    if isinstance(value, dict):
        for key, item in value.items():
            if (key == direct_video_refs.FIELD or
                    key in direct_video_refs.KEYS and value is not reference_payload):
                raise ValueError('请仅在 bind_uploads 中用明确的镜头和附件编号绑定视频参考')
            if key in {"original_clip_audio_requested", "generation_auth", "script_confirmed", "script_confirmed_version", "confirmed_hash",
                       "generation_settings", "_generation_settings",
                       "confirmed_dialogue", "confirmed_raw_prompt", "confirmed_manual_prompt",
                       "confirmed_audio_enabled", "confirmed_style_name", "script_lineage",
                       "consumed_job_id", "approved_run_id", "approved_shot_ids", "approved_design_ids",
                       "updream_project_id", "project_id", "project_url", "conversation_id", "run_id", "local_path",
                       "source_path", "path", "output_dir", "cloud_asset_id", "uri", "url"}:
                if key != "run_id" or not isinstance(item, str) or not re.fullmatch(r"[\w.-]{1,100}", item):
                    raise ValueError(f"字段 {key} 由服务管理")
            validate_plan_data(item,reference_payload=reference_payload)
    elif isinstance(value, list):
        for item in value:
            validate_plan_data(item,reference_payload=reference_payload)
    elif isinstance(value, str) and value.startswith(("/", "file:", "../", "{conversation-", "{template-")):
        raise ValueError("此参数不能引用文件路径")
