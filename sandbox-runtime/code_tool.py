"""Sandbox-local subprocess tool for the DeepSeek Harness SDK."""

import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile

from sandbox_issues import classify, diagnostic
from activity import begin,finish

TOOL = {
    "name": "execute_code",
    "description": "Run a complete Python or Bash script in the sandbox. Send Python directly with language=python. Read context.json input paths and write final files to /workspace/edit/deliverables.",
    "inputSchema": {"type": "object", "properties": {"language": {"enum": ["python", "bash"]},
                    "code": {"type": "string"}}, "required": ["language", "code"], "additionalProperties": False}
}


def execute(args):
    identity=begin()
    try:return _execute(args)
    finally:finish(identity)


def _execute(args):
    language, code = args["language"], args["code"]
    if language not in {"python", "bash"} or not isinstance(code, str) or len(code) > 100_000:
        raise ValueError("Invalid script")
    if language == "python":
        try:
            compile(code, "<sandbox-script>", "exec")
        except SyntaxError as error:
            return {"exit_code": 1, "stdout": "", "stderr": f'SyntaxError at line {error.lineno}: {error.msg}',
                    "syntax_line": error.lineno}
    executable = [sys.executable, "-"] if language == "python" else ["/bin/bash", "-e", "-o", "pipefail"]
    env = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH", "WORK_DIR", "EDIT_ARTIFACT_DIR",
            "EDIT_CONTEXT_JSON", "XIAOBAI_TASK_RESULT_JSON") if key in os.environ}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as source:
        source.write(code.encode())
        source.seek(0)
        with subprocess.Popen(executable, cwd="/workspace/edit/work", env=env, start_new_session=True,
                              stdin=source, stdout=out, stderr=err) as child:
            try:
                child.wait(int(os.environ.get("XIAOBAI_SANDBOX_CODE_TIMEOUT_SECONDS", "90")))
            except subprocess.TimeoutExpired:
                return {"exit_code": 124, "stderr": "Script timed out"}
            finally:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
        for file in (out, err):
            file.seek(max(0, file.tell() - 8192))
        return {"exit_code": child.returncode, "stdout": out.read(8192).decode("utf-8", "replace"),
                "stderr": err.read(8192).decode("utf-8", "replace")}


def failure_issue(value):
    stderr,stdout=str(value.get("stderr", "")),str(value.get("stdout", ""))
    output=stderr or stdout
    return diagnostic({**classify(stderr + "\n" + stdout, value["exit_code"]),
                       "stderr_tail":output})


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
            try:
                value = execute(params["arguments"])
            except (OSError, ValueError, KeyError) as error:
                value = {"exit_code": 1, "stderr": type(error).__name__}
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
