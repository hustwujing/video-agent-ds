"""Bounded script diagnostics shared by the sandbox adapters and job projection."""

import hashlib
import re

DIAGNOSTIC_TEXT_BYTES = 2048
RECENT_ISSUES = 8

MESSAGES = {
    "script_arguments_invalid": "脚本工具参数不完整或格式有误，脚本尚未执行",
    "script_dependency_missing": "脚本缺少 Python 依赖",
    "script_input_missing": "脚本找不到所需输入文件",
    "script_permission_denied": "脚本没有权限访问所需文件或命令",
    "script_syntax_error": "脚本语法错误",
    "script_timeout": "脚本执行超时",
    "script_command_missing": "沙箱缺少所需命令",
    "script_command_failed": "脚本命令执行失败",
    "model_throttled": "上游模型请求受限",
    "model_request_rejected": "上游模型拒绝了请求",
    "model_request_unavailable": "暂时无法获取上游模型响应",
    "model_budget_exhausted": "任务的模型调用次数已用完",
    "model_context_over_budget": "当前模型请求的上下文超过任务剩余预算",
}


def classify(output, exit_code):
    if exit_code == 124:
        return {"code": "script_timeout"}
    missing = re.search(r"ModuleNotFoundError: No module named ['\"]([a-zA-Z_][a-zA-Z_0-9.]{0,63})", output)
    if missing:
        return {"code": "script_dependency_missing", "module": missing.group(1)}
    if re.search(r"\b(?:SyntaxError|IndentationError|TabError)\b|syntax error", output, re.I):
        return {"code": "script_syntax_error"}
    if re.search(r"PermissionError|Permission denied|Operation not permitted", output, re.I):
        return {"code": "script_permission_denied"}
    if exit_code == 127 or re.search(r"command not found|executable file not found", output, re.I):
        return {"code": "script_command_missing"}
    if re.search(r"FileNotFoundError|No such file or directory", output, re.I):
        return {"code": "script_input_missing"}
    return {"code": "script_command_failed", "exit_code": exit_code}


def diagnostic(value):
    """Keep a bounded technical tail; callers scrub secrets before persistence."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('code', 'module'):
        text = value.get(key)
        if isinstance(text, str) and re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9.]{0,79}', text):
            result[key] = text
    for key, lower, upper in (('exit_code', -255, 255), ('line', 1, 100000)):
        number = value.get(key)
        if type(number) is int and lower <= number <= upper:
            result[key] = number
    for key in ("stderr_tail", "stdout_tail"):
        text = value.get(key)
        if not isinstance(text, str) or not text:
            continue
        text = "".join(char if char in "\n\t" or ord(char) >= 32 else "�" for char in text)
        raw = text.encode("utf-8", "replace")
        result[key + "_sha256"] = hashlib.sha256(raw).hexdigest()
        # Bound the serialized content too: quotes, backslashes and newlines
        # consume two bytes in the database's ensure_ascii=False JSON encoding.
        tail, used = [], 0
        for char in reversed(raw[-DIAGNOSTIC_TEXT_BYTES:].decode("utf-8", "ignore")):
            size = len(char.encode('utf-8')) + int(char in '\\"\n\t')
            if used + size > DIAGNOSTIC_TEXT_BYTES:
                break
            tail.append(char); used += size
        result[key] = ''.join(reversed(tail))
    return result


def public(value):
    code = value.get("code")
    if not isinstance(code, str) or code not in MESSAGES:
        return None
    message = MESSAGES[code]
    module = value.get("module")
    if code == "script_dependency_missing" and isinstance(module, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9.]{0,63}", module):
        message += f"（{module}）"
    line = value.get("line")
    if code == "script_syntax_error" and type(line) is int and 1 <= line <= 100_000:
        message += f"（第 {line} 行）"
    exit_code = value.get("exit_code")
    if code == "script_command_failed" and type(exit_code) is int and -127 <= exit_code <= 255:
        message += f"（退出码 {exit_code}）"
    phase = ('input_validation' if code == 'script_arguments_invalid' else
             'model' if code.startswith('model_') else 'sandbox_execution')
    return {"code": code, "message": message, "phase": phase}


def retain(previous, current, sequence, revision):
    """Keep the first and eight latest scrubbed failures in the existing row."""
    previous = previous if isinstance(previous, dict) else {}
    def record(value):
        if not isinstance(value, dict):
            return None
        if any(type(value.get(key)) is not int or value[key] < 0 for key in ('sequence', 'revision')):
            return None
        return {'sequence': value['sequence'], 'revision': value['revision'], **diagnostic(value)}
    recent = previous.get('recent_issues')
    recent = recent[-(RECENT_ISSUES - 1):] if isinstance(recent, list) else []
    recent = [cleaned for item in recent if (cleaned := record(item))]
    entry = {'sequence': sequence, 'revision': revision, **current}
    count = previous.get('issue_count', 0)
    count = count if type(count) is int and 0 <= count < sequence else 0
    return {**current, 'issue_count': count + 1,
            'first_issue': record(previous.get('first_issue')) or entry,
            'recent_issues': [*recent, entry]}
