"""Bounded script diagnostics shared by the sandbox adapters and job projection."""

import hashlib
import re

DIAGNOSTIC_TEXT_BYTES = 2048
RECENT_ISSUES = 8

PYTHON_FAILURES = {
    'TypeError': '脚本参数类型不匹配',
    'AttributeError': '脚本调用了不存在的接口或属性',
    'NameError': '脚本引用了未定义的名称',
    'UnboundLocalError': '脚本使用了尚未赋值的变量',
    'ValueError': '脚本参数值无效',
    'KeyError': '脚本缺少所需的数据字段',
    'IndexError': '脚本读取的数据位置超出范围',
    'ZeroDivisionError': '脚本计算时发生除零错误',
    'AssertionError': '脚本的数据检查未通过',
    'SyntaxError': '脚本语法错误',
    'IndentationError': '脚本缩进错误',
    'TabError': '脚本缩进格式不一致',
    'RuntimeError': '脚本执行时发生运行错误',
    'CalledProcessError': '脚本调用的命令执行失败',
}


def python_issue(value):
    text = value.get('stderr_tail')
    if not isinstance(text, str):
        return {}
    lines = text[-65536:].splitlines()
    exception = r'^([A-Za-z][A-Za-z0-9_]{0,64}(?:Error|Exception))(:|[ \t]*$)'
    found = None
    for index in range(len(lines) - 1, -1, -1):
        if lines[index] == 'Traceback (most recent call last):':
            return {}  # The latest traceback is truncated before its exception.
        match = re.match(exception, lines[index])
        if match:
            found = match
            break
    if not found or found[1] not in PYTHON_FAILURES:
        return {}
    # A chained exception must not inherit an older traceback's script line.
    begin, traceback = 0, False
    for prior in range(index - 1, -1, -1):
        if lines[prior] == 'Traceback (most recent call last):':
            begin, traceback = prior + 1, True
            break
        if re.match(exception, lines[prior]):
            begin = prior + 1
            break
    result = {'exception_type': found[1]}
    # Prefer an actual sandbox script frame over json/numpy library internals.
    script_line = None
    for line in reversed(lines[begin:index]):
        match = re.match(r'^\s*File "[^"\n]{1,4096}", line ([0-9]{1,6})(?:, in [^\n]*)?$', line)
        if match and 1 <= int(match[1]) <= 100000:
            result.setdefault('line', int(match[1]))
            if script_line is None and re.match(r'^\s*File "(?:<stdin>|<string>|/workspace/edit/[^"\n]+)"', line):
                script_line = int(match[1])
    if found[2] != ':' and not traceback and 'line' not in result:
        # A bare word in shell output is not sufficient Python evidence.
        return {}
    if script_line is not None: result['line'] = script_line
    return result


MESSAGES = {
    "script_python_error": "Python 脚本执行失败",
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
    "model_request_duplicate": "原模型请求已处理，未重复提交",
    "model_outcome_unknown": "模型请求结果尚未确认，已停止自动重试以避免重复调用",
    "model_preconnect_failed": "尚未连上模型服务，请稍后再试",
    "model_capacity": "模型服务当前名额已满",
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
    python = python_issue({'stderr_tail': output})
    if python:
        return {'code': 'script_python_error', 'exit_code': exit_code, **python}
    return {"code": "script_command_failed", "exit_code": exit_code}


# Only a fixed diagnosis may leave the private tail, including when a script
# prints its captured child stderr to stdout. A secondary command failure is
# evidence about that command, never authorization to repeat it.
COMMAND_ERRORS = {
    'x264_high_lossless': 'x264 的 High Profile 不支持无损编码',
    'unknown_encoder': '媒体编码器不可用',
    'unknown_filter': '媒体滤镜不可用',
    'missing_stream': '指定的媒体流不存在',
    'storage_full': '写入失败，存储空间不足',
}


def command_reason(value):
    if value.get('code') != 'script_command_failed':
        return None
    tails = [text[-DIAGNOSTIC_TEXT_BYTES:] for key in ('stderr_tail','stdout_tail')
             if isinstance((text := value.get(key)), str) and text[-DIAGNOSTIC_TEXT_BYTES:].strip()]
    if not tails:
        key = value.get('command_reason')
        return key if isinstance(key,str) and key in COMMAND_ERRORS else None
    matches = set()
    for text in tails:
        for line in text.splitlines():
            line = line.strip()
            if (line in {"x264 [error]: high profile doesn't support lossless",
                         "stderr tail: x264 [error]: high profile doesn't support lossless"}
                    and 'Error setting profile high' in text):
                matches.add('x264_high_lossless')
            elif re.fullmatch(r"Unknown encoder '[a-zA-Z0-9_.-]{1,80}'",line):
                matches.add('unknown_encoder')
            elif re.fullmatch(r"(?:\[[^]]{1,100}\] )?No such filter: '[a-zA-Z0-9_.-]{1,80}'",line):
                matches.add('unknown_filter')
            elif re.fullmatch(r"Stream map '[0-9:av.]{1,32}' matches no streams\.?",line):
                matches.add('missing_stream')
            elif line.endswith(': No space left on device'):
                matches.add('storage_full')
    return next(iter(matches)) if len(matches) == 1 else None


def empty_numeric_input(value):
    if not numeric_conversion(value):
        return False
    tail = value.get("stderr_tail")
    if not isinstance(tail, str) or not tail:
        return value.get("empty_numeric_input") is True
    last = tail[-DIAGNOSTIC_TEXT_BYTES:].rstrip().splitlines()[-1]
    return bool(re.fullmatch(r"ValueError: (?:could not convert string to float|invalid literal for int\(\) with base [0-9]{1,2}): ''",last))


def numeric_conversion(value):
    if value.get('code') != 'script_python_error' or value.get('exception_type') != 'ValueError':
        return False
    tail = value.get('stderr_tail')
    if not isinstance(tail, str) or not tail:
        return value.get('numeric_conversion') is True
    lines = tail[-DIAGNOSTIC_TEXT_BYTES:].rstrip().splitlines()
    return bool(lines and lines[-1].startswith(('ValueError: could not convert string to float:',
                                              'ValueError: invalid literal for int() with base ')))


def diagnostic(value):
    """Keep a bounded technical tail; callers scrub secrets before persistence."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('code', 'module'):
        text = value.get(key)
        if isinstance(text, str) and re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9.]{0,79}', text):
            result[key] = text
    if isinstance(value.get('exception_type'), str) and value['exception_type'] in PYTHON_FAILURES:
        result['exception_type'] = value['exception_type']
    if isinstance(value.get('transport_stage'), str) and value['transport_stage'] in {'client_body','request_send','response_headers','client_headers','response_read','client_write'}:
        result['transport_stage'] = value['transport_stage']
    if isinstance(value.get('transport_error_type'), str) and value['transport_error_type'] in {'TimeoutError','OSError','ConnectionResetError','BrokenPipeError',
                                            'RemoteDisconnected','IncompleteRead','BadStatusLine','ValueError'}:
        result['transport_error_type'] = value['transport_error_type']
    if type(value.get('request_sent')) is bool:
        result['request_sent'] = value['request_sent']
    for key, maximum in (('response_bytes', 1024**3), ('http_status', 599)):
        number = value.get(key)
        if type(number) is int and 0 <= number <= maximum:
            result[key] = number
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
    if numeric_conversion(result):
        result['numeric_conversion'] = True
        if empty_numeric_input(result):
            result['empty_numeric_input'] = True
    if reason := command_reason(result):
        result['command_reason'] = reason
    return result


# Untrusted stderr and native tool output never cross this projection. Keep
# measurement names finite too: a syntactically valid identifier can be a secret.
METRICS = frozenset({
    'width', 'height', 'fps', 'avg_frame_rate', 'r_frame_rate', 'frame_count',
    'decoded_frames', 'decoded_video_frames', 'nb_read_frames', 'duration_sec', 'duration', 'duration_seconds', 'audio_duration_seconds',
    'video_start_seconds', 'video_duration_seconds', 'audio_start_seconds',
    'sample_rate', 'audio_sample_rate', 'audio_rms', 'frequency_hz', 'audio_frequency_hz',
    'pixel_value', 'box_bounds_outside_not_white', 'box_bounds_inside_white',
    'alpha', 'nonzero_alpha_pixels', 'zero_alpha_pixels', 'rgb_alpha_zero_count',
    'hidden_rgb_pixels', 'foreground_pixels', 'margin',
})
_TAG_VALUES = {
    'color_range': frozenset({'tv', 'pc'}),
    'pixel_format': frozenset({'yuv420p','yuv422p','yuv444p','rgb24','rgba','nv12'}),
    'video_codec': frozenset({'h264','hevc','vp9','av1'}),
    'audio_codec': frozenset({'aac','opus','mp3','pcm_s16le'}),
}
_NUMBER = r'-?[0-9]{1,9}(?:\.[0-9]{1,9}|/[1-9][0-9]{0,8})?'
_EXPECTED = re.compile(r'(?:[<>]=?|==)?' + _NUMBER)
_ACTUAL = re.compile(r'(?:' + _NUMBER + r'|missing|N/A)')
_ASSERTION = re.compile(r'AssertionError: ([a-z_]{1,48}): expected[= ](\S{1,24}?)[,]? actual[= ](\S{1,24})')


RUNNER_STEPS = frozenset({'environment','inputs','context','harness','result_validation','collection'})
RUNNER_ERRORS = frozenset(PYTHON_FAILURES) | {
    'FileNotFoundError','PermissionError','OSError','TimeoutError','TimeoutExpired',
    'JSONDecodeError','UnicodeDecodeError','ModuleNotFoundError','OtherError',
}


def harness_failure(value):
    """Do not let a raw native reason, message or identifier leave the sandbox."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, allowed in (
        ('finish_reason', {'error', 'aborted', 'cancelled', 'interrupted', 'length', 'timeout',
                           'max_tokens', 'max_steps', 'max_turns', 'context_limit', 'stop'}),
        ('native_reason', {'error', 'aborted', 'cancelled', 'interrupted', 'timeout',
                           'max_tokens', 'max_steps', 'max_turns', 'context_limit'}),
        ('native_error_code', {'context_length_exceeded', 'max_tokens', 'max_steps', 'max_turns',
                               'invalid_request_error', 'rate_limit_error', 'api_error',
                               'model_context_over_budget', 'model_budget_exhausted', 'timeout'}),
    ):
        if key in value:
            item = value[key]
            result[key] = item if isinstance(item, str) and item in allowed else 'unclassified'
    return result


def runner_failure(value):
    if not isinstance(value, dict):
        return {}
    step = value.get('step')
    if not isinstance(step, str) or step not in RUNNER_STEPS:
        return {}
    kind = value.get('exception_type')
    result = {'step':step, 'exception_type':kind if isinstance(kind,str) and kind in RUNNER_ERRORS else 'OtherError'}
    number = value.get('errno')
    if type(number) is int and -65535 <= number <= 65535:
        result['errno'] = number
    return result


def runner_error(step, error):
    return runner_failure({'step':step, 'exception_type':type(error).__name__,
                           'errno':error.errno if isinstance(error,OSError) else None})


def safe_failure(value):
    """Allow only bounded structural fields, on both sides of the sandbox."""
    if not isinstance(value, dict):
        return {}
    code = value.get('code')
    if not isinstance(code, str) or code not in MESSAGES or not code.startswith('script_'):
        return {}
    result = {'code': code}
    kind = value.get('exception_type')
    if isinstance(kind, str) and kind in PYTHON_FAILURES:
        result['exception_type'] = kind
    line = value.get('line')
    if type(line) is int and 1 <= line <= 100000:
        result['line'] = line
    if code == 'script_command_failed':
        if reason := command_reason(value):
            result['command_reason'] = reason
        tails = [text[-DIAGNOSTIC_TEXT_BYTES:] for key in ('stderr_tail','stdout_tail')
                 if isinstance((text := value.get(key)), str) and text]
        if (any(re.search(r'(?m)^RESULT: FAILED(?:$|:)', text) for text in tails)
                or not tails and value.get('reported_check_failure') is True):
            result['reported_check_failure'] = True
        return result
    if numeric_conversion(value):
        result['numeric_conversion'] = True
        if empty_numeric_input(value):
            result['empty_numeric_input'] = True
    if code != 'script_python_error' or kind != 'AssertionError':
        return result
    metric, expected, actual = (value.get(k) for k in ('metric', 'expected', 'actual'))
    tail = value.get('stderr_tail')
    if isinstance(tail, str) and tail:
        # Never attach an earlier assertion to the current exception.
        last = tail[-DIAGNOSTIC_TEXT_BYTES:].rstrip().splitlines()
        match = _ASSERTION.fullmatch(last[-1]) if last else None
        if not match:
            return result
        metric, expected, actual = match.groups()
    if not all(isinstance(field, str) for field in (metric, expected, actual)):
        return result
    tags = _TAG_VALUES.get(metric)
    if ((metric in METRICS and _EXPECTED.fullmatch(expected) and _ACTUAL.fullmatch(actual))
            or (tags and expected in tags and (actual in tags or actual in {'missing', 'N/A'}))):
        result.update(metric=metric, expected=expected, actual=actual)
    return result


def public(value, *, gateway_cause=None):
    code = value.get("code")
    if not isinstance(code, str) or code not in MESSAGES:
        return None
    message = MESSAGES[code]
    if code == 'model_outcome_unknown':
        stage = value.get('transport_stage')
        error = value.get('transport_error_type')
        if gateway_cause == 'model_response_timeout' or (
                error == 'TimeoutError' and stage in ('response_headers', 'response_read')):
            reason = '等待模型完整响应超时'
        elif stage == 'response_read' and error in ('IncompleteRead', 'ConnectionResetError', 'RemoteDisconnected'):
            reason = '模型响应中途断开'
        elif stage == 'request_send' and error == 'TimeoutError':
            reason = '发送模型请求超时'
        else:
            reason = None
        if reason:
            message = reason + '，' + message
    if reason := command_reason(value):
        message = COMMAND_ERRORS[reason]
    if code == 'script_python_error' and isinstance(value.get('exception_type'), str):
        message = PYTHON_FAILURES.get(value.get('exception_type'), message)
        if numeric_conversion(value):
            message = ('脚本读取到空字段，无法转换为数字' if empty_numeric_input(value)
                       else '脚本无法将读取的文本转换为数字')
    module = value.get("module")
    if code == "script_dependency_missing" and isinstance(module, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9.]{0,63}", module):
        message += f"（{module}）"
    line = value.get("line")
    if code in {"script_syntax_error", "script_python_error"} and type(line) is int and 1 <= line <= 100_000:
        message += f"（第 {line} 行）"
    exit_code = value.get("exit_code")
    if code == "script_command_failed" and type(exit_code) is int and -127 <= exit_code <= 255:
        message += f"（退出码 {exit_code}）"
    phase = ('input_validation' if code == 'script_arguments_invalid' else
             'model' if code.startswith('model_') else 'sandbox_execution')
    result={"code": code, "message": message, "phase": phase}
    if code == 'model_outcome_unknown':
        result['guidance'] = '请先用排查编号核对原请求和费用，重新提交可能重复计费'
    if code in {'model_outcome_unknown','model_request_duplicate','model_preconnect_failed','model_capacity'}:
        result.update(retryable=code in {'model_preconnect_failed','model_capacity'},
                      side_effect_state='unknown' if code=='model_outcome_unknown' else 'completed' if code=='model_request_duplicate' else 'none')
    return result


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
