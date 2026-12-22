"""One bounded public error across API, tool and queue boundaries."""
from dataclasses import asdict, dataclass, replace
import errno
import json
import re

from .telemetry import scrub, trace_id


@dataclass(frozen=True)
class Failure:
    code: str
    message: str
    phase: str
    guidance: str = "查看失败详情后重试"
    retryable: bool = False
    side_effect_state: str = "none"

    def public(self, reference=None):
        value = asdict(self)
        value["reference"] = trace_id() or reference
        return value


class MediaPlanBusy(ValueError):
    """An active media job prevents plan changes."""


class WorkspaceChanged(ValueError):
    """The checked workspace was replaced before the pending publication."""


class OperationError(RuntimeError):
    def __init__(self, failure):
        super().__init__(failure.message)
        self.failure = failure


class Cancelled(RuntimeError):
    pass


OPERATIONS = {
    "agent_edit": "沙箱处理", "run_generation": "素材生成", "edit_script": "剪辑脚本", "post_assemble": "成片合成",
    "extract_qc": "验收截图", "media_preprocess": "素材预处理", "video_read": "视频验收",
    "image_search": "图片检索", "reference_discover": "参考检索", "reference_analyze": "参考分析", "extract_style_frame": "参考帧提取",
}

SANDBOX_CREATION = {
    400: Failure('sandbox_create_invalid', '处理环境创建参数被拒绝，本次创建未受理',
                 'sandbox_allocation', '使用排查编号检查处理环境配置'),
    401: Failure('sandbox_create_unauthorized', '处理环境服务认证失败，本次创建未受理',
                 'sandbox_allocation', '联系管理员检查处理环境服务凭证'),
    429: Failure('sandbox_create_rate_limited', '处理环境服务请求过多或并发已满，本次创建未受理',
                 'sandbox_allocation', '等待已有处理任务结束后，再决定是否重新提交'),
}

PROVIDER = {
    "CLI_START_FAILED": Failure("provider_cli_start_failed", "生成工具未能启动，本次请求未提交", "submission", "请管理员检查生成工具安装路径及执行权限"),
    "INSUFFICIENT_CREDIT": Failure("insufficient_credit", "生成积分不足", "submission", "补充积分后重新提交"),
    "AUTH_INVALID": Failure("provider_auth_invalid", "生成服务认证失败", "authorization", "检查生成服务凭证"),
    "UPGRADE_REQUIRED": Failure("provider_client_upgrade_required", "生成服务要求更新连接工具，本次请求未受理", "submission", "联系管理员更新后再提交"),
    "PERMISSION_DENIED": Failure("provider_permission_denied", "生成服务拒绝访问", "authorization", "检查模型访问权限"),
    "TASK_CONTENT_POLICY": Failure("provider_task_content_rejected", "视频任务已受理，后续内容审核未通过",
                                   "execution", "查看原任务记录，调整提示词或更换有授权的参考素材", False, "accepted"),
    "CONTENT_POLICY_UNCHANGED_INPUT": Failure("video_input_previously_rejected", "相同视频内容曾被审核拒绝，本次未重复提交",
                                             "validation", "调整提示词或更换有授权的参考素材后重新确认"),
    "CONTENT_POLICY": Failure("provider_content_rejected", "上游内容审核未通过", "validation", "调整提示词或参考素材后重新提交"),
    "FACE_AUDIT_REJECTED": Failure("provider_content_rejected", "上游人脸素材审核未通过", "validation", "更换参考素材后重新提交"),
    "REFERENCE_MISMATCH": Failure("reference_mismatch", "镜头提示词与引用素材不匹配", "input_validation", "检查镜头引用后重新提交"),
    "INVALID_ARGUMENT": Failure("provider_invalid_arguments", "上游拒绝了生成参数", "input_validation", "核对模型和镜头参数"),
    "MISSING_LOCAL_ASSETS": Failure("media_input_missing", "任务缺少必需素材", "input_validation", "补齐参考素材后重新提交"),
    "COLLECTION_FAILED": Failure("artifact_collection_failed", "上游已生成，成片回收失败", "collection", "继续回收同一上游任务", True, "completed"),
    "SUBMISSION_UNKNOWN": Failure("provider_submission_unknown", "正在核实上游是否受理生成及扣费", "reconciliation", "保留排查编号，核对原任务后再决定是否补拍", False, "unknown"),
    "PROVIDER_PENDING": Failure("provider_task_pending", "上游已受理，仍在等待结果", "status", "继续查询原生成任务", True, "accepted"),
    "PROVIDER_CAPACITY": Failure("provider_capacity", "生成服务繁忙，此项尚未提交", "submission", "已有任务完成后重新提交", True),
    "PROVIDER_QUEUE_FULL": Failure("provider_queue_full", "上游生成队列已满，本次生成未受理", "submission", "等待上游已有任务完成后，再决定是否重新提交"),
    "TASK_TIMEOUT": Failure("provider_task_pending", "上游已受理，等待结果超时", "status", "继续查询原生成任务", True, "accepted"),
    "TASK_RATE_LIMIT": Failure("provider_task_rate_limited", "视频任务已受理，生成服务随后限流",
                               "execution", "稍后再确认生成，避免连续提交", False, "accepted"),
    "TASK_INVALID_INPUT": Failure("provider_task_input_invalid", "视频任务已受理，生成服务随后拒绝了输入参数",
                                  "execution", "检查提示词、参考素材、时长及分辨率后重新确认", False, "accepted"),
    "TASK_PROVIDER_UNAVAILABLE": Failure("provider_task_unavailable", "视频任务已受理，供应商服务或资源不可用",
                                         "execution", "请使用排查编号核对供应商状态后再试", False, "accepted"),
    "TASK_SERVICE_UNAVAILABLE": Failure("provider_task_failed", "上游生成任务已失败，生成服务暂时不可用",
        "execution", "请保留排查编号核对原任务和积分状态，不自动重发", False, "accepted"),
    "TASK_FAILED": Failure("provider_task_failed", "上游生成任务执行失败", "execution", "查看上游任务记录和排查编号", False, "accepted"),
    "TASK_CANCELLED": Failure("provider_task_cancelled", "上游生成任务已取消", "cancellation", "核对原任务和积分记录后重新提交", False, "accepted"),
    "GENERATION_NOT_SUBMITTED": Failure("generation_not_submitted", "此项生成请求未提交", "submission", "查看原任务状态后按需重新提交"),
    "RATE_LIMITED": Failure("provider_rate_limited", "生成服务请求频率超限", "submission", "稍后重新提交", True),
    "SERVICE_UNAVAILABLE": Failure("provider_unavailable", "生成服务暂时不可用", "reconciliation", "核对原任务后再决定是否重新提交", False, "unknown"),
}


def record(value):
    return value if isinstance(value, dict) else {}


# Presentation only. The upstream codes still drive routing and reconciliation.
ACCEPTED_FAILURES = {
    "CONTENT_POLICY": Failure("provider_task_content_rejected", "生成任务已受理，后续内容审核未通过",
                              "execution", "查看原任务记录，修改提示词或更换有授权的参考素材后重新确认",
                              False, "accepted"),
    "FACE_AUDIT_REJECTED": Failure("provider_task_content_rejected", "生成任务已受理，后续人脸素材审核未通过",
                                   "execution", "查看原任务记录，更换有授权的人脸参考素材后重新确认",
                                   False, "accepted"),
    "INTERNAL_ERROR": Failure("provider_task_internal_error", "生成服务返回内部错误",
                              "execution", "上游未提供明确原因，请使用排查编号核对原任务和积分状态", False, "accepted"),
    **{code: Failure("provider_task_" + suffix, "生成任务已受理，" + reason, "execution",
                     "请先核对原任务及积分记录，不自动重发", False, "accepted")
       for code, suffix, reason in (
           ("RATE_LIMITED", "rate_limited", "生成服务随后限流"),
           ("AUTH_INVALID", "auth_invalid", "执行时生成服务认证失败"),
           ("PERMISSION_DENIED", "permission_denied", "执行时生成服务拒绝访问"),
           ("INVALID_ARGUMENT", "input_invalid", "生成服务随后拒绝了输入参数"),
           ("INSUFFICIENT_CREDIT", "insufficient_credit", "执行时生成积分不足"),
           ("REFERENCE_MISMATCH", "reference_mismatch", "提示词与引用素材不匹配"),
           ("UPGRADE_REQUIRED", "upgrade_required", "生成服务要求更新连接工具"),
       )},
}


_DOWNLOAD_REASONS = {
    "transfer_timeout": "下载超时",
    "transfer_incomplete": "下载中断，文件不完整",
    "transfer_connection_failed": "下载连接失败",
    "transfer_source_rejected": "下载请求被拒绝",
    "transfer_too_large": "文件超过下载大小限制",
    "invalid_transfer_url": "下载链接无效",
    "transfer_address_denied": "下载地址不在允许范围",
    "transfer_redirect_limit": "下载重定向次数过多",
}


def artifact_download_error(task_id, cause):
    reason = cause if isinstance(cause, str) and cause in _DOWNLOAD_REASONS else "artifact_unavailable"
    detail = _DOWNLOAD_REASONS.get(reason, "文件下载或校验失败")
    return {"code": "DOWNLOAD_FAILED", "message": f"上游已生成，{detail}",
            "phase": "collection", "retryable": True, "side_effect_state": "completed",
            "data": {"task_id": task_id, "cause": reason}}


def _download_result(item):
    task_id = item.get("task_id")
    data = record(record(item.get("error")).get("data"))
    if (not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128
            or data.get("task_id", task_id) != task_id):
        return Failure("artifact_identity_unconfirmed", "产物下载失败，原任务编号缺失或不一致",
                       "collection", "请保留排查编号核对原任务，避免重复生成", False, "unknown")
    detail = artifact_download_error(task_id, data.get("cause"))
    return replace(PROVIDER["COLLECTION_FAILED"], message=detail["message"],
                   guidance="请保留排查编号核对原任务的产物，避免重复生成")


def generation_download_failure(value):
    """Find a failed download even when a pending or skipped sibling finished first."""
    for key, identity, title in (("design_results", "design_id", "参考图"), ("video_results", "shot_id", "镜头")):
        items = record(value).get(key)
        for item in items if isinstance(items, list) else ():
            if record(item).get("status") != "download_failed":
                continue
            failure = _download_result(item)
            item_id = item.get(identity)
            if isinstance(item_id, str) and re.fullmatch(r"[\w.-]{1,48}", item_id):
                return replace(failure, message=f"{title} {item_id}：{failure.message}")
            return failure
    return None


def _public_generation_failure(error):
    # provider.response attaches the original task ID after a matching terminal
    # receipt or replay. Never borrow an ID from a different route or sibling.
    error = record(error)
    code = error.get("code")
    task_id = record(error.get("data")).get("task_id")
    if (isinstance(code, str) and code in ACCEPTED_FAILURES and isinstance(task_id, str)
            and 0 < len(task_id) <= 128 and task_id.strip()):
        return ACCEPTED_FAILURES[code]
    return provider_failure(code)


def generation_error(error):
    """Legacy executor receipt for agent recovery. User results use _public_generation_failure."""
    failure = _public_generation_failure(error)
    code = record(error).get("code")
    # Retain the historical diagnostic text only on private terminal receipts.
    if failure and failure.side_effect_state == "accepted":
        if code == "TASK_SERVICE_UNAVAILABLE":
            return replace(failure, message=f"{failure.message}（SERVICE_UNAVAILABLE）")
        if code == "INTERNAL_ERROR":
            return replace(failure, message=f"{failure.message}（INTERNAL_ERROR）")
    return failure


def provider_failure(code):
    if not isinstance(code, str):
        return None
    code = {"TASK_CANCELED": "TASK_CANCELLED"}.get(code, code)
    if code in PROVIDER:
        return PROVIDER[code]
    if re.fullmatch(r"[A-Z][A-Z0-9_]{1,47}", code):
        message = ("产物下载失败，原任务状态尚未确认" if code == "DOWNLOAD_FAILED"
                   else "生成服务返回了暂时无法识别的错误")
        return Failure("provider_unclassified_error", message, "provider",
                       "使用排查编号核对上游任务与积分状态", False, "unknown")
    return None


def safe_reason(value):
    if not isinstance(value, str):
        return ""
    compact = " ".join(str(scrub(value[:8192])).split())
    return re.sub(r"(?:/[^ /]+){2,}", "[路径省略]", compact)[:280]


def exception_site(error):
    from .error_diagnostics import sites
    return sites(error)


def from_exception(error, phase="execution"):
    from .admission import Overloaded
    if isinstance(error,Overloaded):
        return Failure('queue_owner_full' if error.status==429 else 'queue_busy',error.message,'admission',
                       '任务尚未提交。本轮停止重复提交，等待已有任务处理或过期退队后再试',True)
    if isinstance(error, Cancelled):
        return Failure("turn_cancelled", "操作已停止", "cancellation", "需要时可以重新发起")
    if isinstance(error, OperationError):
        return error.failure
    from pymysql.err import OperationalError
    from redis.exceptions import RedisError
    if isinstance(error, OperationalError):
        return Failure('database_unavailable','数据库暂时不可用，尚未确认本次操作结果','infrastructure',
                       '稍后刷新原任务；发送消息时使用原请求编号重试', True)
    if isinstance(error, RedisError):
        return Failure('state_service_unavailable','状态服务暂时不可用','infrastructure',
                       '已有任务会保留，稍后刷新查看状态', True)
    if isinstance(error, OSError) and error.errno in {errno.ENOSPC,errno.EDQUOT}:
        return Failure('storage_capacity','存储空间暂时不足','infrastructure',
                       '已有任务和素材会保留，请稍后重试并提供排查编号', True)
    if isinstance(error, FileNotFoundError):
        return Failure("media_input_missing", "任务需要的文件不存在", phase, "检查素材是否已上传")
    if isinstance(error, TimeoutError):
        return Failure("operation_timeout", "当前步骤等待超时", phase, "使用排查编号检查任务状态")
    if isinstance(error, MediaPlanBusy):
        return Failure('media_plan_busy','请等当前媒体任务结束后再修改计划','publication',
                       '查询原任务状态，完成后重新读取计划')
    if isinstance(error, WorkspaceChanged):
        return Failure('workspace_changed', safe_reason(str(error)) or '工作区已更新', 'publication',
                       '重新读取最新工作区并核对版本，不要原样重复提交')
    if isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)):
        return Failure('internal_decode_failed', '服务无法解析所读取的数据', 'result_validation',
                       '请保留排查编号核对原任务，避免重复提交', False, 'unknown')
    if isinstance(error, ValueError):
        return Failure("invalid_input", safe_reason(str(error)) or "参数无效", "input_validation", "检查输入参数")
    return Failure("execution_failed", "执行服务遇到异常", phase, "使用排查编号查看日志")


EDIT_OUTPUT_FAILURES = {
    "edit_output_missing": Failure("edit_output_missing", "剪辑脚本没有生成目标文件", "collection",
                                   "把交付文件写入 edit_kit.artifact_path(文件名)，或写入已指定的主输出路径"),
    "edit_report_missing": Failure("edit_report_missing", "脚本没有返回执行报告", "collection",
                                   "用 edit_kit.report() 返回结构化结果"),
    "edit_output_empty": Failure("edit_output_empty", "剪辑脚本生成了空文件", "collection",
                                 "检查编码是否成功，并将完整文件写入目标路径"),
    "edit_output_invalid": Failure("edit_output_invalid", "生成的文件无法解析为有效视频", "collection",
                                   "确认输出编码与文件扩展名匹配后重试"),
}


def edit_failure(value):
    if value.get("timed_out"):
        return Failure("edit_timeout", "剪辑脚本执行超时", "execution", "缩短素材或优化脚本后重新提交")
    stderr = value.get("stderr_tail") or ""
    missing = re.search(r"ModuleNotFoundError: No module named '([A-Za-z_][A-Za-z_0-9.]{0,79})'", stderr)
    if missing:
        return Failure("edit_python_dependency_missing", f"沙箱缺少 Python 模块 {missing.group(1)}", "execution",
                       "使用沙箱中已验证的能力改写脚本")
    if "Option loop not found" in stderr:
        return Failure("edit_ffmpeg_loop_unsupported", "FFmpeg 无法直接循环此图片输入格式", "execution",
                       "交付图片请输出一帧。需要生成视频时，可先将源图解码为 PNG 再循环")
    if re.search(r"Object of type (?:PosixPath|WindowsPath|Path) is not JSON serializable", stderr):
        return Failure("edit_report_path_serialization", "脚本报告中的文件路径无法序列化", "execution",
                       "请用当前执行工具，或将报告中的路径转换为字符串")
    output_failure = EDIT_OUTPUT_FAILURES.get(value.get("error_code"))
    if output_failure:
        return output_failure
    if re.search(r"\bdrawtext\b|Parsed_drawtext_", stderr, re.I) and re.search(
        r"(?:Failed to parse expression|Undefined constant)[^\n]*\b(?:ih|iw)\b", stderr, re.I
    ):
        return Failure("edit_drawtext_dimensions", "FFmpeg 无法解析字幕位置中的 ih 或 iw", "execution",
                       "drawtext 请用 h 或 w 指代画面高度或宽度，例如把 y=ih-96 改为 y=h-96")
    if "edit_input_selector:" in stderr:
        return Failure("edit_input_selector_invalid", "脚本的素材选择条件未匹配唯一授权文件", "execution",
                       "使用已选素材的完整 ref；角色必须有明确绑定。具体选择条件已保留在执行诊断中")
    if re.search(r"missing inputs|final video not resolvable|No such file or directory|FileNotFoundError|没有找到.*输入", stderr, re.I):
        return Failure("edit_input_missing", "剪辑脚本找不到所需素材", "input_validation",
                       "按原始路径选择素材，使用剪辑上下文返回的本地挂载路径")
    exit_code = value.get("exit_code")
    if type(exit_code) is int and exit_code:
        from .edit_diagnostics import PYTHON_FAILURES, python_issue
        issue = python_issue(value)
        if issue:
            message = PYTHON_FAILURES[issue['exception_type']]
            if issue.get('line'):
                message += f"（第 {issue['line']} 行）"
            return Failure('edit_python_error', message, 'execution',
                           '具体报错已保留，修正脚本后按用户授权继续')
        return Failure("edit_script_failed", f"剪辑脚本退出（代码 {exit_code}）", "execution",
                       "使用排查编号查看脚本日志")
    return None


def media_failure(value, operation):
    label = OPERATIONS[operation]
    if not isinstance(value, dict):
        return Failure("invalid_media_result", f"{label}未返回有效结果", "result_validation", "请核对原任务，不自动重发", False, "unknown")
    if not (value.get("ok") is False or value.get("blocked") or value.get("halted")
            or value.get("status") in ("failed", "error")):
        return None
    if operation == "agent_edit" and isinstance(value.get("failure_reason"), dict):
        reason = value["failure_reason"]
        if (not all(isinstance(reason.get(k), str) and reason[k].strip() for k in ("code", "message", "phase"))
                or not isinstance(reason.get("retryable", False), bool)
                or reason.get("side_effect_state", "none") not in ("none", "accepted", "completed", "unknown")
                or not isinstance(reason.get("guidance") or "", str)):
            return Failure("invalid_media_result", "沙箱已报告失败，但错误回执字段不完整或格式错误",
                           "result_validation", "请核对原沙箱任务，不自动重发", False, "unknown")
        return Failure(reason["code"], reason["message"], reason["phase"],
                       reason.get("guidance") or "使用排查编号查看任务阶段和失败信息",
                       reason.get("retryable", False), reason.get("side_effect_state", "none"))
    if operation == "edit_script":
        failure = edit_failure(value)
        if failure:
            return failure
    if operation == "run_generation":
        error = record(value.get("error"))
        reason = value.get("reason")
        failure = provider_failure(reason) if reason != error.get("code") else None
        failure = failure or _public_generation_failure(error)
        if not failure or error.get("code") in ("DOWNLOAD_FAILED", "GENERATION_NOT_SUBMITTED", "PROVIDER_PENDING", "PROVIDER_CAPACITY"):
            download = generation_download_failure(value)
            if download:
                return download
        if failure:
            return failure
        for result_key, item_key, title in (
            ("design_results", "design_id", "参考图"), ("video_results", "shot_id", "镜头")
        ):
            items = value.get(result_key)
            for item in items if isinstance(items, list) else []:
                if record(item).get("status") not in ("failed", "halted"):
                    continue
                attempts = item.get("attempts")
                final_error = next((record(attempt).get("error") for attempt in reversed(attempts)
                                    if record(record(attempt).get("error")).get("code")), None) if isinstance(attempts, list) else None
                failure = (_public_generation_failure(item.get("error"))
                           or _public_generation_failure(final_error))
                item_id = item.get(item_key)
                if failure and isinstance(item_id, str) and re.fullmatch(r"[\w.-]{1,48}", item_id):
                    return replace(failure, message=f"{title} {item_id}：{failure.message}")
                if failure:
                    return failure
    return Failure(f"{operation}_failed", f"{label}未完成，执行服务未返回可识别的原因",
                   "execution", "使用排查编号查看执行日志")
