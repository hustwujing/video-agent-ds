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

from sandbox_issues import classify, diagnostic
from activity import begin,finish

TOOL = {
    "name": "execute_code",
    "description": "Run a complete Python or Bash script in the sandbox. Send Python directly with language=python. Read context.json input paths and write final files to /workspace/edit/deliverables.",
    "inputSchema": {"type": "object", "properties": {"language": {"enum": ["python", "bash"]},
                    "code": {"type": "string", "minLength": 1, "maxLength": 100000}}, "required": ["language", "code"], "additionalProperties": False}
}


class InvalidCodeArguments(ValueError):
    pass


def script_arguments(args):
    if not isinstance(args, dict):
        raise InvalidCodeArguments('arguments must be an object with language and code fields')
    language, code = args.get('language'), args.get('code')
    if not isinstance(language, str) or language not in {'python', 'bash'}:
        raise InvalidCodeArguments('language is required and must be python or bash')
    if not isinstance(code, str) or not code.strip() or len(code) > 100_000:
        raise InvalidCodeArguments('code is required and must be a non-empty string of at most 100000 characters')
    if set(args) - {'language', 'code'}:
        raise InvalidCodeArguments('only language and code fields are accepted')
    return language, code


def execute(args):
    language, code = script_arguments(args)
    identity=begin()
    try:return _execute(language, code)
    finally:finish(identity)


def _execute(language, code):
    if language == "python":
        try:
            compile(code, "<sandbox-script>", "exec")
        except SyntaxError as error:
            return {"exit_code": 1, "stdout": "", "stderr": f'SyntaxError at line {error.lineno}: {error.msg}',
                    "syntax_line": error.lineno}
    executable = [sys.executable, "-"] if language == "python" else ["/bin/bash", "-e", "-o", "pipefail"]
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH", "WORK_DIR", "EDIT_ARTIFACT_DIR",
            "EDIT_CONTEXT_JSON", "XIAOBAI_TASK_RESULT_JSON", "XIAOBAI_TASK_REPORT") if key in os.environ}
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


def call(params):
    try:
        if not isinstance(params, dict) or params.get('name') != TOOL['name']:
            raise InvalidCodeArguments('tools/call requires name=execute_code and an arguments object')
        return execute(params.get('arguments'))
    except InvalidCodeArguments as error:
        message = 'Invalid execute_code arguments: ' + str(error) + '. No script was started.'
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
    return diagnostic({**classify(stderr + "\n" + stdout, value["exit_code"]),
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
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            value = call(params)
            if value["exit_code"] and os.environ.get("XIAOBAI_SCRIPT_ISSUES"):
                issue = failure_issue(value)
                if value.get("syntax_line"):
                    issue["line"] = value["syntax_line"]
                path = Path(os.environ["XIAOBAI_SCRIPT_ISSUES"])
                with path.open("a", encoding="utf-8") as sink:
                    sink.write(json.dumps(issue) + "\n")
            result = {"isError": value["exit_code"] != 0,
                      "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
