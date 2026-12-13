"""Stage one editing job in an Aliyun Agent Sandbox via its E2B API."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from .loader import LIBRARY_ROOT, RUNS_ROOT, TEMPLATES_ROOT, WORKSPACE_ROOT,allowed_local_media_path
from .sandbox_kit.remote_worker import MAX_OUTPUT_BYTES, WORK_DIR

SANDBOX_USER = "updream"
MAX_INPUT_BYTES = 2 * 1024**3
ASSET_FIELDS = {
    "bgm_path", "preferred_video", "generated_video", "source_video",
    "local_path", "selected_view_local", "output_video",
}


def backend() -> str:
    name = os.environ.get("VIDEO_AGENT_EDIT_BACKEND", "local").strip()
    if name not in ("local", "aliyun"):
        raise ValueError("VIDEO_AGENT_EDIT_BACKEND must be local or aliyun")
    return name


def remote_context(
    context: dict[str, Any], run_dir: Path | None, upload_ids: set[str],
    workspace_inputs: list[str] | None = None,
    attachment_inputs: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Path]]:
    """Map allowed local media to stable, sandbox-local paths."""
    allowed_uploads = {
        Path(item["local_path"]).resolve()
        for item in context["uploads"] if item["upload_id"] in upload_ids
    }
    allowed_roots = [TEMPLATES_ROOT.resolve()]
    if not os.getenv("VIDEO_AGENT_TEMPLATES_ROOT") and LIBRARY_ROOT.exists():
        allowed_roots.append(LIBRARY_ROOT.resolve())
    if run_dir is not None:
        allowed_roots.append(run_dir.resolve())
    upload_root = (RUNS_ROOT / "uploads").resolve()
    pinned = {(WORKSPACE_ROOT / name).resolve() for name in workspace_inputs or []}
    pinned.update(Path(item["local_path"]).resolve() for item in attachment_inputs or [])
    if not all(path.is_relative_to(WORKSPACE_ROOT) for path in pinned):
        raise ValueError("Invalid workspace input")
    files: dict[str, Path] = {}

    def stage(value: str | None) -> str | None:
        if not value or not Path(value).is_absolute():
            return None
        source = Path(value).resolve()
        allowed = (source in allowed_uploads and source.is_relative_to(upload_root)) or source in pinned
        if workspace_inputs is None:
            allowed = allowed or any(source.is_relative_to(root) for root in allowed_roots) or allowed_local_media_path(source)
        if not allowed or not source.is_file():
            return None
        key = hashlib.sha256(os.fsencode(source)).hexdigest()[:24]
        suffix = source.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
            suffix = ""
        remote = str(WORK_DIR / "assets" / (key + suffix))
        files[remote] = source
        return remote

    def rewrite(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: stage(item) if key in ASSET_FIELDS else rewrite(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        return value

    # The upload list is shared by the prototype. Stage only run-bound or explicitly selected uploads.
    selected = {
        **context,
        "uploads": (attachment_inputs if attachment_inputs is not None else
                    [item for item in context["uploads"] if item["upload_id"] in upload_ids]),
        "audit_refs": [],
    }
    if workspace_inputs is not None:
        selected["workspace_inputs"] = [{"ref": "workspace:" + name, "path": name, "local_path": str(WORKSPACE_ROOT / name)}
                                        for name in workspace_inputs]
    selected["uploads"] = [{**item, "ref": "asset:" + item["upload_id"]} for item in selected["uploads"]]
    mapped = rewrite(selected)
    mapped["uploads"] = [item for item in mapped["uploads"] if item["local_path"]]
    if attachment_inputs is not None:
        mapped["inputs"] = [
            *[{**item, "path": item["filename"]} for item in mapped["uploads"]],
            *mapped.get("workspace_inputs", []),
        ]
    mapped["audit_refs"] = [[label, target] for label, source in context.get("audit_refs", [])
                            if (target := stage(source))]
    mapped["active_shots"] = [shot for shot in mapped["active_shots"] if shot["preferred_video"]]
    if run_dir is not None:
        mapped["run_dir"] = str(WORK_DIR)
    mapped["capabilities"] = {"source": "aliyun", "verified": False}
    mapped["execution_backend"] = "aliyun"
    return mapped, files


def _configuration() -> tuple[str, dict[str, Any]]:
    prefix = "VIDEO_AGENT_EDIT_SANDBOX_"
    required = ("TEMPLATE", "API_KEY", "API_URL", "DOMAIN")
    config = {key: os.environ.get(prefix + key, "").strip() for key in required}
    missing = [prefix + key for key in required if not config[key]]
    if missing:
        raise RuntimeError("Missing Aliyun editing configuration: " + ", ".join(missing))
    return config["TEMPLATE"], {
        "api_key": config["API_KEY"],
        "api_url": config["API_URL"],
        "domain": os.environ.get(prefix + "DATA_DOMAIN", "").strip() or config["DOMAIN"],
        "request_timeout": int(os.environ.get("XIAOBAI_SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS", "60")),
    }


def _download(sandbox: Any, remote: str, output: Path, receipt: dict[str, Any]) -> None:
    size, expected = receipt.get("size"), receipt.get("sha256")
    if not isinstance(size, int) or not 0 < size <= MAX_OUTPUT_BYTES:
        raise RuntimeError("Remote output size is invalid")
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise RuntimeError("Remote output digest is invalid")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".edit-", delete=False) as target:
            temp_path = Path(target.name)
            digest = hashlib.sha256()
            received = 0
            with sandbox.files.read(remote, format="stream", user=SANDBOX_USER) as stream:
                for chunk in stream:
                    received += len(chunk)
                    if received > size:
                        raise RuntimeError("Remote output exceeds its declared size")
                    target.write(chunk)
                    digest.update(chunk)
            if received != size or digest.hexdigest() != expected:
                raise RuntimeError("Remote output failed size or SHA-256 verification")
            target.flush()
            os.fsync(target.fileno())
        temp_path.replace(output)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def run_remote(
    context: dict[str, Any], files: dict[str, Path], script: Path, output: Path,
    *, language: str, timeout_sec: int, script_id: str,
) -> tuple[int, str, str, bool]:
    template, options = _configuration()
    from e2b import Sandbox

    sizes = {path: path.stat().st_size for path in files.values()}
    if sum(sizes.values()) > MAX_INPUT_BYTES:
        raise ValueError("Combined editing inputs exceed 2 GiB")
    # One accepted execution per disposable sandbox. TTL also covers client loss.
    sandbox = None

    def terminate(_signum, _frame):
        raise InterruptedError("Remote editing cancelled")

    previous_term = signal.signal(signal.SIGTERM, terminate)
    try:
        sandbox = Sandbox.create(
            template=template, timeout=timeout_sec + 180, secure=True,
            network={"allow_public_traffic": False, "deny_out": ["0.0.0.0/0"]},
            metadata={"app": "updream-video-edit", "script_id": script_id},
            **options,
        )
        for remote, source in files.items():
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != sizes[source]:
                    raise RuntimeError("Editing input changed during staging")
                sandbox.files.write(remote, handle, user=SANDBOX_USER)
        remote_output = WORK_DIR / ("output" + output.suffix)
        sandbox.files.write(str(WORK_DIR / "script"), script.read_bytes(), user=SANDBOX_USER)
        sandbox.files.write(str(WORK_DIR / "context.json"), json.dumps(context, ensure_ascii=False), user=SANDBOX_USER)
        sandbox.files.write(str(WORK_DIR / "job.json"), json.dumps({
            "language": language, "timeout": timeout_sec,
            "output_name": remote_output.name, "has_run": context.get("run_id") is not None,
        }), user=SANDBOX_USER)
        command = sandbox.commands.run(
            "python3 /opt/updream-edit/remote_worker.py",
            user=SANDBOX_USER, cwd=str(WORK_DIR), timeout=timeout_sec + 15,
        )
        result = json.loads(command.stdout)
        if result.get("output"):
            _download(sandbox, str(remote_output), output, result["output"])
        return result["exit_code"], result["stdout"], result["stderr"], result["timed_out"]
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        if sandbox is not None:
            try:
                sandbox.kill(request_timeout=15)
            except Exception:
                print("Remote edit cleanup unconfirmed. Sandbox TTL will expire.", file=sys.stderr)
