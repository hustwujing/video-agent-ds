"""Rate-limited persisted child progress; no model text and no extra polling."""
import logging
from time import monotonic

from . import db, storyboards, telemetry as obs
from .errors import Cancelled
from .runtime_config import value


class ReferenceProgress:
    """Coalesce finite CLI phases before SQL; original media ownership stays authoritative."""
    COMMANDS = frozenset({'reference-discover', 'image-search', 'reference-analyze', 'video-analysis-query'})
    STAGES = {
        'reference_search': 0, 'reference_fallback': 0, 'reference_url': 0,
        'reference_covers': 1, 'reference_images': 1, 'reference_crawl': 1, 'reference_media': 1,
        'reference_analyze': 2, 'reference_asr': 2, 'reference_decompose': 2,
    }
    PUBLIC = (
        ('reference_searching', '正在查找匹配的创作参考'),
        ('reference_collecting', '正在整理候选参考素材'),
        ('reference_analyzing', '正在理解参考内容并拆解拍法'),
    )

    def __init__(self, job, command):
        self.job = job
        self.enabled = bool(job) and command in self.COMMANDS
        self.last = -1

    def __call__(self, entry):
        if not self.enabled or not isinstance(entry, dict):
            return
        stage = entry.get('stage')
        rank = self.STAGES.get(stage) if isinstance(stage, str) else None
        if rank is None or rank <= self.last:
            return
        self.last = rank
        from . import media
        public_stage, message = self.PUBLIC[rank]
        try:
            media.progress(self.job, public_stage, message=message)
        except (db.LeaseLost, Cancelled):
            self.enabled = False
            raise
        except Exception as error:
            self.enabled = False
            obs.event('reference.progress_failed', level=logging.ERROR, job_id=self.job['id'],
                error_type=type(error).__name__, reason='progress_storage_failed', stage=public_stage,
                error_code='reference_progress_storage_failed', error_phase='progress',
                side_effect_state='unknown', retry_limit=0)
            raise


class Progress:
    def __init__(self, operation, request_id, *, role):
        if role not in {'storyboard', 'script_writer'}:
            raise ValueError('Unsupported child progress role')
        self.operation, self.request_id, self.role = operation, request_id, role
        self.table = 'storyboard_operations' if role == 'storyboard' else 'scriptwriter_operations'
        self.label = '分镜师' if role == 'storyboard' else '编剧'
        self.started = monotonic()
        self.last = None
        self.phase_started_at = None
        self.count = self.output_bytes = 0
        self.disabled = False

    def __call__(self, output_bytes):
        now = monotonic()
        if (self.disabled or self.count >= value('CHILD_PROGRESS_EVENT_LIMIT')
                or output_bytes <= self.output_bytes
                or self.last is not None and now - self.last < value('CHILD_PROGRESS_INTERVAL_MS') / 1000):
            return
        op = self.operation
        try:
            with db.tx() as cur:
                storyboards.fence(cur, op['conversation_id'], op['input_id'], op['lease'])
                cur.execute('SELECT state,lease_token,model_request_id,UNIX_TIMESTAMP(NOW(6))*1000 AS progress_at FROM ' + self.table +
                    ' WHERE task_id=%s AND revision=%s AND is_deleted=0', (op['task_id'], op['revision']))
                original = cur.fetchone()
                if (not original or original['state'] != 'started' or original['lease_token'] != op['lease']
                        or original['model_request_id'] != self.request_id):
                    raise db.LeaseLost()
                phase_started_at = self.phase_started_at or int(original['progress_at'])
                db.event(cur, op['conversation_id'], 'turn.progress', {
                    'status': 'working', 'stage': self.role + '_responding',
                    'message': self.label + '正在输出方案', 'child_task_id': op['task_id'],
                    'child_revision': op['revision'], 'output_bytes': output_bytes,
                    'phase_started_at': phase_started_at,
                    'elapsed_ms': round((now - self.started) * 1000)}, op['input_id'])
            self.phase_started_at = phase_started_at
            self.last, self.output_bytes = now, output_bytes
            self.count += 1
        except (db.LeaseLost, Cancelled):
            raise
        except Exception as error:
            # Derived progress may fail without discarding the original response.
            self.disabled = True
            obs.event('child.progress_failed', level=logging.ERROR, role=self.role,
                task_id=op['task_id'], revision=op['revision'], model_request_id=self.request_id,
                error_type=type(error).__name__, reason='progress_storage_failed',
                error_code='child_progress_storage_failed', error_phase='progress',
                side_effect_state='unknown', retry_limit=0, progress_count=self.count)
