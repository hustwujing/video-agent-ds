"""Durable, owner-scoped exports; bounded SQL, immutable source versions, lease fences."""
import hashlib
import json
import re

from . import db
from .runtime_config import allocation, value

PAGE = 64
LEASE_SECONDS = 60
SELECT_LIMIT = 500
FIELDS = ('id,job_key,owner_id,scope,selection,revision,upper_item_id,revocation_id,status,phase,'
          'cancel_requested,total,processed,byte_count,result_ref,error,lease,lease_until,'
          'deadline_at,ctime,completed_at')


class ExportError(ValueError):
    def __init__(self, message, code='export_invalid', status=422):
        super().__init__(message)
        self.code, self.status = code, status

    def public(self):
        return {'code': self.code, 'message': str(self), 'phase': 'material_export',
                'retryable': self.status in {429, 503}, 'side_effect_state': 'none'}


def selection(scope, ids):
    if scope not in {'all', 'selected'} or not isinstance(ids, list) or len(ids) > SELECT_LIMIT:
        raise ExportError('请选择导出范围，每次最多选择 500 份素材')
    if any(not isinstance(key, str) or not re.fullmatch('[a-f0-9]{32}', key) for key in ids):
        raise ExportError('素材标识无效，请刷新素材库后重新选择')
    if (scope == 'all' and ids) or (scope == 'selected' and not ids):
        raise ExportError('全库导出无需勾选素材；指定导出请至少选择一份素材')
    return sorted(set(ids))


def public(row, *, revoked_id=None, signer=None):
    result = {key: row[key] for key in ('scope', 'status', 'phase', 'total', 'processed', 'byte_count', 'revision')}
    result['id'] = row['job_key']
    result['created_at'] = row['ctime'].isoformat()+'Z' if row['ctime'] else None
    result['completed_at'] = row['completed_at'].isoformat()+'Z' if row['completed_at'] else None
    result['error'] = db.decode(row['error']) if row['error'] else None
    result['cancel_requested'] = bool(row.get('cancel_requested'))
    result['download_url'] = './api/library/exports/'+row['job_key']+'/download' if row['status'] == 'completed' else None
    result['download_expires_at'] = None
    ref = db.decode(row.get('result_ref')) if result['download_url'] and row.get('result_ref') else None
    if result['download_url'] and ref and ref.get('storage') == 'bos':
        if revoked_id is None:
            with db.tx() as cur:
                revoked_id = latest_revocation(cur)
        if revoked_id > row['revocation_id']:
            result['download_url'] = None
            result['download_error'] = '素材库存在新下架记录，请重新创建导出任务'
        else:
            from .material_export_delivery import signed_download
            result['download_url'],result['download_expires_at'] = signed_download(row['job_key'],ref,store=signer)
    return result


def latest_revocation(cur):
    cur.execute('SELECT id FROM material_revocations FORCE INDEX(idx_material_revocation_active) WHERE is_deleted=0 ORDER BY id DESC LIMIT 1')
    row=cur.fetchone()
    return row['id'] if row else 0


def guard(cur):
    cur.execute("SELECT id FROM material_export_control WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
    if not cur.fetchone():
        raise RuntimeError('Material export schema migration required')


def submit(uid, request_key, scope, ids):
    return public(submit_row(uid,request_key,scope,ids))


def submit_row(uid, request_key, scope, ids):
    keys = selection(scope, ids)
    if not value('MEDIA_WORKER_COUNT'):
        raise ExportError('导出服务尚未启用，请稍后重试', 'export_unavailable', 503)
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', request_key):
        raise ExportError('导出请求标识无效')
    fingerprint = hashlib.sha256(db.encode([scope, keys]).encode()).hexdigest()
    with db.tx() as cur:
        guard(cur)
        cur.execute('SELECT '+FIELDS+',request_hash,is_deleted FROM material_export_jobs WHERE owner_id=%s AND request_key=%s', (uid, request_key))
        old = cur.fetchone()
        if old:
            if old['is_deleted']:
                raise ExportError('该导出记录已归档，请创建新的导出请求', 'export_archived', 410)
            if old['request_hash'] != fingerprint:
                raise ExportError('同一导出请求不能更改范围，请重新创建任务', 'export_request_conflict', 409)
            return old
        cur.execute('SELECT owner_id FROM material_export_jobs FORCE INDEX(idx_export_active) WHERE active=1 ORDER BY id LIMIT %s',
                    (value('LIBRARY_EXPORT_QUEUE_LIMIT')+1,))
        active = cur.fetchall()
        if any(row['owner_id'] == uid for row in active):
            raise ExportError('你已有一个未完成的导出任务，请到任务中心查看或取消', 'export_owner_busy', 409)
        from .material_export_delivery import retained
        if len(active)+retained(cur) >= value('LIBRARY_EXPORT_QUEUE_LIMIT'):
            raise ExportError('导出任务较多，请稍后重试；你的选择会保留', 'export_queue_full', 429)
        # Release writers lock this same row before publishing items. Capture a
        # coherent revision/count/high-water, without reading the full library.
        cur.execute("SELECT current_revision,item_count FROM material_release_state WHERE scope_key='global' AND is_deleted=0 FOR SHARE")
        state = cur.fetchone()
        cur.execute('SELECT id FROM material_items FORCE INDEX(PRIMARY) ORDER BY id DESC LIMIT 1')
        last = cur.fetchone()
        selected = []
        if keys:
            cur.execute('SELECT id FROM material_items FORCE INDEX(uk_material_item_key) WHERE item_key IN ('+','.join(['%s']*len(keys))+') AND is_deleted=0', keys)
            selected = sorted(row['id'] for row in cur.fetchall())
            if len(selected) != len(keys):
                raise ExportError('部分所选素材已不可用，请刷新后重新选择', 'export_material_unavailable', 409)
        total = len(selected) if keys else state['item_count']
        if not total:
            raise ExportError('素材库为空，暂无可导出的素材', 'export_empty', 409)
        if total > value('LIBRARY_MAX_ITEMS'):
            raise ExportError('素材数量超过单次导出上限，请分批选择素材', 'export_too_large', 413)
        cur.execute('SELECT id FROM material_revocations ORDER BY id DESC LIMIT 1')
        revoked = cur.fetchone()
        key = db.ident()
        cur.execute('INSERT INTO material_export_jobs(job_key,owner_id,request_key,request_hash,scope,selection,revision,upper_item_id,revocation_id,total) '
                    'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    (key, uid, request_key, fingerprint, scope, db.encode(selected), state['current_revision'], last['id'] if last else 0,
                     revoked['id'] if revoked else 0, total))
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs WHERE job_key=%s', (key,))
        return cur.fetchone()


def get(uid, key):
    with db.tx() as cur:
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs WHERE owner_id=%s AND job_key=%s AND is_deleted=0', (uid, key))
        row = cur.fetchone()
    if not row:
        raise ExportError('导出任务不存在或无权访问', 'export_not_found', 404)
    return row


def listing(uid, after=0, size=20):
    size = max(1, min(size, 50))
    with db.tx() as cur:
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs FORCE INDEX(idx_export_owner) WHERE owner_id=%s AND is_deleted=0'+
                    (' AND id<%s' if after else '')+' ORDER BY id DESC LIMIT %s', (uid, *([after] if after else []), size+1))
        rows = cur.fetchall()
        revoked_id = latest_revocation(cur)
    from .objects import ObjectStore
    has_remote = any((db.decode(row['result_ref']) or {}).get('storage')=='bos' for row in rows[:size])
    signer = ObjectStore('bos') if has_remote else None
    return {'owner_id': uid, 'items': [public(row,revoked_id=revoked_id,signer=signer) for row in rows[:size]], 'has_more': len(rows)>size,
            'next_cursor': str(rows[size-1]['id']) if len(rows)>size else None,
            'poll_seconds': value('LIBRARY_EXPORT_POLL_SECONDS'), 'selection_limit': SELECT_LIMIT}


def cancel(uid, key):
    return public(cancel_row(uid,key))


def cancel_row(uid, key):
    with db.tx() as cur:
        # A queued cancellation frees capacity atomically. Running cancellation
        # retains its slot until the supervisor has killed and reaped its child.
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs WHERE owner_id=%s AND job_key=%s AND is_deleted=0 FOR UPDATE', (uid, key))
        row = cur.fetchone()
        if not row:
            raise ExportError('导出任务不存在或无权访问', 'export_not_found', 404)
        if row['status'] == 'queued':
            cur.execute("UPDATE material_export_jobs SET status='cancelled',phase='cancelled',cancel_requested=1,completed_at=NOW(6) WHERE id=%s", (row['id'],))
        elif row['status'] == 'running':
            cur.execute('UPDATE material_export_jobs SET cancel_requested=1 WHERE id=%s', (row['id'],))
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs WHERE id=%s', (row['id'],))
        return cur.fetchone()


def failure(code, message):
    return {'code': code, 'message': message, 'phase': 'material_export', 'retryable': False, 'side_effect_state': 'none'}


def claim():
    with db.tx() as cur:
        # An empty probe authorizes no writes. A hit still goes through the
        # original global lock and fresh READ COMMITTED lease/capacity checks.
        # Include expired executions even when no new exports are queued.
        cur.execute("(SELECT id FROM material_export_jobs FORCE INDEX(idx_export_queue) WHERE status='queued' AND is_deleted=0 ORDER BY id LIMIT 1) UNION ALL "
                    "(SELECT id FROM material_export_jobs FORCE INDEX(idx_export_lease) WHERE status='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1)")
        if not cur.fetchall():
            return None
        guard(cur)
        # Interrupted read-only exports are not silently resubmitted. Immutable
        # uploaded bytes may remain, but no late child can publish a download.
        cur.execute("SELECT id,job_key FROM material_export_jobs FORCE INDEX(idx_export_lease) WHERE status='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT %s", (PAGE,))
        stale_rows = cur.fetchall()
        stale = [row['id'] for row in stale_rows]
        if stale:
            cur.execute("UPDATE material_export_jobs SET status=IF(cancel_requested=1,'cancelled','failed'),phase=IF(cancel_requested=1,'cancelled','failed'),error=%s,completed_at=NOW(6),lease=NULL,lease_until=NULL WHERE id IN ("+
                        ','.join(['%s']*len(stale))+") AND status='running' AND lease_until<=NOW(6)",
                        (db.encode(failure('export_interrupted', '导出执行已中断，请重新创建任务；素材原件不受影响')), *stale))
        if stale:
            # One batch preserves bounded DB round trips for orphan cleanup.
            cur.execute("UPDATE material_export_transfers SET state=IF(local_ref IS NULL,'done','queued'),discard=1,next_at=NOW(6)+INTERVAL %s SECOND WHERE job_key IN ("+','.join(['%s']*len(stale_rows))+") AND state='packing'",
                        (value('LIBRARY_EXPORT_TIMEOUT_SECONDS')+LEASE_SECONDS,*(row['job_key'] for row in stale_rows)))
        cur.execute("SELECT id FROM material_export_jobs FORCE INDEX(idx_export_queue) WHERE status='running' AND is_deleted=0 ORDER BY id LIMIT %s", (allocation('CLUSTER_LIBRARY_EXPORT_SLOTS', 'MEDIA_WORKER_COUNT')*value('MEDIA_WORKER_COUNT')+1,))
        if len(cur.fetchall()) >= allocation('CLUSTER_LIBRARY_EXPORT_SLOTS', 'MEDIA_WORKER_COUNT')*value('MEDIA_WORKER_COUNT'):
            return None
        cur.execute('SELECT '+FIELDS+" FROM material_export_jobs FORCE INDEX(idx_export_queue) WHERE status='queued' AND is_deleted=0 ORDER BY id LIMIT 1 FOR UPDATE")
        row = cur.fetchone()
        if not row:
            return None
        from .material_export_delivery import reserve
        reserve(cur,row['job_key'])
        lease = db.ident()
        cur.execute("UPDATE material_export_jobs SET status='running',phase='packing',lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND,started_at=NOW(6),deadline_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s",
                    (lease, LEASE_SECONDS, value('LIBRARY_EXPORT_TIMEOUT_SECONDS'), row['id']))
        cur.execute('SELECT '+FIELDS+' FROM material_export_jobs WHERE id=%s', (row['id'],))
        return cur.fetchone()


def heartbeat(job):
    with db.tx() as cur:
        cur.execute("UPDATE material_export_jobs SET lease_until=NOW(6)+INTERVAL %s SECOND WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND cancel_requested=0 AND lease_until>NOW(6) AND deadline_at>NOW(6)",
                    (LEASE_SECONDS, job['id'], job['lease']))
        return bool(cur.rowcount)


def progress(job, processed, byte_count, phase='packing'):
    with db.tx() as cur:
        cur.execute("UPDATE material_export_jobs SET processed=%s,byte_count=%s,phase=%s WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND cancel_requested=0 AND lease_until>NOW(6) AND deadline_at>NOW(6)",
                    (processed, byte_count, phase, job['id'], job['lease']))
        # Identical values can report zero; verify authority instead of mistaking
        # a no-op progress write for a lost lease.
        cur.execute("SELECT id FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND cancel_requested=0 AND lease_until>NOW(6) AND deadline_at>NOW(6)", (job['id'], job['lease']))
        if not cur.fetchone():
            raise ExportError('导出已取消或执行租约失效', 'export_stopped', 409)


def finish(job, ref=None, error=None):
    with db.tx() as cur:
        guard(cur)
        cur.execute("SELECT job_key,cancel_requested,deadline_at>NOW(6) AS timely FROM material_export_jobs WHERE id=%s AND lease=%s AND status='running' AND is_deleted=0 AND lease_until>NOW(6) FOR UPDATE", (job['id'], job['lease']))
        row = cur.fetchone()
        if not row:
            return False
        if not row['timely'] and not error:
            error = failure('export_timeout', '导出超时，请缩小范围后重新创建任务')
        status = 'cancelled' if row['cancel_requested'] else 'failed' if error else 'completed'
        cur.execute('UPDATE material_export_jobs SET status=%s,phase=%s,result_ref=%s,error=%s,completed_at=NOW(6),lease=NULL,lease_until=NULL WHERE id=%s AND lease=%s',
                    (status, status, db.encode(ref) if status=='completed' else None, db.encode(error) if status=='failed' else None, job['id'], job['lease']))
        from .material_export_delivery import packed
        packed(cur,row['job_key'],status=='completed')
        return True


def check_revocations(cur, job, pairs=()):
    # Conservative global invalidation prevents a completed bundle from making
    # any newly revoked material accessible; ordinary soft deletion is unrelated.
    cur.execute('SELECT id FROM material_revocations FORCE INDEX(idx_material_revocation_active) WHERE id>%s AND is_deleted=0 ORDER BY id LIMIT 1', (job['revocation_id'],))
    if cur.fetchone():
        raise ExportError('素材库存在新下架记录，请重新创建导出任务', 'export_revoked', 409)
    if pairs:
        ids = [pair[0] for pair in pairs]
        cur.execute('SELECT item_id,item_version FROM material_revocations FORCE INDEX(idx_material_revocation_export) WHERE item_id IN ('+','.join(['%s']*len(ids))+') AND is_deleted=0 LIMIT %s', (*ids, value('LIBRARY_EXPORT_BATCH_SIZE')+1))
        wanted = set(pairs)
        revoked = cur.fetchall()
        if len(revoked)>value('LIBRARY_EXPORT_BATCH_SIZE') or any(row['item_version'] is None or (row['item_id'], row['item_version']) in wanted for row in revoked):
            raise ExportError('所选范围含已下架素材，请调整范围后重试', 'export_revoked', 409)


def source_page(job, after):
    """One configured page (default 64, max 128), indexed probes and version batch.

    UNION ALL batches one-row indexed probes; no cross-table JOIN, long SQL
    snapshot, per-item round trips, descriptor/file-list accumulation or OFFSET.
    """
    page_size = value('LIBRARY_EXPORT_BATCH_SIZE')
    with db.tx() as cur:
        selected = db.decode(job['selection'])
        if job['scope'] == 'selected':
            ids = [ident for ident in selected if ident>after][:page_size]
        else:
            cur.execute('SELECT id FROM material_items FORCE INDEX(PRIMARY) WHERE id>%s AND id<=%s ORDER BY id LIMIT %s', (after, job['upper_item_id'], page_size))
            ids = [row['id'] for row in cur.fetchall()]
        if not ids:
            return [], None
        probe = '(SELECT item_id,item_version,action FROM material_release_changes FORCE INDEX(idx_material_change_snapshot) WHERE item_id=%s AND is_deleted=0 AND revision<=%s ORDER BY revision DESC,change_seq DESC LIMIT 1)'
        cur.execute(' UNION ALL '.join([probe]*len(ids)), [part for ident in ids for part in (ident, job['revision'])])
        changes = cur.fetchall()
        pairs = [(row['item_id'], row['item_version']) for row in changes if row['action']=='upsert']
        if job['scope']=='selected' and len(pairs)!=len(ids):
            raise ExportError('素材历史版本不完整，请联系管理员核查', 'export_source_missing', 409)
        check_revocations(cur, job, pairs)
        if not pairs:
            return [], ids[-1]
        # Extract only bounded scalar fields and immutable object references.
        fields = "item_id,item_version,JSON_EXTRACT(descriptor,'$.package_ref') AS package_ref,JSON_UNQUOTE(JSON_EXTRACT(descriptor,'$.kind')) AS kind,JSON_UNQUOTE(JSON_EXTRACT(descriptor,'$.slug')) AS slug,JSON_UNQUOTE(JSON_EXTRACT(descriptor,'$.title')) AS title,JSON_UNQUOTE(JSON_EXTRACT(descriptor,'$.id')) AS item_key"
        cur.execute('SELECT '+fields+' FROM material_item_versions FORCE INDEX(uk_material_item_version) WHERE (item_id,item_version) IN ('+','.join(['(%s,%s)']*len(pairs))+') AND is_deleted=0', [part for pair in pairs for part in pair])
        versions = cur.fetchall()
        if len(versions)!=len(pairs):
            raise ExportError('素材历史版本缺失，导出未完成', 'export_source_missing', 409)
    return sorted(versions, key=lambda row: row['item_id']), ids[-1]


def archive_name(row):
    kind = re.sub(r'[^a-z0-9_-]', '_', row['kind'])[:24] or 'material'
    slug = re.sub(r'[^\w-]', '_', row['slug'], flags=re.UNICODE)[:80] or 'material'
    return f"{kind}/{slug}-{row['item_id']}-v{row['item_version']}.zip"


def download(uid, key):
    job = get(uid, key)
    if job['status'] != 'completed' or not job['result_ref']:
        raise ExportError('导出尚未完成，完成后即可下载', 'export_not_ready', 409)
    with db.tx() as cur:
        check_revocations(cur, job)
    return db.decode(job['result_ref'])


def require_ready():
    """Fail startup for incomplete migration or index/generated-column drift."""
    indexes = {
        'material_revocations': {'idx_material_revocation_active': ('is_deleted', 'id'),
                                 'idx_material_revocation_export': ('item_id', 'is_deleted', 'id', 'item_version')},
        'material_items': {'uk_material_item_key': ('item_key',)},
        'material_item_versions': {'uk_material_item_version': ('item_id', 'item_version')},
        'material_release_changes': {'idx_material_change_snapshot': ('item_id', 'is_deleted', 'revision', 'change_seq')},
        'material_export_control': {'uk_export_control': ('scope_key',)},
        'material_export_transfers': {
            'uk_export_transfer_job': ('job_key',),
            'idx_export_transfer_ready': ('ready','next_at','id'),
            'idx_export_transfer_retained': ('retained','id'),
            'idx_export_transfer_state': ('state','is_deleted','id'),
            'idx_export_transfer_lease': ('state','is_deleted','lease_until','id'),
        },
        'material_export_jobs': {
            'uk_export_job': ('job_key',), 'uk_export_request': ('owner_id', 'request_key'),
            'uk_export_active_owner': ('active_owner',), 'idx_export_owner': ('owner_id', 'is_deleted', 'id'),
            'idx_export_active': ('active', 'id'), 'idx_export_queue': ('status', 'is_deleted', 'id'),
            'idx_export_lease': ('status', 'is_deleted', 'lease_until', 'id'),
        },
    }
    with db.tx() as cur:
        for table, expected in indexes.items():
            cur.execute('SHOW INDEX FROM `'+table+'`')
            found = {}
            unique = {}
            for row in cur.fetchall():
                found.setdefault(row['Key_name'], []).append((row['Seq_in_index'], row['Column_name']))
                unique[row['Key_name']] = not row['Non_unique']
            for name, columns in expected.items():
                if tuple(column for _, column in sorted(found.get(name, []))) != columns or (name.startswith('uk_') and not unique[name]):
                    raise RuntimeError('Material export index migration required: '+name)
        cur.execute('SHOW COLUMNS FROM material_export_jobs')
        fields = {row['Field']: row for row in cur.fetchall()}
        if not set(FIELDS.split(',')) <= fields.keys():
            raise RuntimeError('Material export schema migration required')
        for column in ('active', 'active_owner'):
            if 'STORED GENERATED' not in fields[column]['Extra']:
                raise RuntimeError('Material export generated admission column missing')
        cur.execute("SELECT COLUMN_NAME,GENERATION_EXPRESSION FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='material_export_jobs' AND COLUMN_NAME IN ('active','active_owner')")
        expressions = {'active': "IF(is_deleted=0 AND status IN ('queued','running'),1,0)",
                       'active_owner': "IF(is_deleted=0 AND status IN ('queued','running'),owner_id,NULL)"}
        def normalized(expression):
            return re.sub(r'_utf8mb4|[\s`()\\]+', '', expression.lower())
        for column in cur.fetchall():
            if normalized(column['GENERATION_EXPRESSION']) != normalized(expressions[column['COLUMN_NAME']]):
                raise RuntimeError('Material export generated admission expression drift')
        from .material_export_delivery import FIELDS as transfer_fields
        cur.execute('SHOW COLUMNS FROM material_export_transfers')
        transfer_columns={row['Field']:row for row in cur.fetchall()}
        if not set(transfer_fields.split(',')) <= transfer_columns.keys():
            raise RuntimeError('Material export delivery schema migration required')
        cur.execute("SELECT COLUMN_NAME,GENERATION_EXPRESSION FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='material_export_transfers' AND COLUMN_NAME IN ('ready','retained')")
        expressions={'ready': "IF(is_deleted=0 AND state IN ('queued','retry'),1,0)",
                     'retained': "IF(is_deleted=0 AND state NOT IN ('packing','done'),1,0)"}
        rows=cur.fetchall()
        if len(rows)!=2:
            raise RuntimeError('Material export delivery generated column missing')
        for column in rows:
            name=column['COLUMN_NAME']
            if 'STORED GENERATED' not in transfer_columns[name]['Extra'] or normalized(column['GENERATION_EXPRESSION']) != normalized(expressions[name]):
                raise RuntimeError('Material export delivery expression drift')
        cur.execute("SELECT id FROM material_export_control WHERE scope_key='global' AND is_deleted=0")
        if not cur.fetchone():
            raise RuntimeError('Material export admission control missing')
