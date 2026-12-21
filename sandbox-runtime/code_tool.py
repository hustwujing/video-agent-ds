"""Sandbox-local subprocess tool for the DeepSeek Harness SDK."""

import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import traceback

from sandbox_issues import classify, diagnostic, safe_failure
from activity import begin,finish

TOOL_LANGUAGES = {"execute_python": "python", "execute_bash": "bash"}
TOOLS = [{
    "name": name,
    "description": f"Run a complete {language} script in the sandbox. Pass only {{\"code\": \"your script\"}}; the tool name selects the interpreter. Every call starts a fresh process: imports and variables do not persist; files in the working directory do. Send a self-contained script with all required imports. Read context.json input paths and use work_dir() for temporary files. Only files-mode tasks deliver files. In text mode submit a concise summary with finish_task().",
    "inputSchema": {"type": "object", "properties": {
        "code": {"type": "string", "minLength": 1, "maxLength": 100000}},
        "required": ["code"], "additionalProperties": False}
} for name, language in TOOL_LANGUAGES.items()]


class InvalidCodeArguments(ValueError):
    pass


def script_arguments(language, args):
    if language not in TOOL_LANGUAGES.values():
        raise InvalidCodeArguments('choose execute_python or execute_bash')
    if not isinstance(args, dict):
        raise InvalidCodeArguments('arguments must be an object with a code field')
    code = args.get('code')
    if not isinstance(code, str) or not code.strip() or len(code) > 100_000:
        raise InvalidCodeArguments('code is required and must be a non-empty string of at most 100000 characters')
    if set(args) - {'code'}:
        raise InvalidCodeArguments('only code is accepted; select Python or Bash with the tool name')
    return language, code


def execute(language, args, *, request_id=None):
    language, code = script_arguments(language, args)
    operation = 'execute_' + language
    identity = begin(operation=operation, request_id=request_id)
    result = None
    try:
        result = _execute(language, code)
        return result
    finally:
        exit_code = result.get('exit_code') if isinstance(result, dict) else None
        issue = failure_issue(result) if type(exit_code) is int and exit_code else None
        finish(identity, operation=operation, exit_code=exit_code, failure=safe_failure(issue),
               outcome=('completed' if exit_code == 0 else 'failed') if type(exit_code) is int else 'unknown')


def _execute(language, code):
    if language == "python":
        try:
            compile(code, "<sandbox-script>", "exec")
        except SyntaxError as error:
            return {"exit_code": 1, "stdout": "", "stderr": f'SyntaxError at line {error.lineno}: {error.msg}',
                    "syntax_line": error.lineno}
    executable = [sys.executable, "-"] if language == "python" else ["/bin/bash", "-e", "-o", "pipefail"]
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH", "WORK_DIR", "EDIT_ARTIFACT_DIR",
            "EDIT_CONTEXT_JSON", "EDIT_RESULT_MODE", "XIAOBAI_TASK_RESULT_JSON", "XIAOBAI_TASK_REPORT") if key in os.environ}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as source:
        source.write(code.encode())
        source.seek(0)
        with subprocess.Popen(executable, cwd="/workspace/edit/work", env=env, start_new_session=True,
                              stdin=source, stdout=out, stderr=err) as child:
            timed_out = False
            try:
                child.wait(int(os.environ.get("XIAOBAI_SANDBOX_CODE_TIMEOUT_SECONDS", "90")))
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
        for file in (out, err):
            file.seek(max(0, file.tell() - 8192))
        stdout, stderr = out.read(8192).decode("utf-8", "replace"), err.read(8192).decode("utf-8", "replace")
        if timed_out:
            stderr += '\nScript timed out; the script process group was stopped.'
        return {"exit_code": 124 if timed_out else child.returncode, "stdout": stdout, "stderr": stderr}


def call(params, *, request_id=None):
    try:
        name = params.get('name') if isinstance(params, dict) else None
        if not isinstance(name, str) or name not in TOOL_LANGUAGES:
            raise InvalidCodeArguments('tools/call requires execute_python or execute_bash and arguments={"code":"your script"}')
        return execute(TOOL_LANGUAGES[name], params.get('arguments'), request_id=request_id)
    except InvalidCodeArguments as error:
        message = 'Invalid script tool arguments: ' + str(error) + '. No script was started.'
        return {'exit_code': 1, 'stdout': '', 'stderr': message,
                'error': {'code': 'invalid_input', 'phase': 'input_validation',
                          'retryable': True, 'side_effect_state': 'none'}}
    except (OSError, ValueError, KeyError) as error:
        # Do not echo submitted code, arbitrary values, paths or credentials.
        frames = traceback.extract_tb(error.__traceback__, limit=4)
        location = ' -> '.join(f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}' for frame in frames)
        reason = (f'errno={error.errno} ({os.strerror(error.errno)})' if isinstance(error, OSError)
                  and isinstance(error.errno, int) else 'invalid execution environment or internal tool state')
        return {'exit_code': 1, 'stdout': '', 'stderr':
                f'Could not start script or collect its output: {type(error).__name__}: {reason}. Location: {location}'}


def failure_issue(value):
    stderr,stdout=str(value.get("stderr", "")),str(value.get("stdout", ""))
    error = value.get('error') or {}
    classification = ({'code': 'script_arguments_invalid'} if error.get('code') == 'invalid_input'
                      and error.get('side_effect_state') == 'none' else
                      classify(stderr + "\n" + stdout, value["exit_code"]))
    return diagnostic({**classification, "line":value.get('syntax_line',classification.get('line')),
                       "stderr_tail":stderr, "stdout_tail":stdout})


def main():
    resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024**2, 512 * 1024**2))
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method, params = request["method"], request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                      "serverInfo": {"name": "xiaobai-code", "version": "1"}, "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            value = call(params, request_id=request["id"])
            if value["exit_code"] and os.environ.get("XIAOBAI_SCRIPT_ISSUES"):
                issue = failure_issue(value)
                path = Path(os.environ["XIAOBAI_SCRIPT_ISSUES"])
                with path.open("a", encoding="utf-8") as sink:
                    sink.write(json.dumps(issue, ensure_ascii=False) + "\n")
            result = {"isError": value["exit_code"] != 0,
                      "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
