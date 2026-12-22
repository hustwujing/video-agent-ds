import json
import logging
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from time import perf_counter

from .settings import BUSINESS, DATA, ROOT
from . import process, telemetry as obs
from .runtime_config import OPTIONS as CONFIG_OPTIONS, value as configured
from .errors import Cancelled, Failure, OPERATIONS, OperationError, provider_failure, record, safe_reason
from .library_paths import pinned,current

IDENTIFIER = r"^[\w.-]{1,100}$"
MEDIA = {"run_generation", "post_assemble", "extract_qc", "media_preprocess", "video_read",
         "reference_discover","reference_analyze","extract_style_frame","image_search"}
REMOTE_MEDIA = {"run_generation","video_read","reference_discover","reference_analyze","image_search"}


def run_cli(arguments, root, **options):
    with pinned():
        return _run_cli(arguments,root,**options)


def _forward_child_line(raw,operation,job=None,*,progress=None):
    if len(raw)>256*1024:return
    line=raw.decode(errors='replace') if isinstance(raw,bytes) else raw
    if line.startswith('[PROGRESS] '):
        if progress is None:return
        try:entry=json.loads(line[len('[PROGRESS] '):])
        except ValueError:return
        progress(entry)
        return
    if not line.startswith("{"):return
    try:
        entry = json.loads(line)
    except ValueError:
        return
    if not isinstance(entry, dict) or entry.get("service") != "edit-cli":
        return
    if entry.get('event') in ('generation.download_failed', 'generation.download_completed'):
        from .transfers import public_peer
        from .errors import artifact_download_error
        phase = entry.get('phase')
        if phase not in ('resolve', 'connect_send', 'headers', 'response', 'body', 'file', 'verify', 'publish'):
            return
        metrics = ('duration_ms', 'received_bytes', 'expected_bytes', 'redirects', 'bytes_per_second',
                   'resolve_ms', 'sent_ms', 'headers_ms', 'first_byte_ms')
        numbers = {key: entry[key] for key in metrics
                   if type(entry.get(key)) is int and 0 <= entry[key] <= 2**63-1}
        if type(entry.get('http_status')) is int and 100 <= entry['http_status'] <= 599:
            numbers['http_status'] = entry['http_status']
        peer = public_peer(entry.get('peer_ip'))
        fields = dict(numbers, transport_phase=phase)
        if peer:
            fields['peer_ip'] = peer
        if job and type(job.get('collection_retries')) is int:
            fields['collection_retries'] = job['collection_retries']
        if entry['event'] == 'generation.download_failed':
            code = artifact_download_error(None, entry.get('error_code'))['data']['cause']
            obs.event('generation.download_failed', level=logging.ERROR, error_phase='collection',
                      error_code=code, **fields)
        elif phase == 'publish' and numbers.get('http_status') == 200 and numbers.get('received_bytes'):
            obs.event('generation.download_completed', **fields)
        return
    if entry.get('event') == 'generation.image_worker_failed':
        # The child already restricts exception chains to three exceptions and
        # eight stack sites, with credentials and URLs removed. Keep the safe
        # failure observable at INFO even though the CLI returns a valid result.
        obs.event('generation.image_worker_failed',
                  design_id=str(entry.get('design_id') or '')[:100],
                  error=entry.get('error'), exceptions=entry.get('exceptions'))
        return
    if "direction" in entry:
        obs.capture("cli.child", "output", entry, fields={"operation": operation})
    elif entry.get('event') == 'reference.detail_unavailable':
        # Only a completed read-only metadata GET; never trust child identity,
        # arbitrary strings, URLs or response bodies at this log boundary.
        status = entry.get('status')
        if type(status) is int and 100 <= status <= 599 and status != 200:
            from .reference_response import safe_response_diagnostic
            diagnostic = safe_response_diagnostic(entry.get('response_diagnostic'))
            if diagnostic.get('response_status') != status:
                diagnostic = {}
            obs.event('reference.detail_unavailable', level=logging.ERROR, status=status,
                      response_diagnostic=diagnostic,
                      error_code='reference_detail_http_error', error_phase='reference_metadata',
                      side_effect_state='none', reason='bilibili_detail_http_non200', retry_limit=0)
    elif entry.get('event') in ('discovery.request_failed', 'discovery.receipt_unconfirmed'):
        from .error_diagnostics import observed_boundary
        if not job or job['kind'] not in ('image_search','reference_discover','reference_analyze'):
            return
        key = entry.get('request_key')
        if not isinstance(key,str) or not re.fullmatch(r'[0-9a-f]{32}',key):
            return
        fields = {}
        for name in ('error_code','original_error_code','error_phase','side_effect_state'):
            value = entry.get(name)
            if isinstance(value,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}',value):
                fields[name] = value
        obs.event(entry['event'],level=logging.ERROR,job_id=job['id'],request_key=key,
                  boundary=observed_boundary(entry),**fields)
    elif entry.get('event') == 'reference.pre_search':
        stage, hits = entry.get('stage'), entry.get('hits')
        if (operation in ('reference-discover', 'reference-analyze', 'image-search')
                and stage in ('video_search', 'article_search') and type(hits) is int and 0 <= hits <= 20):
            obs.event('reference.pre_search', stage=stage, hits=hits)
    elif entry.get('event') == 'reference.search_outcome':
        from .discovery_diagnostics import ReferenceSourceError
        if operation not in {'reference-discover', 'reference-analyze', 'image-search'}:
            return
        try:
            error = ReferenceSourceError(entry.get('stage'), entry.get('reason'),
                                         status=entry.get('http_status'), api_code=entry.get('api_code'),
                                         diagnostic=entry.get('response_diagnostic'))
        except (ValueError, TypeError):
            return
        if (entry.get('outcome') != 'unavailable'
                or error.reason == 'http_non200' and error.status is None
                or error.reason == 'api_rejected' and error.api_code is None):
            return
        obs.event('reference.search_outcome', level=logging.ERROR, stage=error.stage,
                  reason=error.reason, outcome='unavailable', error_code='reference_source_unavailable',
                  error_phase='reference_metadata', side_effect_state='none', retry_limit=0,
                  response_diagnostic=error.diagnostic, **error.data)
    elif entry.get('event') in {'updream.generate.invoked', 'updream.generate.evidence_unavailable'}:
        if not job or entry.get('job_id') != job.get('id') or operation != 'run-generation':
            return
        state = entry.get('invocation_state')
        if state not in {'returned', 'timeout'}:
            return
        if entry['event'] == 'updream.generate.evidence_unavailable':
            reason = entry.get('reason')
            if reason in {'original_parameters_unavailable', 'original_request_identity_unavailable',
                          'original_parameters_changed_during_invocation',
                          'original_parameters_unavailable_after_invocation'}:
                obs.event(entry['event'], level=logging.WARNING, job_id=job['id'],
                          reason=reason, invocation_state=state)
            return
        hashes = ('request_key', 'params_sha256', 'ref_images_order_sha256')
        if any(not isinstance(entry.get(key), str) or not re.fullmatch(r'[0-9a-f]{64}', entry[key]) for key in hashes):
            return
        refs, duration, kind = entry.get('ref_images_sha256'), entry.get('duration'), entry.get('generate_type')
        if (not isinstance(refs, list) or len(refs) > 32
                or any(not isinstance(ref, str) or not re.fullmatch(r'[0-9a-f]{64}', ref) for ref in refs)
                or type(entry.get('ref_images_count')) is not int or entry['ref_images_count'] != len(refs)
                or type(entry.get('params_bytes')) is not int or not 0 < entry['params_bytes'] <= 1024**2
                or type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400
                or not isinstance(kind, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', kind)):
            return
        fields = {key: entry[key] for key in (*hashes, 'params_bytes', 'ref_images_sha256',
                                             'ref_images_count', 'duration', 'generate_type')}
        obs.event(entry['event'], job_id=job['id'], invocation_state=state, **fields)
    elif isinstance(entry.get('event'),str) and re.fullmatch(r'video_review\.[a-z_]{1,64}',entry['event']):
        # Original review receipts and failures must survive the CLI boundary.
        # Accept only diagnostic scalars; never forward model response bodies.
        fields={}
        for key in ('request_key','error_code','error_type','error_phase','side_effect_state'):
            item=entry.get(key)
            if isinstance(item,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}',item):
                fields[key]=item
        for key in ('used','limit','remaining_ms','output_budget','result_count','failed_attempt','retry_limit'):
            item=entry.get(key)
            if type(item) is int and 0<=item<=2**63-1:
                fields[key]=item
        if type(entry.get('model_completed')) is bool:
            fields['model_completed']=entry['model_completed']
        if isinstance(entry.get('reason'),str):
            fields['reason']=safe_reason(entry['reason'])
        obs.event(entry['event'],level=logging.ERROR if fields.get('error_code') else logging.INFO,**fields)
    elif entry.get('event') in {'provider.asset_upload.failed', 'provider.asset_query.failed',
                               'provider.asset_receipt.failed'}:
        from .error_diagnostics import safe_diagnostic
        phase = entry['event'].split('.')[1].removeprefix('asset_')
        fields = {}
        for key in ('upstream_error_code', 'backend_code'):
            item = entry.get(key)
            if isinstance(item, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,47}', item):
                fields[key] = item
        if type(entry.get('exit_code')) is int and -(2**31) <= entry['exit_code'] <= 2**31:
            fields['exit_code'] = entry['exit_code']
        obs.event(entry['event'], level=logging.ERROR, error_code='provider_asset_' + phase + '_failed',
                  error_phase='provider_input_transfer', reason=safe_reason(entry.get('reason')),
                  diagnostic=safe_diagnostic(entry.get('diagnostic')), **fields)
    elif isinstance(entry.get("event"), str) and entry["event"].startswith(("provider.","sandbox.","vision.")):
        allowed={"item_id","media_kind","provider_job_id","sandbox_id","status","error_code","duration_ms","attempt_age_ms","reason","current","limit","vision_request_id","vision_model","phase","previous_phase","previous_phase_ms","phase_durations_ms","first_signal_ms","first_content_ms","response_bytes","reasoning_chars","output_chars","gateway_request_id","outcome","elapsed_ms","error_type","frames"}
        allowed.update({'request_key','provider_node_id','provider_project_id','tier','errno','timeout_seconds','exit_code','upstream_error_code',
                        'error_phase','side_effect_state'})
        if entry['event'] in ('vision.headers','vision.end'):
            for field in ('request_bytes','max_output_tokens'):
                if type(entry.get(field)) is int and 0 <= entry[field] <= 2**63-1:
                    allowed.add(field)
        if entry.get('finish_reason') in {'length','stop','content_filter','tool_calls'}:
            allowed.add('finish_reason')
        from .error_diagnostics import safe_diagnostic
        diagnostic = safe_diagnostic(entry.get('diagnostic'))
        obs.event(entry["event"],emitted_at=int(entry["ts"]*1000) if type(entry.get("ts")) in (int,float) else None,**{k:v for k,v in entry.items() if k in allowed}, **({"diagnostic": diagnostic} if diagnostic else {}))


def _run_cli(arguments, root, *, editing=False, job=None, timeout=45, check=None):
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "TZ", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
           or editing and (key.startswith("VIDEO_AGENT_EDIT_SANDBOX_") or key.startswith("UPDREAM_"))}
    env.update({
        "VIDEO_AGENT_OWNER_ID": root.name,
        "VIDEO_AGENT_WORKSPACES_DIR": str(root.parent),
        "VIDEO_AGENT_EDIT_BACKEND": "aliyun",
        "UPDREAM_NO_TELEMETRY": "1",
        "TMPDIR": str(root),
        "PYTHONPATH": os.pathsep.join(map(str, (BUSINESS, ROOT, ROOT / "edit-worker"))),
        "HOME": str(root),
        "XIAOBAI_DATA": str(DATA),
        "VIDEO_AGENT_TEMPLATES_ROOT": str(current()),
    })
    # Every CLI uses the same validated local-ASR budgets as its host. This
    # covers review/reference analysis and post-processing without copying
    # arbitrary environment values or relying on matching defaults.
    for name in CONFIG_OPTIONS:
        if name.startswith('ASR_') or name in {
                'STORYBOARD_REVISION_STATE_BYTES', 'GENERATION_SCOPE_TARGET_LIMIT',
                'GENERATION_INPUT_MAX_BYTES', 'GENERATION_INPUT_STORAGE_SECONDS', 'CLI_MAX_OUTPUT_BYTES',
                'TRANSFER_SECONDS', 'TRANSFER_SOCKET_SECONDS', 'TRANSFER_MAX_REDIRECTS', 'MAX_UPLOAD_BYTES'}:
            env['XIAOBAI_'+name]=str(configured(name))
    if job and job['kind']=='reference_analyze':
        from . import video_analysis
        scope = video_analysis.model_scope(job)
        env['XIAOBAI_ANALYSIS_FROZEN_MODEL'] = scope['effective_settings']['model']
        for name in CONFIG_OPTIONS:
            if name.startswith(('VIDEO_ANALYSIS_', 'AGENT_PROFILE_', 'AGENT_ALLOWED_')):
                env['XIAOBAI_'+name]=str(configured(name))
        for key in ('XIAOBAI_VIDEO_ANALYSIS_MODEL','XIAOBAI_VIDEO_ANALYSIS_ALLOWED_MODELS'):
            if key in os.environ:env[key]=os.environ[key]
        for name in ('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT','REFERENCE_ANALYSIS_TIMEOUT_SECONDS'):
            env['XIAOBAI_'+name]=str(configured(name))
    if arguments[0] in {'storyboard-protocol', 'scriptwriter-protocol'}:
        # Host and pure protocol child share identical byte/round bounds.
        prefix = 'XIAOBAI_SCRIPT_WRITER_' if arguments[0] == 'scriptwriter-protocol' else 'XIAOBAI_STORYBOARD_'
        env.update({key: raw for key, raw in os.environ.items() if key.startswith(prefix)
                    and key.removeprefix('XIAOBAI_') in CONFIG_OPTIONS})
    if job and job["kind"] in REMOTE_MEDIA:
        env["XIAOBAI_SERVICE"] = "edit-cli"
        env.update({key: value for key, value in os.environ.items() if key.startswith("XIAOBAI_DB_")})
        if job['kind']=='run_generation':
            if job.get('collection_retries', 0) >= configured('MEDIA_COLLECTION_RETRIES'):
                env['XIAOBAI_MEDIA_COLLECTION_EXHAUSTED'] = '1'
            for role in ('IMAGE', 'VIDEO'):
                for suffix in ('MODEL', 'ALLOWED_MODELS'):
                    key = 'XIAOBAI_' + role + '_' + suffix
                    if key in os.environ:env[key] = os.environ[key]
            env['XIAOBAI_AGENT_ALLOWED_MODEL_LIMIT'] = str(configured('AGENT_ALLOWED_MODEL_LIMIT'))
            if os.getenv('XIAOBAI_PROVIDER_ACCOUNT_ID'):
                env['XIAOBAI_PROVIDER_ACCOUNT_ID']=os.environ['XIAOBAI_PROVIDER_ACCOUNT_ID']
            for name in ('GENERATION_CONCURRENCY','EXTERNAL_RECONCILE_REQUEST_SECONDS',
                         'PROVIDER_INFLIGHT_LIMIT','PROVIDER_REQUESTS_PER_MINUTE','PROVIDER_ASSET_RECOVERY_PAGES',
                         'PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS','PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS',
                         'PROVIDER_AUDIO_UNKNOWN_RELEASE_SECONDS','PROVIDER_MUSIC_UNKNOWN_RELEASE_SECONDS','PROVIDER_TEXT_UNKNOWN_RELEASE_SECONDS',
                         'PROVIDER_IMAGE_INFLIGHT_LIMIT','PROVIDER_VIDEO_INFLIGHT_LIMIT',
                         'PROVIDER_IMAGE_REQUESTS_PER_MINUTE','PROVIDER_VIDEO_REQUESTS_PER_MINUTE'):
                env['XIAOBAI_'+name]=str(configured(name))
        env["XIAOBAI_MEDIA_JOB_ID"] = job["id"]
        env["XIAOBAI_MEDIA_JOB_LEASE"] = job["lease"]
        if job['kind'] in {'reference_discover', 'reference_analyze', 'image_search'}:
            from .bili_search import environment
            env.update(environment())
            env['XIAOBAI_BILI_SEARCH_DETAIL_ENABLED'] = str(configured('BILI_SEARCH_DETAIL_ENABLED'))
        if job['kind'] in {'video_read','reference_discover','reference_analyze','image_search'}:
            env.update({key:val for key,val in os.environ.items() if key.startswith(('XIAOBAI_VISION_','XIAOBAI_VIDEO_REVIEW_','XIAOBAI_DISCOVERY_')) or key=='BILIBILI_LLM_GATEWAY_API_KEY'})
            if not env.get('BILIBILI_LLM_GATEWAY_API_KEY'):
                path=Path(os.getenv('XIAOBAI_VISION_API_KEY_FILE',str(DATA/'vision-api-key')))
                if path.is_file():
                    with path.open() as secret:credential=secret.read(8193).strip()
                    if len(credential)>8192 or '\n' in credential:raise ValueError('Invalid private vision credential file')
                    env['BILIBILI_LLM_GATEWAY_API_KEY']=credential
        if obs.context.get().get('root_turn_id'):env['XIAOBAI_ROOT_TURN_ID']=obs.context.get()['root_turn_id']
        if job.get("recovery_only"):
            env["XIAOBAI_MEDIA_RECOVERY_ONLY"] = "1"
        if obs.trace_id():
            env["XIAOBAI_TRACE_ID"] = obs.trace_id()
        if obs.debug_enabled():
            env["XIAOBAI_LOG_LEVEL"] = "DEBUG"
            env["XIAOBAI_DIAGNOSTIC_STDERR"] = "1"
    launch = [sys.executable, "-m", "core.owner_exec", sys.executable, "-m", "core.cli", *arguments]
    operation = arguments[0]
    effect = 'unknown' if job and job['kind'] in REMOTE_MEDIA else 'none'
    label = OPERATIONS.get(operation.replace("-", "_"), operation)
    obs.event("cli.start", operation=operation)
    obs.capture("cli", "input", arguments, fields={"operation": operation})
    clock = perf_counter()
    completed=None;streamed_lines=0;forward_errors=0
    from .child_progress import ReferenceProgress
    progress = ReferenceProgress(job, operation)
    def forward(line):
        nonlocal streamed_lines,forward_errors
        streamed_lines+=1
        try:_forward_child_line(line,operation,job,progress=progress)
        except Exception:forward_errors+=1  # Diagnostics cannot interrupt work.
    try:
        from .generation_channel import archive_channel
        with archive_channel(job, env, check) as options:
            completed = process.run(launch, cwd=BUSINESS, env=env, timeout=timeout, check=check,
                                    on_stderr=forward, output_limit=configured("CLI_MAX_OUTPUT_BYTES"), **options)
    except process.OutputLimitExceeded as error:
        raise OperationError(Failure('cli_output_too_large',f'{label}返回内容超过读取上限','result_validation',
                                     '使用原任务编号核对结果，避免重复提交生成',False,'unknown')) from error
    except subprocess.TimeoutExpired as error:
        raise OperationError(Failure("cli_timeout", f"{label}执行超时", "execution",
                                     "使用排查编号确认任务状态", False,
                                     effect)) from error
    finally:
        obs.event("cli.end", operation=operation, exit_code=completed.returncode if completed else None,
                  duration_ms=round((perf_counter()-clock)*1000),diagnostic_forward_errors=forward_errors)
    from .error_diagnostics import ResponseProbe
    probe = ResponseProbe()
    parse_error = None
    try:
        value = None
        value = probe.decode(completed.stdout)
        probe.require(value, dict, 'root')
        probe.require(value.get('ok'), bool, 'ok')
        if value['ok']:
            probe.phase = 'result_missing'
            if 'data' not in value and 'result' not in value:
                raise ValueError('Missing CLI result')
        else:
            detail = probe.require(value.get('error'), dict, 'error')
            category = probe.require(detail.get('type'), str, 'error_type')
            if not category:
                raise ValueError('Missing CLI error type')
            if category == 'OperationError':
                for field in ('code','message','phase','guidance','side_effect_state'):
                    probe.require(detail.get(field), str, 'error_' + field)
                if (detail['side_effect_state'] not in ('none','accepted','completed','unknown')
                        or not detail['code'] or not detail['message'] or not detail['phase']
                        or type(detail.get('retryable',False)) is not bool):
                    raise ValueError('Invalid CLI failure contract')
    except (UnicodeError, ValueError, RecursionError) as error:
        parse_error = error
        obs.capture("cli", "output", {"stdout": completed.stdout[-8192:].decode(errors="replace"),
                                      "stderr": completed.stderr[-8192:].decode(errors="replace")})
    if parse_error is not None or not isinstance(value,dict) or value.get('ok') is not True or completed.returncode:
        from .failure_diagnostics import record as record_failure
        record_failure(operation,completed,value,diagnostic=probe.snapshot(parse_error))
    if parse_error is not None:
        raise OperationError(Failure("cli_invalid_response", f"{label}程序未返回有效结果", "result_validation",
                                     "使用排查编号核对原任务和程序输出，避免重复提交", False, effect))
    stderr = completed.stderr.decode(errors="replace")
    if not streamed_lines:
        for line in stderr.splitlines():forward(line)
    obs.capture("cli", "output", {"result": value, "stderr": stderr[-16384:]}, fields={"operation": operation})
    if not value["ok"]:
        error = record(value.get("error"))
        kind = error.get("type")
        if kind == "Cancelled":
            raise Cancelled()
        if kind == "LeaseLost":
            from .db import LeaseLost
            raise LeaseLost()
        if kind == "PermissionError":
            material = operation in {"plan-init", "plan-patch"}
            failure = Failure(
                "material_view_access_denied" if material else "cli_permission_denied",
                "当前素材暂时无法用于建立方案" if material else f"{label}无法访问所需文件",
                "material_access" if material else "filesystem_access",
                "本轮不要重复建方案；请使用排查编号检查素材视图权限" if material else "使用排查编号检查文件访问权限",
            )
            log_cli_failure(operation, kind, failure, completed.returncode)
            raise OperationError(failure)
        if kind == "OperationError" and all(isinstance(error.get(field), str) for field in
                                            ("code", "message", "phase", "guidance", "side_effect_state")):
            raise OperationError(Failure(error["code"], error["message"], error["phase"], error["guidance"],
                                         error.get("retryable") is True, error["side_effect_state"]))
        failure = provider_failure(error.get("code"))
        if failure:
            raise OperationError(failure)
        if kind in ('KeyError','JSONDecodeError','UnicodeDecodeError','TypeError','IndexError'):
            reasons = {'KeyError':'处理数据时缺少必需字段','TypeError':'处理数据时类型不匹配',
                       'IndexError':'处理数据时缺少所需条目','JSONDecodeError':'无法解析 JSON 数据',
                       'UnicodeDecodeError':'无法解码文本数据'}
            failure = Failure('cli_data_invalid', f'{label}：{reasons[kind]}', 'result_validation',
                              '请保留排查编号核对原任务，避免重复提交', False, effect)
            log_cli_failure(operation, kind, failure, completed.returncode)
            raise OperationError(failure)
        if kind in ("ValueError", "FileNotFoundError"):
            message = safe_reason(error.get("message")) or "参数无效，或当前对话缺少方案或素材"
            raise OperationError(Failure("media_input_missing" if kind == "FileNotFoundError" else "invalid_input",
                                         f"{label}：{message}", "input_validation", "检查当前素材和输入参数"))
        failure = Failure("cli_execution_failed", f"{label}程序执行异常", "execution",
                          "使用排查编号查看该步骤的程序日志", False, effect)
        log_cli_failure(operation, kind, failure, completed.returncode)
        raise OperationError(failure)
    if completed.returncode:
        raise OperationError(Failure("cli_exit_error", f"{label}程序异常退出（代码 {completed.returncode}）",
                                     "execution", "使用排查编号查看程序日志", False, effect))
    return value.get("data", value.get("result", value))


def log_cli_failure(operation, kind, failure, exit_code):
    exception = kind if isinstance(kind, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', kind) else 'unclassified'
    obs.event('cli.failed', operation=operation, error_type=exception, error_code=failure.code,
              error_phase=failure.phase, reason=failure.code, exit_code=exit_code,
              retryable=failure.retryable, side_effect_state=failure.side_effect_state)


def run_id(value):
    if not isinstance(value, str) or not re.fullmatch(IDENTIFIER, value) or value in {".", ".."}:
        raise ValueError("计划 ID 无效")
    return value


def checked_id(value):
    return run_id(value)


def allowed_source(root, source):
    from .objects import WORKSPACE, REPOSITORY
    from .library_paths import current
    from pathlib import Path

    if source.startswith(WORKSPACE + "/"):
        source = source.replace(WORKSPACE, str(root), 1)
    library=Path(current()).resolve()
    if source.startswith(REPOSITORY + "/templates/"):
        source = str(library/source[len(REPOSITORY + "/templates/"):])
    candidate = Path(source).resolve()
    if not candidate.is_relative_to(root.resolve()) and not candidate.is_relative_to(library):
        raise ValueError("素材必须属于当前对话或模板库")
    if not candidate.is_file():
        raise ValueError("素材不存在")
    return str(candidate)


def options(args, mapping):
    output = []
    for key, cli in mapping.items():
        if key not in args:
            continue
        value = args[key]
        if isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False)
        if isinstance(value, bool):
            value = "true" if value else "false"
        output.extend([cli, str(value)])
    return output
