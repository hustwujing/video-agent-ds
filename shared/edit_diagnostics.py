"""Bounded native-script evidence for the private director continuation."""
import re

from . import sandbox_issues
from .telemetry import scrub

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
    found = None
    for line in reversed(lines):
        match = re.match(r'^([A-Za-z][A-Za-z0-9_]{0,64}(?:Error|Exception)):', line)
        if match:
            found = match[1] if match[1] in PYTHON_FAILURES else None
            break
    if not found:
        return {}
    result = {'exception_type': found}
    for line in reversed(lines):
        match = re.match(r'^\s*File "[^"\n]{1,4096}", line ([0-9]{1,6})(?:, in [^\n]*)?$', line)
        if match and 1 <= int(match[1]) <= 100000:
            result['line'] = int(match[1])
            break
    return result


def continuation(value):
    """Only this evidence goes to DS; public events keep the normalized error."""
    if not isinstance(value, dict):
        return {}
    selected = {key: value[key][-65536:] for key in ('stdout_tail', 'stderr_tail')
                if isinstance(value.get(key), str)}
    if type(value.get('exit_code')) is int:
        selected['exit_code'] = value['exit_code']
    selected = scrub(selected)
    return {**sandbox_issues.diagnostic(selected), **python_issue(selected)}
