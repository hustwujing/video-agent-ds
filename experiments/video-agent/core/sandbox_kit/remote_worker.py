"""Run one video editing script inside its disposable sandbox."""

import hashlib
import json
import os
import resource
import signal
import stat
import subprocess
import sys
from collections import deque
from pathlib import Path
from threading import Thread

WORK_DIR = Path("/workspace/edit")
KIT_DIR = Path(__file__).resolve().parent
MAX_OUTPUT_BYTES = 512 * 1024 * 1024
LOG_TAIL_BYTES = 16 * 1024


def inspect_output(output: Path) -> dict:
    try:
        fd = os.open(output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_OUTPUT_BYTES:
            return {}
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"size": info.st_size, "sha256": digest}


def main() -> None:
    job = json.loads((WORK_DIR / "job.json").read_text(encoding="utf-8"))
    output = WORK_DIR / job["output_name"]
    scratch = WORK_DIR / "work"
    scratch.mkdir(mode=0o700)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": str(KIT_DIR),
        "EDIT_CONTEXT_JSON": str(WORK_DIR / "context.json"),
        "OUTPUT_PATH": str(output),
        "WORK_DIR": str(scratch),
    }
    if job["has_run"]:
        env["RUN_DIR"] = str(WORK_DIR)
    script = str(WORK_DIR / "script")
    cmd = [sys.executable, script] if job["language"] == "python" else ["/bin/bash", "-e", "-o", "pipefail", script]
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES))
    timed_out = False
    # Pipes let us bound captured logs independently of the output file limit.
    def collect(pipe, chunks):
        with pipe:
            for chunk in iter(lambda: pipe.read(4096), b""):
                chunks.append(chunk)

    with subprocess.Popen(
        cmd, cwd=scratch, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    ) as process:
        logs = [deque(maxlen=LOG_TAIL_BYTES // 4096) for _ in range(2)]
        readers = [Thread(target=collect, args=(pipe, chunks), daemon=True)
                   for pipe, chunks in zip((process.stdout, process.stderr), logs, strict=True)]
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=job["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            for reader in readers:
                reader.join(timeout=1)
        tails = [b"".join(chunks).decode("utf-8", errors="replace") for chunks in logs]
        result = {"exit_code": process.returncode, "timed_out": timed_out,
                  "stdout": tails[0], "stderr": tails[1]}
    if not timed_out and result["exit_code"] == 0:
        result["output"] = inspect_output(output)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
