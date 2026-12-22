"""Forward admitted user messages to the one lease-owned native session."""
from shared.error_diagnostics import exception_details, report
from types import SimpleNamespace
from deepseek_harness.api import _is_inbox_receipt

from shared import director_diagnostics, director_inbox, telemetry as obs, turns
from notification_spool import SpoolOverflow
from shared import db
from shared.errors import Cancelled, Failure, OperationError
from shared.runtime_config import value
from shared.task_contract import director_input


class Inbox:
    def __init__(self, runtime, conversation, turn):
        self.runtime, self.conversation, self.turn = runtime, conversation, turn
        self.tools = None
        self.started = False
        self.closed = False
        self.cursor = None
        self.error = None

    def check(self):
        if self.error:
            raise self.error

    def transport(self, call, *args, **kwargs):
        try:
            return call(*args, **kwargs)
        except (OperationError, Cancelled, db.LeaseLost):
            raise
        except SpoolOverflow as error:
            raise OperationError(Failure('director_notification_buffer_failed', '导演会话事件缓冲失败，本轮结果尚未确认',
                'reconciliation', '请先核对原任务状态，不要重复提交付费任务', False, 'unknown')) from error
        except Exception as error:
            raise OperationError(Failure('director_session_interrupted', '导演会话连接中断，处理结果尚未确认',
                'reconciliation', '请先查看已提交任务的状态，不要重复提交付费任务', False, 'unknown')) from error

    def poll(self, cursor):
        if not self.started or self.closed or cursor == self.cursor or self.error:
            return
        try:
            self.drain()
            self.cursor = cursor
        except Exception as error:
            self.error = error
            self.runtime.interrupt()

    def append_unknown(self, child, reason, error=None):
        failure = Failure('director_append_unknown', '追加消息的投递结果尚未确认',
                          'reconciliation', '请先核对当前任务结果，不要重复提交付费任务', False, 'unknown')
        details = {} if error is None else dict(error_type=type(error).__name__, **exception_details(error))
        report('director.append.unknown', conversation_id=self.conversation['id'], turn_id=child['id'],
                  origin_turn_id=self.turn['id'], error_code=failure.code, error_phase=failure.phase,
                  reason=reason,
                  side_effect_state=failure.side_effect_state, retryable=False, retry_limit=0, **details)
        raise OperationError(failure) from error

    def drain(self):
        with self.runtime.inbox_lock:
            # Preserve queued user and interaction inputs for the next clean
            # native session. Do not reserve a message that we cannot append.
            if self.closed or getattr(self.tools, 'private_continuation', False):
                return
            self.check()
            for _ in range(value('QUEUE_OWNER_LIMIT')):
                child = director_inbox.reserve(self.conversation, self.turn)
                if child is None:
                    return
                if child['expired']:
                    continue
                self.tools.add_input(child)
                request = director_input(turns.input_text(child))
                try:
                    reply = self.runtime.append(child['id'], request)
                except (Cancelled, db.LeaseLost):
                    raise
                except Exception as error:
                    self.append_unknown(child, 'append_transport_failed', error)
                if not isinstance(reply, dict):
                    self.append_unknown(child, 'invalid_append_receipt')
                if 'messageId' in reply and reply['messageId'] != child['id']:
                    self.append_unknown(child, 'append_identity_mismatch')
                if reply.get('status') == 'closed':
                    director_inbox.reject_closed(self.conversation, self.turn, child)
                    return
                if reply.get('status') != 'accepted':
                    self.append_unknown(child, 'append_status_invalid')
                if 'messageId' not in reply:
                    self.append_unknown(child, 'append_identity_missing')
                director_inbox.acknowledge(self.conversation, self.turn, child)
                obs.event('director.append.accepted', conversation_id=self.conversation['id'],
                          turn_id=child['id'], origin_turn_id=self.turn['id'], queue_wait_ms=child['queue_wait_ms'])

    def run(self, session, request, *, on_notification):
        """Keep consuming events until native idle and append admission seal agree."""
        client = self.runtime.harness.client
        reason = None
        with client.subscribe_session_notifications(session.id) as subscription:
            message_id = self.transport(client.session_prompt, session.id, [{'type': 'text', 'text': request}],
                                        notification_subscription=subscription)
            self.started = True
            received = False
            while True:
                notification = self.transport(subscription.next)
                self.check()
                if not received:
                    if not _is_inbox_receipt(notification, session.id, message_id):
                        continue
                    received = True
                on_notification(notification)
                if notification.method == 'session.event':
                    item = notification.payload.get('event', {})
                    if item.get('type') == 'turn/end':
                        data = item.get('data', {})
                        native_reason = data.get('reason', {})
                        current = native_reason.get('kind') if isinstance(native_reason, dict) else None
                        if not isinstance(current, str) or not current:
                            current = 'invalid_terminal_reason'
                        if current not in {'success', 'end_turn', 'completed', 'cancelled', 'canceled'}:
                            director_diagnostics.record(native_reason, input_id=data.get('inputTurnId', self.turn['id']))
                        if reason is None or reason in {'success', 'end_turn', 'completed'}:
                            reason = current
                if notification.method == 'session.status' and notification.payload.get('status') == 'idle':
                    with self.runtime.inbox_lock:
                        self.drain()
                        if self.runtime.seal():
                            self.closed = True
                            break
        return SimpleNamespace(finish_reason=reason)
