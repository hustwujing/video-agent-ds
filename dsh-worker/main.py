import logging
import os
import re
import shutil
import sys
import tempfile
import time
import signal
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from mcp import Bridge, Handler
from shared_runtime import Group
from tools import Tools

from shared import db, telemetry as obs, turns
from shared.errors import Cancelled, Failure, OperationError, from_exception
from shared.lease import heartbeat
from shared.runtime_config import validate, value as configured, allocation
from shared.turn_ready import Waiter
from shared.objects import ObjectStore
from shared.settings import DATA, setting
from shared import library_paths
from shared.material_sync import Synchronizer

log = logging.getLogger("xiaobai.dsh")


def report_progress(conversation, turn, stage):
    with db.tx() as cur:
        turns.assert_running(cur, conversation["id"], turn["id"], conversation["lease"])
        db.event(cur, conversation["id"], "turn.progress", {"status": "working", "stage": stage}, turn["id"])


def adapt_events(conversation, turn, check):
    cid, turn_id = conversation["id"], turn["id"]

    def notify(notification):
        check()
        obs.capture("dsh.rpc", "output", notification.payload, fields={"method": notification.method})
        if notification.method != "session.event":
            return
        item = notification.payload.get("event", {})
        kind = item.get("type")
        if isinstance(kind, str) and kind.startswith(("compaction/", "context/compact")):
            obs.event("dsh.compaction", stage=kind)
        if kind not in {"assistant/message", "step/start"}:
            return
        if kind == "assistant/message":
            data = item.get("data", {})
            message = data.get("message", data)
            text = "".join(block.get("text", "") for block in message.get("content", [])
                           if block.get("type") == "text")
            if not text:
                return
            payload = {"text": text}
            public_kind = "assistant.message"
        else:
            public_kind, payload = "turn.progress", {"status": "working"}
        with db.tx() as cur:
            current=turns.assert_running(cur, cid, turn_id, conversation["lease"],with_source=True)
            if current is None:raise db.LeaseLost()
            db.event(cur, cid, public_kind, payload, turn_id,turn_source=current['source'])

    return notify


@contextmanager
def watch_stop(runtime, conversation, turn):
    stop = Event()
    cancelled = Event()
    lost = Event()
    cid, tid = conversation["id"], turn["id"]

    def state():
        with db.tx() as cur:
            cur.execute("SELECT t.cancel_requested,c.lease,c.lease_until>NOW(6) AS active "
                        "FROM turns t JOIN conversations c ON c.id=t.conversation_id WHERE t.id=%s AND c.id=%s",
                        (tid, cid))
            return cur.fetchone()

    def watch():
        interrupted_at = None
        while not stop.wait(configured("DSH_CANCEL_POLL_SECONDS")):
            try:
                row = state()
                if not row or row["lease"] != conversation["lease"] or not row["active"]:
                    lost.set()
                elif row["cancel_requested"]:
                    cancelled.set()
                if lost.is_set() or cancelled.is_set():
                    interrupted_at = interrupted_at or time.monotonic()
                    runtime.interrupt(force=time.monotonic() - interrupted_at >= 2)
            except Exception as error:
                obs.event("turn.control.poll_failed", level=logging.WARNING, error_type=type(error).__name__)

    def check():
        if cancelled.is_set():
            raise Cancelled()
        if lost.is_set():
            raise db.LeaseLost()

    with db.tx() as cur:
        turns.assert_running(cur, cid, tid, conversation["lease"])
    thread = Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield check
    finally:
        stop.set()
        thread.join()


def execute(runtime, bridge, conversation, turn):
    cid, sid = conversation["id"], conversation["session_id"]
    with obs.bind(trace_id=turn.get("trace_id") or turn["id"],conversation_id=cid,turn_id=turn["id"],root_turn_id=turn.get('root_turn_id') or turn['id'],root_queued_at=turn.get('root_queued_at')):
        obs.event('turn.start',source=turn['source'],queue_wait_ms=turn.get('queue_wait_ms'),queued_at=turn.get('queued_at'),processing_started_at=turn.get('processing_started_at'))
        started=time.monotonic()
        try:return execute_turn(runtime,bridge,conversation,turn)
        finally:obs.event('turn.processing.end',processing_elapsed_ms=round((time.monotonic()-started)*1000),timing_scope='worker_execution')


def execute_turn(runtime, bridge, conversation, turn):
    cid, sid = conversation["id"], conversation["session_id"]
    phase = "initialization"
    with heartbeat("conversations", cid, conversation["lease"]), library_paths.pinned_task('turn',turn['id'],cid):
        try:
            with watch_stop(runtime, conversation, turn) as check, tempfile.TemporaryDirectory(dir=runtime.directory) as temp:
                root = Path(temp) / cid
                root.mkdir()
                store = ObjectStore()
                with bridge.use(Tools(conversation, turn, root, store=store, check=check)) as tools:
                    if turn["source"] == "studio":
                        tools.studio_action(db.decode(turn["payload"]))
                        obs.event("turn.end", status=turns.finish(conversation, turn))
                        return
                    tools.request = db.decode(turn["payload"]) or {}
                    phase = "session_restore" if conversation["checkpoint"] else "initialization"
                    report_progress(conversation, turn, phase)
                    session = runtime.session(sid, db.decode(conversation["checkpoint"]), store,
                                              should_yield=tools.should_yield)
                    phase = "execution"
                    report_progress(conversation, turn, "working")
                    check()
                    with db.tx() as cur:
                        cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND kind='agent_edit' "
                                    "AND status IN ('queued','running')", (cid,))
                        active = cur.fetchone()
                    from shared.task_contract import director_input
                    request = director_input(turns.input_text(turn, active["id"] if active else None))
                    obs.capture("dsh.rpc", "input", {"sessionId": sid, "contentBlocks": [{"type": "text", "text": request}]},
                                fields={"method": "session/prompt"})
                    obs.event("dsh.run.start", session_id=sid)
                    result = session.run(request, on_notification=adapt_events(conversation, turn, check))
                    obs.event("dsh.run.end", finish_reason=result.finish_reason)
                    # Release only this native session; disposal drains its log.
                    runtime.stop()
                    check()
                    if result.finish_reason not in {"success", "end_turn", "completed"}:
                        raise OperationError(Failure("dsh_execution_failed", "导演未正常完成本轮", "execution",
                                                     "查看排查编号后重新发送需要处理的消息"))
                    phase = "checkpoint"
                    report_progress(conversation, turn, phase)
                    checkpoint = runtime.checkpoint(sid, store)
                    status = turns.finish(conversation, turn, checkpoint=checkpoint)
                    obs.event("turn.end", status=status, checkpoint_objects=len(checkpoint) if status == "completed" else 0)
        except Cancelled:
            runtime.stop()
            obs.event("turn.end", status=turns.finish(conversation, turn))
        except db.LeaseLost:
            pass
        except Exception as error:
            runtime.stop()
            if phase == "session_restore":
                failure = Failure("native_session_unavailable", "会话检查点恢复失败", phase, "使用排查编号查看恢复日志")
            elif phase == "checkpoint":
                failure = Failure("checkpoint_failed", "会话检查点保存失败", phase, "使用排查编号查看存储日志")
            else:
                failure = from_exception(error, phase)
            obs.capture("turn.failure", "output", {"type": type(error).__name__, "detail": str(error)})
            status = turns.finish(conversation, turn, failure={"code": failure.code, "text": failure.message,
                                                               "error": failure.public(turn["id"])})
            obs.event("turn.end", level=logging.WARNING, status=status, error_code=failure.code,
                      error_type=type(error).__name__)
        finally:
            runtime.close()
            obs.event("turn.cleanup.end")


def scratch_root():
    root = DATA / "dsh"
    unit_directory = os.getenv("RUNTIME_DIRECTORY")
    if not unit_directory:
        return root
    slot = Path(unit_directory).name
    if not re.fullmatch(r"updream-video-ds-dsh-worker(?:@[a-zA-Z0-9_.-]+)?", slot):
        raise ValueError("Invalid DSH worker runtime directory")
    scratch = root / slot
    if root.is_symlink() or scratch.is_symlink():
        raise ValueError("Invalid DSH filesystem boundary")
    return scratch


def main():
    validate()
    logging.basicConfig(level=logging.INFO)
    setting("DEEPSEEK_API_KEY")
    library_sync=Synchronizer().start()
    runtime_root = scratch_root()
    runtime_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=runtime_root) as temp:
        address = str(Path(temp) / "mcp.sock")
        with Bridge(address, Handler) as bridge:
            runtime = Group(Path(temp), address)
            runtime.start_supervisor()
            wakeups = Waiter()
            stopping = Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stopping.set())
            capacity = allocation('CLUSTER_DIRECTOR_CONCURRENCY', 'DSH_WORKER_COUNT')
            executor = ThreadPoolExecutor(max_workers=max(1, capacity))
            active = set()
            try:
                while not stopping.is_set():
                    try:
                        for future in tuple(active):
                            if future.done():
                                active.remove(future)
                                future.result()
                        if len(active) < capacity and runtime.available():
                            if configured('LIBRARY_SYNC_ENABLED') and not (library_paths.cache_root()/'current/.release.json').is_file():
                                stopping.wait(.5)
                                continue
                            claim = turns.claim()
                            if claim:
                                active.add(executor.submit(execute, runtime.turn(claim[0]), bridge, *claim))
                                continue
                    except Exception as error:
                        log.warning("DSH queue unavailable: %s", type(error).__name__)
                    wakeups.wait()
            finally:
                wakeups.close()
                executor.shutdown(wait=True)
                runtime.close()
                library_sync.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--clear-local"]:
        if not os.getenv("RUNTIME_DIRECTORY"):
            raise SystemExit("Worker service runtime directory is required")
        root = scratch_root()
        if root.exists():
            shutil.rmtree(root)
    else:
        main()
