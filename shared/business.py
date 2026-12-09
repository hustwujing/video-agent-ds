import json
import os
import re
import subprocess
import sys
from time import perf_counter

from .settings import BUSINESS, DATA, ROOT
from . import process, telemetry as obs
from .errors import Cancelled, Failure, OPERATIONS, OperationError, provider_failure, record, safe_reason
from .library_paths import pinned,current

IDENTIFIER = r"^[\w.-]{1,100}$"
MEDIA = {"run_generation", "edit_script", "post_assemble", "extract_qc", "media_preprocess", "video_read"}


def run_cli(arguments, root, **options):
    with pinned():
        return _run_cli(arguments,root,**options)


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
    if job and job["kind"] in {"edit_script", "run_generation"}:
        env["XIAOBAI_SERVICE"] = "edit-cli"
        env.update({key: value for key, value in os.environ.items() if key.startswith("XIAOBAI_DB_")})
        env["XIAOBAI_MEDIA_JOB_ID"] = job["id"]
        env["XIAOBAI_MEDIA_JOB_LEASE"] = job["lease"]
        if job.get("recovery_only"):
            env["XIAOBAI_MEDIA_RECOVERY_ONLY"] = "1"
        if obs.trace_id():
            env["XIAOBAI_TRACE_ID"] = obs.trace_id()
        if obs.debug_enabled():
            env["XIAOBAI_LOG_LEVEL"] = "DEBUG"
            env["XIAOBAI_DIAGNOSTIC_STDERR"] = "1"
    launch = [sys.executable, "-m", "core.owner_exec", sys.executable, "-m", "core.cli", *arguments]
    operation = arguments[0]
    label = OPERATIONS.get(operation.replace("-", "_"), operation)
    obs.event("cli.start", operation=operation)
    obs.capture("cli", "input", arguments, fields={"operation": operation})
    clock = perf_counter()
    completed = None
    try:
        completed = process.run(launch, cwd=BUSINESS, env=env, timeout=timeout, check=check)
    except subprocess.TimeoutExpired as error:
        raise OperationError(Failure("cli_timeout", f"{label}执行超时", "execution",
                                     "使用排查编号确认任务状态")) from error
    finally:
        obs.event("cli.end", operation=operation, exit_code=completed.returncode if completed else None,
                  duration_ms=round((perf_counter() - clock) * 1000))
    try:
        value = json.loads(completed.stdout)
    except (UnicodeError, ValueError):
        obs.capture("cli", "output", {"stdout": completed.stdout[-8192:].decode(errors="replace"),
                                      "stderr": completed.stderr[-8192:].decode(errors="replace")})
        value = None
    if not isinstance(value, dict) or type(value.get("ok")) is not bool:
        raise OperationError(Failure("cli_invalid_response", f"{label}程序未返回有效结果", "result_validation",
                                     "使用排查编号检查程序输出"))
    stderr = completed.stderr.decode(errors="replace")
    for line in stderr.splitlines():
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("service") != "edit-cli":
            continue
        if "direction" in entry:
            obs.capture("cli.child", "output", entry, fields={"operation": operation})
        elif isinstance(entry.get("event"), str) and entry["event"].startswith(("provider.", "sandbox.")):
            allowed = {"item_id", "media_kind", "provider_job_id", "sandbox_id", "status", "error_code"}
            obs.event(entry["event"], **{k: v for k, v in entry.items() if k in allowed})
    obs.capture("cli", "output", {"result": value, "stderr": stderr[-16384:]}, fields={"operation": operation})
    if not value["ok"]:
        error = record(value.get("error"))
        kind = error.get("type")
        if kind == "Cancelled":
            raise Cancelled()
        if kind == "LeaseLost":
            from .db import LeaseLost
            raise LeaseLost()
        if kind == "OperationError" and all(isinstance(error.get(field), str) for field in
                                            ("code", "message", "phase", "guidance", "side_effect_state")):
            raise OperationError(Failure(error["code"], error["message"], error["phase"], error["guidance"],
                                         error.get("retryable") is True, error["side_effect_state"]))
        failure = provider_failure(error.get("code"))
        if failure:
            raise OperationError(failure)
        if kind in ("ValueError", "FileNotFoundError", "KeyError"):
            message = safe_reason(error.get("message")) or "参数无效，或当前对话缺少方案或素材"
            raise OperationError(Failure("media_input_missing" if kind == "FileNotFoundError" else "invalid_input",
                                         f"{label}：{message}", "input_validation", "检查当前素材和输入参数"))
        obs.event("cli.failed", operation=operation, error_type=kind)
        raise OperationError(Failure("cli_execution_failed", f"{label}程序执行异常", "execution",
                                     "使用排查编号查看该步骤的程序日志"))
    if completed.returncode:
        raise OperationError(Failure("cli_exit_error", f"{label}程序异常退出（代码 {completed.returncode}）",
                                     "execution", "使用排查编号查看程序日志"))
    return value.get("data", value.get("result", value))


def run_id(value):
    if not isinstance(value, str) or not re.fullmatch(IDENTIFIER, value) or value in {".", ".."}:
        raise ValueError("计划 ID 无效")
    return value


def checked_id(value):
    return run_id(value)


def allowed_source(root, source):
    from .objects import WORKSPACE, REPOSITORY
    from .settings import ROOT
    from pathlib import Path

    if source.startswith(WORKSPACE + "/"):
        source = source.replace(WORKSPACE, str(root), 1)
    if source.startswith(REPOSITORY + "/templates/"):
        source = source.replace(REPOSITORY, str(ROOT), 1)
    candidate = Path(source).resolve()
    if not candidate.is_relative_to(root.resolve()) and not candidate.is_relative_to(ROOT / "templates"):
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
