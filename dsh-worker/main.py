from shared.error_diagnostics import exception_details, report
import random
import logging
import os
import re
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
import template_original
from inbox import Inbox
from delivery import delivery_assets, download_links, protect_asset_links

from shared import db, telemetry as obs, turns
from shared.errors import Cancelled, Failure, OperationError, from_exception
from shared.lease import heartbeat
from shared.runtime_config import validate, value as configured, allocation
from shared.turn_ready import Waiter
from shared.objects import ObjectStore
from shared.settings import DATA, setting
from shared import library_paths
from shared.material_sync import Synchronizer

from shared.scheduler_diagnostics import reap

_INTERNAL_PUBLIC_TOKEN=re.compile(
    r'\b(?:pack_id|blueprint_id|run_id|upload_id|asset_id|item_id|task_id)\b'
    r'|(?<![A-Za-z0-9_])(?:char|bp|run|squad)_[A-Za-z0-9][A-Za-z0-9_-]*'
    r'|(?<![A-Za-z0-9_])shot_\d+[A-Za-z0-9_-]*'
    r'|`[a-z][a-z0-9]*(?:_[a-z0-9]+)+`'
    r'|(?:pending_upload|local_asset)://|\{(?:template-repository|conversation-workspace)\}'
    r'|/(?:data\d*|workspace|home)/'
)


# These annotations can also come from older checkpoints. Keep creative
# discussion of databases or cognition separate from internal control state.
_CONTROL_FIELD = re.compile(
    r'(?<![a-z0-9_])(?:working_memory|authorization_observation|pending_gates|lease_token'
    r'|(?:approval|job|consumed_job|turn|root_turn|conversation|gate|lease|input|request)_id)(?![a-z0-9_])'
    r'|(?:approval|original_job)=[0-9a-f]{32}'
    r'|(?:工作记忆|内部摘要|系统摘要|working memory).{0,80}(?:授权|审批|确认|校验|SQL|记录|提示|显示)'
    r'|(?:SQL|数据库)[ \t]*(?:检查|校验|确认|checks?|authorization).{0,64}(?:授权|审批|确认|consent|checks?)',
    re.IGNORECASE | re.ASCII,
)
_INLINE_NOTE = re.compile(r'[（(][^()（）\n]*[）)]')


def public_assistant_text(text,tools=None):
    """Publish by tool lifecycle state, never by matching one case's wording."""
    value=str(text or '').strip()
    if not value:return None
    if tools is not None and (getattr(tools,'suppress_assistant',False) or getattr(tools,'background_job',None) is not None):return None
    if getattr(tools, 'source', None) == 'media':
        from shared.generation_public import failure_summary
        summary = failure_summary(getattr(tools, 'request', None))
        if summary:
            value = summary
    # Product replies never expose repository IDs, portable-path tokens or
    # sandbox/host paths. Drop only affected sentences/lines so an otherwise
    # useful reply remains readable; raw model output stays in private traces.
    value, links = protect_asset_links(value, getattr(tools, 'cid', None))
    # Remove a private aside as a unit before splitting on its punctuation.
    value = _INLINE_NOTE.sub(lambda m: '' if _CONTROL_FIELD.search(m[0]) else m[0], value)
    # A query delimiter is part of a URL, not an English sentence boundary.
    parts=re.split(r'(?<=[。！？!\n])|(?<=\?)\s+',value)
    public=''.join(part for part in parts if not (_INTERNAL_PUBLIC_TOKEN.search(part) or _CONTROL_FIELD.search(part))).strip()
    for key, link in links.items():
        public=public.replace(key,link)
    return public or None


def report_progress(conversation, turn, stage):
    with db.tx() as cur:
        turns.assert_running(cur, conversation["id"], turn["id"], conversation["lease"])
        db.event(cur, conversation["id"], "turn.progress", {"status": "working", "stage": stage}, turn["id"])


def adapt_events(conversation, turn, check, tools=None):
    cid, turn_id = conversation["id"], turn["id"]

    def notify(notification):
        check()
        obs.capture("dsh.rpc", "output", notification.payload, fields={"method": notification.method})
        if notification.method != "session.event":
            return
        item = notification.payload.get("event", {})
        kind = item.get("type")
        context = tools.for_input(item.get('data', {}).get('inputTurnId')) if tools else None
        event_turn = context.turn if context else turn_id
        if isinstance(kind, str) and kind.startswith(("compaction/", "context/compact")):
            obs.event("dsh.compaction", stage=kind)
        if kind not in {"assistant/message", "step/start"}:
            return
        if kind == "assistant/message":
            data = item.get("data", {})
            message = data.get("message", data)
            text = "".join(block.get("text", "") for block in message.get("content", [])
                           if block.get("type") == "text")
            original=text;text=public_assistant_text(text,context)
            if text and text!=original.strip():obs.event('assistant.message.formatted',reason='public_text_and_links')
            delivered = False
            if (context and getattr(context, 'source', None) == 'media'
                    and not getattr(context, 'download_links_sent', False)
                    and not context.suppress_assistant and context.background_job is None):
                links=download_links(context.request,cid)
                if links:
                    text=text or '本次产物已保存。'
                    missing=[f'[{label}]({url})' for label,url in links if url.split('?',1)[0] not in text]
                    if missing:text+='\n\n'+' · '.join(missing)
                    delivered=True
            if not text:
                obs.event('assistant.message.suppressed',reason='redundant_or_transient')
                return
            payload = {"text": text}
            if delivered:
                payload['assets'] = delivery_assets(context.request, cid)
            public_kind = "assistant.message"
        else:
            public_kind, payload = "turn.progress", {"status": "working"}
        with db.tx() as cur:
            current=turns.assert_running(cur, cid, event_turn, conversation["lease"],with_source=True)
            if current is None:raise db.LeaseLost()
            if context:
                payload.update(root_turn_id=context.root_turn_id, root_queued_at=context.root_queued_at)
            db.event(cur, cid, public_kind, payload, event_turn,turn_source=current['source'])
        if kind == 'assistant/message' and context and delivered:
            context.download_links_sent=True
            obs.event('assistant.delivery.links',count=len(links))

    return notify


@contextmanager
def watch_stop(runtime, conversation, turn, inbox=None):
    stop = Event()
    cancelled = Event()
    lost = Event()
    cid, tid = conversation["id"], turn["id"]

    def state():
        with db.tx() as cur:
            return turns.control_state(cur,cid,tid)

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
                elif inbox is not None:
                    inbox.poll(row['next_seq'])
            except Exception as error:
                obs.event("turn.control.poll_failed", level=logging.WARNING, error_type=type(error).__name__, **exception_details(error))

    def check():
        if cancelled.is_set():
            raise Cancelled()
        if lost.is_set():
            raise db.LeaseLost()
        if inbox is not None:
            inbox.check()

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


def require_terminal_success(reason):
    if reason in ('success', 'end_turn', 'completed'):
        return
    if reason in (None, 'invalid_terminal_reason'):
        raise OperationError(Failure('director_terminal_invalid', '导演会话缺少有效的结束回执', 'execution',
                                     '请先核对原任务结果，不要重复提交付费任务', False, 'unknown'))
    raise OperationError(Failure('dsh_execution_failed', '导演未正常完成本轮', 'execution',
                                 '先核对已提交任务的状态，再决定后续处理', False, 'unknown'))


def context_failure(error):
    if isinstance(error, TimeoutError):
        return Failure('director_context_timeout', '导演恢复工作上下文超时', 'context_restore',
                       '请提供排查编号核对上下文读取耗时')
    if isinstance(error, FileNotFoundError):
        return Failure('director_context_missing', '导演恢复工作上下文时找不到已保存的文件', 'context_restore',
                       '请提供排查编号核对原会话文件')
    if isinstance(error, ValueError):
        return Failure('director_context_invalid', '已保存的导演上下文未通过格式、身份或大小校验', 'context_restore',
                       '请提供排查编号核对原会话记录')
    return from_exception(error, 'context_restore')


def stop_after_error(runtime):
    # close() still owns quarantine and final release of the native session.
    try:
        runtime.stop()
    except Exception as error:
        report('director.session.stop_failed', level=logging.WARNING, error_type=type(error).__name__,
               **exception_details(error))


def execution_error(error, inbox, cid, lease):
    # An append failure can interrupt an in-flight model call. Preserve the
    # causal receipt error even if the native stream ends before inbox.check().
    pending = inbox.error
    if isinstance(pending, OperationError) and pending.failure.code == 'director_append_unknown':
        error = pending
    failure = from_exception(error, 'execution')
    try:
        from shared import director_model_requests
        unresolved = director_model_requests.execution_failure(cid, lease)
    except Exception as diagnostic_error:
        from shared.errors import exception_site
        obs.event('director.model_failure_lookup_failed', error_type=type(diagnostic_error).__name__,
                  exception_site=exception_site(diagnostic_error), **exception_details(diagnostic_error))
        return failure
    if unresolved and failure.code == 'director_append_unknown':
        return Failure(failure.code, '追加消息的投递和本轮模型请求的结果均未确认', failure.phase,
                       '请核对原任务和消息，系统不会自动重复提交', False, 'unknown')
    return unresolved or failure


def _checkpoint(runtime, store, conversation, turn, tools):
    # The raw Agent receipt and model output may both contain private details.
    # Keep the previous trusted checkpoint; native close discards this session.
    if tools.private_continuation:
        obs.event('dsh.checkpoint.skipped', reason='private_generation_diagnostic')
        return None
    report_progress(conversation, turn, 'checkpoint')
    return runtime.checkpoint(conversation['session_id'], store)


def execute_turn(runtime, bridge, conversation, turn):
    cid, sid = conversation["id"], conversation["session_id"]
    phase = "initialization"
    inbox = Inbox(runtime, conversation, turn)
    with heartbeat("conversations", cid, conversation["lease"]), library_paths.pinned_task('turn',turn['id'],cid) as material_root:
        try:
            with watch_stop(runtime, conversation, turn, inbox) as check, tempfile.TemporaryDirectory(dir=runtime.directory) as temp:
                root = Path(temp) / cid
                root.mkdir()
                store = ObjectStore()
                with bridge.use(Tools(conversation, turn, root, store=store, check=check,library_root=material_root)) as tools:
                    inbox.tools = tools
                    if turn["source"] == "studio":
                        tools.studio_action(db.decode(turn["payload"]))
                        obs.event("turn.end", status=turns.finish(conversation, turn))
                        return
                    tools.request = db.decode(turn["payload"]) or {}
                    if turn['source'] == 'interaction' and (key := template_original.selected_original(tools.request)):
                        phase = 'material_access'
                        template_original.fulfill_selection(tools, key)
                        obs.event('turn.end', status=turns.finish(conversation, turn))
                        return
                    if turn['source'] == 'interaction' and tools.request.get('action') == 'edit':
                        phase = 'script_edit'
                        tools.interaction_edit(tools.request)
                        obs.event('turn.end', status=turns.finish(conversation, turn))
                        return
                    phase = "session_restore" if conversation["checkpoint"] else "initialization"
                    report_progress(conversation, turn, phase)
                    phase = 'context_restore'
                    tools.context_memory(turn['id'], deadline=time.monotonic()+configured('DSH_WORKING_MEMORY_REFRESH_SECONDS'))
                    phase = "session_restore" if conversation["checkpoint"] else "initialization"
                    session = runtime.session(sid, db.decode(conversation["checkpoint"]), store,
                                              should_yield=tools.should_yield, input_id=turn['id'],
                                              context_memory=tools.context_memory)
                    phase = "execution"
                    report_progress(conversation, turn, "working")
                    check()
                    with db.tx() as cur:
                        probe = ("(SELECT id FROM media_jobs FORCE INDEX(ix_media_conversation_active) "
                                 "WHERE conversation_id=%s AND is_deleted=0 AND status=%s AND kind='agent_edit' LIMIT 1)")
                        cur.execute(probe + " UNION ALL " + probe + " LIMIT 1", (cid,'queued',cid,'running'))
                        active = cur.fetchone()
                    from shared.task_contract import director_input
                    request = director_input(turns.input_text(turn, active["id"] if active else None))
                    obs.capture("dsh.rpc", "input", {"sessionId": sid, "contentBlocks": [{"type": "text", "text": request}]},
                                fields={"method": "session/prompt"})
                    obs.event("dsh.run.start", session_id=sid)
                    result = inbox.run(session, request, on_notification=adapt_events(conversation, turn, check,tools))
                    obs.event("dsh.run.end", finish_reason=result.finish_reason)
                    check()
                    require_terminal_success(result.finish_reason)
                    # Release only this native session; disposal drains its log.
                    runtime.stop()
                    check()
                    from shared import director_model_requests
                    unresolved = director_model_requests.execution_failure(cid, conversation['lease'])
                    if unresolved:
                        raise OperationError(unresolved)
                    phase = "checkpoint"
                    checkpoint = _checkpoint(runtime, store, conversation, turn, tools)
                    status = turns.finish(conversation, turn, checkpoint=checkpoint)
                    obs.event("turn.end", status=status, checkpoint_objects=len(checkpoint or {}) if status == "completed" else 0)
        except Cancelled:
            stop_after_error(runtime)
            obs.event("turn.end", status=turns.finish(conversation, turn))
        except db.LeaseLost:
            pass
        except Exception as error:
            stop_after_error(runtime)
            if phase in ('session_restore', 'checkpoint') and isinstance(error, OperationError):
                failure = error.failure
            elif phase == "session_restore":
                failure = Failure("native_session_unavailable", "会话检查点恢复失败", phase, "使用排查编号查看恢复日志")
            elif phase == "checkpoint":
                failure = Failure("checkpoint_failed", "会话检查点保存失败", phase, "使用排查编号查看存储日志")
            elif phase == 'context_restore':
                failure = context_failure(error)
            elif phase == 'execution':
                failure = execution_error(error, inbox, cid, conversation['lease'])
            else:
                failure = from_exception(error, phase)
            obs.capture("turn.failure", "output", {"type": type(error).__name__, "detail": str(error)})
            status = turns.finish(conversation, turn, failure={"code": failure.code, "text": failure.message,
                                                               "error": failure.public(turn["id"])})
            obs.event("turn.end", level=logging.WARNING, status=status, error_code=failure.code,
                      reason=failure.code, failed_count=int(status == 'failed'),
                      error_phase=failure.phase, retryable=failure.retryable,side_effect_state=failure.side_effect_state,
                      error_type=type(error).__name__, **exception_details(error))
        finally:
            runtime.close()
            obs.event("turn.cleanup.end")


def scratch_root():
    root = DATA / "dsh"
    if root.is_symlink():raise ValueError("Invalid DSH filesystem boundary")
    return root


def claim_available(runtime, active_count, capacity):
    if active_count >= capacity or not runtime.available():
        return None
    return turns.claim(priority_first=random.randrange(100) < configured('DSH_PRIORITY_PICK_PERCENT'))


def main():
    from shared import direct_channel, direct_runtime
    direct_channel.configure(direct_runtime.load_catalog())
    from shared.priority_schema import require_ready
    from shared.storage_budget import require_shared_object_store
    require_shared_object_store()
    require_ready()
    validate()
    logging.basicConfig(level=logging.INFO)
    setting("DEEPSEEK_API_KEY")
    setting("XIAOBAI_DSH_MODEL")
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
            next_interaction_expiry = 0.0
            try:
                while not stopping.is_set():
                    try:
                        phase = 'interaction_expiry'
                        if time.monotonic() >= next_interaction_expiry:
                            # Independent of Harness availability; two indexed
                            # records per second at most per identical worker.
                            next_interaction_expiry = time.monotonic() + 1.0
                            from shared.interactions import expire_one
                            expire_one('pending')
                            expire_one('refreshing')
                        reap(active,'director_execution')
                        phase = 'claim'
                        claim = claim_available(runtime, len(active), capacity)
                        if claim:
                            phase = 'dispatch'
                            active.add(executor.submit(execute, runtime.turn(claim[0]), bridge, *claim))
                            continue
                    except Exception as error:
                        report('director.scheduler_failed',level=logging.WARNING,error_phase=phase,
                               error_type=type(error).__name__,**exception_details(error))
                    wakeups.wait()
            finally:
                wakeups.close()
                executor.shutdown(wait=True)
                runtime.close()
                library_sync.close()


if __name__ == "__main__":main()
