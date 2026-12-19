"""One indexed cancellation check per DAG wave; never discard original attempts."""
import os

from . import db
from .runtime_config import OPTIONS
from .generation_dag import ready_wave


class WaveControl:
    def __init__(self, *, dry_run=False):
        self.job = None if dry_run else os.getenv('XIAOBAI_MEDIA_JOB_ID')
        self.lease = os.getenv('XIAOBAI_MEDIA_JOB_LEASE')
        self.original = None
        self.stopping = False

    def stop_new(self):
        """Drain original accepted siblings after a fatal result, without admitting more nodes."""
        self.stopping = True
        if not self.job:
            self.original = {}
        self.observe()

    def observe(self):
        if not self.job:
            return
        if self.original is None:
            with db.tx() as cur:
                cur.execute('SELECT cancel_requested FROM media_jobs WHERE id=%s AND lease=%s '
                            'AND lease_until>NOW(6) AND is_deleted=0', (self.job, self.lease))
                row = cur.fetchone()
                if row is None:
                    raise db.LeaseLost()
                if not self.stopping and not row['cancel_requested'] and not os.getenv('XIAOBAI_MEDIA_RECOVERY_ONLY'):
                    return
                # Cancellation is monotone for a job. Once observed, cache this
                # bounded original-identity set for all subsequent waves.
                maximum = 3 * OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2]
                cur.execute('SELECT request_key,media_kind,item_id,task_id,state,receipt FROM provider_attempts '
                            'WHERE job_id=%s AND is_deleted=0 ORDER BY request_key LIMIT %s',
                            (self.job, maximum + 1))
                rows = cur.fetchall()
                if len(rows) > maximum:
                    raise ValueError('原生成请求数量超过取消回收边界，保留原任务供核查')
                self.original = {}
                for row in rows:
                    row['receipt'] = db.decode(row['receipt']) or {}
                    self.original.setdefault((row['media_kind'], row['item_id']), []).append(row)

    def attempts(self, kind, identifier):
        return None if self.original is None else self.original.get((kind, identifier), [])

    def ready(self, indexed, remaining, completed, dependencies, limit, key, kind):
        self.observe()
        stopped = sorted(identifier for identifier in remaining
                         if self.original is not None and (kind, identifier) not in self.original)
        candidates = set(remaining) - set(stopped)
        # Accepted children are reconciled by original identity even if a parent
        # is no longer available. This never grants permission for new work.
        ready = ready_wave(indexed, candidates, completed,
                           lambda item: [] if self.original is not None and (kind, item[key]) in self.original
                           else dependencies(item), limit)
        return ready, [{key: identifier, 'status': 'halted', 'attempts': [],
                          'error': {'code': 'GENERATION_NOT_SUBMITTED',
                                    'message': '任务已停止接收新生成请求，此节点未提交'}} for identifier in stopped]
