"""Forward admitted user messages to the one lease-owned native session."""
from shared.error_diagnostics import exception_details
from types import SimpleNamespace
from deepseek_harness.api import _is_inbox_receipt

from shared import director_diagnostics, director_inbox, telemetry as obs, turns
from shared.errors import Failure, OperationError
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

    def append_unknown(self, child, error=None):
        failure = Failure('director_append_unknown', '追加消息的投递结果尚未确认',
                          'reconciliation', '请先核对当前任务结果，不要重复提交付费任务', False, 'unknown')
        details = {} if error is None else dict(error_type=type(error).__name__, **exception_details(error))
        obs.event('director.append.unknown', conversation_id=self.conversation['id'], turn_id=child['id'],
                  origin_turn_id=self.turn['id'], error_code=failure.code, error_phase=failure.phase,
                  reason='append_transport_failed' if error is not None else 'invalid_append_receipt',
                  side_effect_state=failure.side_effect_state, retryable=False, retry_limit=0, **details)
        raise OperationError(failure) from error

    def drain(self):
        with self.runtime.inbox_lock:
            if self.closed:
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
                except Exception as error:
                    self.append_unknown(child, error)
                if not isinstance(reply, dict):
                    self.append_unknown(child)
                if reply.get('status') == 'closed':
                    director_inbox.reject_closed(self.conversation, self.turn, child)
                    return
                if reply.get('status') != 'accepted' or reply.get('messageId') != child['id']:
                    self.append_unknown(child)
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
