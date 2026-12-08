"""Run and recover durable Aliyun edit jobs independently of a Pi session."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import edit_queue as queue
from .edit_script import (
    DEFAULT_TIMEOUT_SEC, MAX_TIMEOUT_SEC, MIN_TIMEOUT_SEC, _build_local_edit_context,
    _prepare_remote_edit_context, run_edit_script, validate_edit_request,
)
from .loader import OWNER_ID
from .orchestrator import load_run_state
from .remote_edit import MAX_INPUT_BYTES, SANDBOX_USER, WORK_DIR, _configuration, _download

logger = logging.getLogger(__name__)
RESULT_PATH = str(WORK_DIR / "result.json")
# Creating the directory before execution makes a repeated launch RPC harmless.
LAUNCH = (
    "if mkdir .launched 2>/dev/null; then "
    "python3 /opt/updream-edit/remote_worker.py > .result.tmp && mv .result.tmp result.json; fi"
)
TRANSFER_SLOTS = threading.BoundedSemaphore(2)
WAKEUP_AVAILABLE = threading.Event()


def scoped_conversation(conversation: str) -> str:
    return OWNER_ID + "_" + conversation if OWNER_ID else conversation


def submit(conversation: str, token: str, **request) -> dict:
    run_id = request.get("run_id")
    validate_edit_request(
        request["code"], request["language"], run_id, request["output_target"],
        request.get("target_shot_id"), request["output_ext"],
    )
    if run_id:
        state = load_run_state(run_id)
        owner = state.get("conversation_id")
        if owner and owner != conversation:
            raise ValueError("Run belongs to a different conversation")
        if request["output_target"] == "shot_take" and not any(
            shot["shot_id"] == request["target_shot_id"] for shot in state["video_shots"]
        ):
            raise ValueError("Unknown target shot")
    context, files = _prepare_remote_edit_context(
        _build_local_edit_context(run_id), run_id, request.pop("upload_ids", None),
    )
    sources = {}
    for dest, path in files.items():
        info = path.stat()
        sources[dest] = {"path": str(path), "identity": file_identity(info)}
    if sum(entry["identity"][2] for entry in sources.values()) > MAX_INPUT_BYTES:
        raise ValueError("Combined editing inputs exceed 2 GiB")
    template, _ = _configuration()
    request["timeout_sec"] = max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, int(
        request.get("timeout_sec") or DEFAULT_TIMEOUT_SEC
    )))
    return queue.submit(scoped_conversation(conversation), token, {
        "title": request["title"][:80], "request": request, "context": context,
        "sources": sources, "template": template, "owner_id": OWNER_ID,
    })


def file_identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def inventory(job_id: str, opts: dict) -> list:
    from e2b import Sandbox
    from e2b.sandbox.sandbox_api import SandboxQuery

    query = SandboxQuery(metadata={"app": "updream-video-edit-queue", "job_id": job_id})
    pages = Sandbox.list(query=query, **opts)
    items = []
    while pages.has_next:
        items.extend(pages.next_items())
    return items


def cleanup(job: dict) -> None:
    from e2b import Sandbox
    from e2b.exceptions import SandboxNotFoundException

    _, opts = _configuration()
    ids = [job["sandbox_id"]] if job["sandbox_id"] else []
    if not ids and job["allocation_until"]:
        ids = [item.sandbox_id for item in inventory(job["job_id"], opts)]
        if not ids and time.time() < job["allocation_until"]:
            queue.change(job, "cleanup", release=5)
            return
    for sandbox_id in ids:
        try:
            Sandbox.kill(sandbox_id, **{**opts, "request_timeout": 15})
        except SandboxNotFoundException:
            pass
    queue.change(job, "done", release=0)
    WAKEUP_AVAILABLE.set()


def stage_inputs(sandbox, job: dict, payload: dict) -> None:
    request = payload["request"]
    extension = request["output_ext"]
    if not extension.startswith("."):
        extension = "." + extension
    metadata = {
        "language": request["language"], "timeout": request["timeout_sec"],
        "output_name": "output" + extension.lower(), "has_run": bool(job["run_id"]),
    }
    with TRANSFER_SLOTS:
        for target,path_info in payload["sources"].items():
            queue.owned(job, cancellable=True)
            fd = os.open(path_info["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or file_identity(info) != path_info["identity"]:
                    raise ValueError("Queued editing input changed")
                sandbox.files.write(target, source, user=SANDBOX_USER)
                if file_identity(os.fstat(source.fileno())) != path_info["identity"]:
                    raise ValueError("Queued editing input changed during upload")
        queue.owned(job, cancellable=True)
        for name, data in (
            ("script", request["code"]), ("context.json", json.dumps(payload["context"], ensure_ascii=False)),
            ("job.json", json.dumps(metadata)),
        ):
            sandbox.files.write(str(WORK_DIR / name), data, user=SANDBOX_USER)


def execute(job: dict) -> None:
    from e2b import Sandbox
    from e2b.exceptions import FileNotFoundException, SandboxNotFoundException

    _, opts = _configuration()
    payload = json.loads(job["payload"])
    request = payload["request"]
    ttl = request["timeout_sec"] + 240
    phase = job["phase"]
    if phase == "publishing":
        publish(job, payload, json.loads(job["result"]), None)
        return
    if phase == "staging":
        job = queue.change(job, "allocating", cancellable=True,
                           allocation_until=int(time.time()) + ttl + 80)
        sandbox = Sandbox.create(
            template=payload["template"], timeout=ttl, secure=True,
            network={"allow_public_traffic": False, "deny_out": ["0.0.0.0/0"]},
            metadata={"app": "updream-video-edit-queue", "job_id": job["job_id"]}, **opts,
        )
        job = queue.change(job, "allocating", sandbox_id=sandbox.sandbox_id)
    elif phase == "allocating" and not job["sandbox_id"]:
        matches = inventory(job["job_id"], opts)
        if not matches:
            if time.time() >= job["allocation_until"]:
                finish(job, "failed", {"error": "阿里云沙箱创建结果未确认"})
            else:
                queue.change(job, "allocating", release=4)
            return
        job = queue.change(job, "allocating", sandbox_id=matches[0].sandbox_id)
        sandbox = Sandbox.connect(job["sandbox_id"], **opts)
    else:
        try:
            sandbox = Sandbox.connect(job["sandbox_id"], **opts)
        except SandboxNotFoundException:
            finish(job, "failed", {"error": "远端剪辑沙箱已过期或关闭"})
            return

    if job["phase"] == "allocating":
        stage_inputs(sandbox, job, payload)
        job = queue.change(job, "executing", cancellable=True,
                           execution_until=int(time.time()) + request["timeout_sec"] + 45)

    queue.owned(job, cancellable=True)
    try:
        receipt = json.loads(sandbox.files.read(RESULT_PATH, user=SANDBOX_USER))
    except FileNotFoundException:
        if time.time() >= job["execution_until"]:
            finish(job, "failed", {"error": "等待远端剪辑结果超时", "timed_out": True})
            return
        if not sandbox.files.exists(str(WORK_DIR / ".launched"), user=SANDBOX_USER):
            sandbox.commands.run(
                LAUNCH, background=True, user=SANDBOX_USER, cwd=str(WORK_DIR),
                timeout=request["timeout_sec"] + 15,
            )
        queue.change(job, "executing", release=2)
        return
    publish(job, payload, receipt, sandbox)


def publish(job: dict, payload: dict, receipt: dict, sandbox) -> None:
    def collect(_context, _files, _script, output, **_kwargs):
        if sandbox is not None:
            if receipt.get("output"):
                with TRANSFER_SLOTS:
                    queue.owned(job, cancellable=True)
                    _download(sandbox, str(WORK_DIR / ("output" + output.suffix)), output, receipt["output"])
            queue.change(job, "publishing", cancellable=True,
                         result=json.dumps(receipt, ensure_ascii=False))
        elif receipt.get("output"):
            expected = receipt["output"]
            with output.open("rb") as media:
                if (os.fstat(media.fileno()).st_size != expected["size"]
                        or hashlib.file_digest(media, "sha256").hexdigest() != expected["sha256"]):
                    raise ValueError("Downloaded edit output no longer matches its receipt")
        return receipt["exit_code"], receipt["stdout"], receipt["stderr"], receipt["timed_out"]

    def reserve_publication():
        queue.owned(job, cancellable=True)

    result = run_edit_script(
        **payload["request"], job_id=job["job_id"], frozen_context=payload["context"],
        execute_remote=collect, before_register=reserve_publication,
    )
    if receipt.get("output"):
        result.update(sha256=receipt["output"]["sha256"], size_bytes=receipt["output"]["size"])
    finish(job, "completed" if result["ok"] else "failed", result)


def finish(job: dict, outcome: str, result: dict) -> None:
    queue.change(job, "cleanup", outcome=outcome,
                 result=json.dumps(result, ensure_ascii=False), release=0)


def step(job: dict) -> None:
    try:
        if job["phase"] == "cleanup":
            cleanup(job)
        else:
            queue.owned(job, cancellable=True)
            execute(job)
    except queue.Cancelled:
        finish(job, "cancelled", {})
    except queue.LeaseLost:
        return
    except (ValueError, PermissionError, FileNotFoundError):
        finish(job, "failed", {"error": "剪辑参数或素材无效"})
    except Exception as exc:
        logger.warning("Edit job %s phase %s: %s", job["job_id"], job["phase"], type(exc).__name__)
        live = queue.owned(job)
        if live["phase"] == "allocating" and not live["sandbox_id"]:
            queue.change(job, "allocating", release=4)
        elif live["phase"] == "cleanup":
            queue.change(job, "cleanup", release=8)
        elif live["execution_until"] and time.time() < live["execution_until"] + 60:
            queue.change(job, live["phase"], release=3)
        else:
            finish(job, "failed", {"error": "远端剪辑服务调用失败"})


def dispatch_wakeups(token: str) -> None:
    port = int(os.environ.get("VIDEO_AGENT_EDIT_WAKE_PORT", "3456"))
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

    def request(method: str, body: dict | None = None) -> tuple[int, dict]:
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            client.request(method, "/internal/edit-wakeup", json.dumps(body) if body else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read(32768))
        finally:
            client.close()

    while True:
        WAKEUP_AVAILABLE.wait(2)
        WAKEUP_AVAILABLE.clear()
        try:
            status, session = request("GET")
            if status != 200:
                continue
            for conversation in session.get("conversationIds", []):
                job = queue.take_wakeup(conversation)
                if job is None:
                    continue
                status, _ = request("POST", {"conversationId": conversation, "job": job})
                if status == 409:
                    queue.defer_wakeup(conversation, job["job_id"])
        except (OSError, ValueError, http.client.HTTPException):
            # MySQL retains the notification across bridge outages and ambiguous sends.
            continue
        except Exception as exc:
            logger.warning("Edit notification dispatch unavailable: %s", type(exc).__name__)


def owner_step(job: dict) -> None:
    owner = json.loads(job["payload"]).get("owner_id")
    if not owner:
        step(job)
        return
    if not job["conversation_id"].startswith(owner + "_"):
        raise ValueError("Editing job workspace does not match its conversation")
    launcher = Path(__file__).with_name("owner_exec.py")
    subprocess.run(
        [sys.executable, str(launcher), sys.executable, "-m", "core.edit_worker", "step"],
        input=json.dumps(job), text=True, check=True, timeout=900,
        env={**os.environ, "VIDEO_AGENT_OWNER_ID": owner},
    )


def run_worker(limit: int) -> None:
    token = os.environ.get("VIDEO_AGENT_EDIT_WAKE_TOKEN")
    if token:
        threading.Thread(target=dispatch_wakeups, args=(token,), daemon=True).start()
    with ThreadPoolExecutor(max_workers=limit) as pool:
        pending = {}
        heartbeat_at = 0.0
        while True:
            for future in list(pending):
                if future.done():
                    del pending[future]
                    try:
                        future.result()
                    except Exception as exc:
                        logger.warning("Edit job recovery will resume: %s", type(exc).__name__)
            try:
                if time.monotonic() >= heartbeat_at:
                    for job in pending.values():
                        queue.renew(job)
                    heartbeat_at = time.monotonic() + 5
                while len(pending) < limit:
                    job = queue.claim(limit)
                    if job is None:
                        break
                    pending[pool.submit(owner_step, job)] = job
            except Exception as exc:
                logger.warning("Edit queue unavailable: %s", type(exc).__name__)
                time.sleep(2)
            time.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    worker = sub.add_parser("worker")
    worker.add_argument("--concurrency", type=int, default=4)
    sub.add_parser("step")
    for name in ("list", "get", "cancel", "ack-wakeup"):
        command = sub.add_parser(name)
        command.add_argument("conversation")
        if name in ("get", "cancel", "ack-wakeup"):
            command.add_argument("job_id")
    args = parser.parse_args()
    if args.action == "worker":
        run_worker(max(1, args.concurrency))
        return
    if args.action == "step":
        job = json.load(sys.stdin)
        if not OWNER_ID or not job["conversation_id"].startswith(OWNER_ID + "_"):
            raise ValueError("Unscoped editing worker")
        step(job)
        return
    conversation = scoped_conversation(args.conversation)
    try:
        if args.action == "list":
            data = queue.snapshot(conversation)
        elif args.action == "ack-wakeup":
            queue.acknowledge_wakeup(conversation, args.job_id)
            data = None
        else:
            data = queue.view(conversation, args.job_id, cancel=args.action == "cancel")
        print(json.dumps({"ok": True, "data": data}, ensure_ascii=False))
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
    except Exception as exc:
        logger.warning("Edit queue request failed: %s", type(exc).__name__)
        print(json.dumps({"ok": False, "error": "剪辑任务服务暂时不可用"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
