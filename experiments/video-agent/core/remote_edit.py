"""Shared Aliyun sandbox configuration and verified artifact download."""
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

SANDBOX_USER = "updream"
WORK_DIR = Path("/workspace/edit")
MAX_INPUT_BYTES = 2 * 1024**3
MAX_OUTPUT_BYTES = 512 * 1024**2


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
