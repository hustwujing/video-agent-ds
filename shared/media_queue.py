"""Durable two-level media scheduler projection; ``media_jobs`` remains authority."""

from .runtime_config import value

CATEGORIES = ('image_generation', 'generation', 'editing', 'discovery')
DISCOVERY_KINDS = frozenset({'image_search', 'reference_discover'})


def category(kind, generation_domain='video'):
    if kind in DISCOVERY_KINDS:
        return 'discovery'
    if kind == 'run_generation' and generation_domain == 'image':
        return 'image_generation'
    if kind == 'run_generation' and generation_domain != 'video':
        raise ValueError('Invalid generation domain')
    return 'generation' if kind == 'run_generation' else 'editing'


def resource(kind):
    return 'sandbox' if kind in {'agent_edit', 'edit_script'} else None


def _lock_owner(cur, category_, owner_id, *, ensure=False):
    if ensure:
        # Offline rebuilds archive only keys without queued/running authority.
        # Restore those empty keys before enqueueing, retaining live counts and
        # the owner-usage -> category lock order. Evaluate is_deleted last.
        cur.execute('INSERT INTO media_owner_usage(owner_id) VALUES(%s) '
                    'ON DUPLICATE KEY UPDATE running_count=IF(is_deleted=1,0,running_count),is_deleted=0',
                    (owner_id,))
        cur.execute('INSERT INTO media_owner_queue(category,owner_id) VALUES(%s,%s) '
                    'ON DUPLICATE KEY UPDATE ready_count=IF(is_deleted=1,0,ready_count),'
                    'admission_ready_count=IF(is_deleted=1,0,admission_ready_count),'
                    'continuation_ready_count=IF(is_deleted=1,0,continuation_ready_count),'
                    'running_count=IF(is_deleted=1,0,running_count),'
                    'eligible_admission=IF(is_deleted=1,0,eligible_admission),'
                    'eligible_continuation=IF(is_deleted=1,0,eligible_continuation),'
                    'admission_head_job_id=IF(is_deleted=1,NULL,admission_head_job_id),'
                    'admission_head_next_at=IF(is_deleted=1,NULL,admission_head_next_at),'
                    'continuation_head_job_id=IF(is_deleted=1,NULL,continuation_head_job_id),'
                    'continuation_head_next_at=IF(is_deleted=1,NULL,continuation_head_next_at),is_deleted=0',
                    (category_,owner_id))
    cur.execute('SELECT * FROM media_owner_usage WHERE owner_id=%s AND is_deleted=0 FOR UPDATE',(owner_id,));usage=cur.fetchone()
    if usage is None:raise RuntimeError('Missing media owner usage projection')
    cur.execute('SELECT * FROM media_owner_queue FORCE INDEX(idx_media_owner_lock) WHERE owner_id=%s AND is_deleted=0 ORDER BY id LIMIT %s FOR UPDATE',(owner_id,len(CATEGORIES)+1))
    rows=cur.fetchall()
    if len(rows) > len(CATEGORIES) or any(row['category'] not in CATEGORIES for row in rows):
        raise RuntimeError('Invalid media owner categories; offline reconciliation required')
    owner=next((row for row in rows if row['category']==category_),None)
    if owner is None:raise RuntimeError('Missing media owner category projection')
    return owner,usage


def _refresh_owner(cur, category_, owner_id, global_running, *phases):
    limit = value('MEDIA_OWNER_CONCURRENCY')
    for phase_class in phases:
        cur.execute('SELECT job_id,next_at FROM media_job_queue FORCE INDEX(idx_media_job_owner) '
                    "WHERE owner_id=%s AND category=%s AND phase_class=%s AND state='ready' AND is_deleted=0 "
                    'ORDER BY next_at,id LIMIT 1',(owner_id,category_,phase_class));head=cur.fetchone() or {}
        prefix='admission' if phase_class=='admission' else 'continuation'
        cur.execute(f'UPDATE media_owner_queue SET {prefix}_head_job_id=%s,{prefix}_head_next_at=%s,mtime=NOW(6) '
                    'WHERE category=%s AND owner_id=%s AND is_deleted=0',(head.get('job_id'),head.get('next_at'),category_,owner_id))
    cur.execute('UPDATE media_owner_queue SET eligible_admission=(admission_ready_count>0 AND %s),eligible_continuation=(continuation_ready_count>0),mtime=NOW(6) '
                'WHERE owner_id=%s AND is_deleted=0',
                (global_running<limit,owner_id))


def enqueue(cur, job):
    if job['status'] not in {'queued','running'}:
        if job.get('phase')=='cleanup' and resource(job['kind']):
            cur.execute('UPDATE media_resource_usage SET active_count=active_count+1 WHERE resource=%s AND is_deleted=0',(resource(job['kind']),))
        return
    category_ = category(job['kind'], job['generation_domain']); phase_class = 'admission' if job['status'] == 'queued' else 'continuation'
    owner,usage_owner = _lock_owner(cur,category_,job['owner_id'],ensure=True)
    cur.execute('INSERT INTO media_job_queue(job_id,category,owner_id,state,phase_class,resource,next_at,deadline) '
                'VALUES(%s,%s,%s,\'ready\',%s,%s,%s,%s)',
                (job['id'], category_, job['owner_id'], phase_class, resource(job['kind']), job['next_at'], job.get('queue_deadline')))
    running=job['status']=='running'
    cur.execute('UPDATE media_owner_queue SET ready_count=ready_count+1,'
                'admission_ready_count=admission_ready_count+%s,continuation_ready_count=continuation_ready_count+%s,running_count=running_count+%s WHERE id=%s',
                (phase_class == 'admission', phase_class == 'continuation',running, owner['id']))
    if running:
        cur.execute('UPDATE media_owner_usage SET running_count=running_count+1 WHERE id=%s', (usage_owner['id'],))
        cur.execute('UPDATE media_queue_usage SET running_count=running_count+1 WHERE category=%s AND is_deleted=0',(category_,))
        if resource(job['kind']):cur.execute('UPDATE media_resource_usage SET active_count=active_count+1 WHERE resource=%s AND is_deleted=0',(resource(job['kind']),))
    _refresh_owner(cur, category_,job['owner_id'], usage_owner['running_count'] + int(running),phase_class)


def _owner_candidates(cur, category_, phase_class):
    limit=value('MEDIA_CLAIM_SCAN_LIMIT')
    if phase_class == 'admission':
        cur.execute('SELECT admission_head_job_id AS job_id FROM media_owner_queue FORCE INDEX(idx_media_owner_admission) '
                    'WHERE category=%s AND eligible_admission=1 AND admission_head_next_at<=NOW(6) AND is_deleted=0 '
                    'ORDER BY admission_head_next_at,last_started,id LIMIT %s', (category_,limit))
    elif phase_class == 'continuation':
        cur.execute('SELECT continuation_head_job_id AS job_id FROM media_owner_queue FORCE INDEX(idx_media_owner_continuation) '
                    'WHERE category=%s AND eligible_continuation=1 AND continuation_head_next_at<=NOW(6) AND is_deleted=0 '
                    'ORDER BY continuation_head_next_at,last_started,id LIMIT %s', (category_,limit))
    else:
        raise ValueError('Invalid media phase class')
    return [row['job_id'] for row in cur.fetchall() if row['job_id']]


def poll(cur, role, admission):
    # Non-covering owner_id preserves range plans with retained MVCC history.
    # Fixed category/phase branches, at most two recovery + eight owner probes.
    # No lock or write is authorized by these markers; claims re-read authority.
    probes=["(SELECT 'lease' AS reason,owner_id FROM media_job_queue FORCE INDEX(idx_media_job_lease) "
            "WHERE state='leased' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1)",
            "(SELECT 'deadline' AS reason,owner_id FROM media_job_queue FORCE INDEX(idx_media_job_deadline) "
            "WHERE state='ready' AND is_deleted=0 AND deadline<=NOW(6) ORDER BY deadline,id LIMIT 1)"]
    args=[]
    categories=(role,) if role in CATEGORIES else CATEGORIES
    phases=('admission',) if admission is True else ('continuation',) if admission is False else ('continuation','admission')
    for category_ in categories:
        for phase in phases:
            probes.append("(SELECT 'ready' AS reason,owner_id FROM media_owner_queue FORCE INDEX(idx_media_owner_"+phase+") "
                          'WHERE category=%s AND eligible_'+phase+'=1 AND '+phase+'_head_next_at<=NOW(6) AND is_deleted=0 '
                          'ORDER BY '+phase+'_head_next_at,last_started,id LIMIT 1)')
            args.append(category_)
    cur.execute(' UNION ALL '.join(probes),args)
    return {row['reason'] for row in cur.fetchall()}


def candidate(cur, role, admission):
    categories = (role,) if role in CATEGORIES else CATEGORIES
    phases = ('admission',) if admission is True else ('continuation',) if admission is False else ('continuation', 'admission')
    result=[]
    for category_ in categories:
        for phase_class in phases:
            for job_id in _owner_candidates(cur,category_,phase_class):
                if job_id not in result:result.append(job_id)
                if len(result)>=value('MEDIA_CLAIM_SCAN_LIMIT'):return result
    return result


def expired(cur, role):
    categories = (role,) if role in CATEGORIES else CATEGORIES
    result=[]
    for category_ in categories:
        cur.execute('SELECT job_id FROM media_job_queue FORCE INDEX(idx_media_job_deadline) '
                    'WHERE state=\'ready\' AND is_deleted=0 AND category=%s AND phase_class=\'admission\' '
                    'AND deadline IS NOT NULL AND deadline<=NOW(6) ORDER BY deadline,id LIMIT %s',
                    (category_,value('MEDIA_CLAIM_SCAN_LIMIT')))
        result.extend(row['job_id'] for row in cur.fetchall())
        if len(result)>=value('MEDIA_CLAIM_SCAN_LIMIT'):break
    return result[:value('MEDIA_CLAIM_SCAN_LIMIT')]


def recover_expired(cur):
    cur.execute('SELECT job_id FROM media_job_queue FORCE INDEX(idx_media_job_lease) '
                'WHERE state=\'leased\' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1')
    found = cur.fetchone()
    if not found:return False
    cur.execute('SELECT id,category,owner_id,phase_class FROM media_job_queue WHERE job_id=%s AND state=\'leased\' '
                'AND is_deleted=0 AND lease_until<=NOW(6)', (found['job_id'],));candidate=cur.fetchone()
    if not candidate:return False
    owner,usage_owner = _lock_owner(cur,candidate['category'],candidate['owner_id'])
    cur.execute('SELECT id,category,owner_id,phase_class FROM media_job_queue WHERE id=%s AND state=\'leased\' '
                'AND is_deleted=0 AND lease_until<=NOW(6) FOR UPDATE',(candidate['id'],));queue=cur.fetchone()
    if not queue:return False
    cur.execute("UPDATE media_job_queue SET state='ready',phase_class='continuation',lease_token=NULL,lease_until=NULL WHERE id=%s", (queue['id'],))
    cur.execute('UPDATE media_owner_queue SET ready_count=ready_count+1,continuation_ready_count=continuation_ready_count+1 WHERE id=%s',(owner['id'],))
    _refresh_owner(cur, queue['category'],queue['owner_id'], usage_owner['running_count'],'continuation');return True


def start(cur, job, lease, lease_until):
    category_ = category(job['kind'], job['generation_domain']); expected_phase = 'admission' if job['status'] == 'queued' else 'continuation'
    owner,usage_owner = _lock_owner(cur,category_,job['owner_id'])
    cur.execute('SELECT * FROM media_job_queue WHERE job_id=%s AND state=\'ready\' AND phase_class=%s '
                'AND is_deleted=0 AND next_at<=NOW(6) FOR UPDATE', (job['id'], expected_phase))
    queue = cur.fetchone()
    if not queue:return False
    if expected_phase == 'admission' and usage_owner['running_count'] >= value('MEDIA_OWNER_CONCURRENCY'):
        cur.execute('UPDATE media_job_queue SET next_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s',
                    (value('MEDIA_RETRY_SECONDS'), queue['id']))
        return False
    cur.execute('SELECT * FROM media_queue_usage WHERE category=%s AND is_deleted=0 FOR UPDATE', (category_,));usage=cur.fetchone()
    if usage is None:
        raise RuntimeError('Missing media category usage projection')
    execution_limits = {
        'discovery': 'CLUSTER_DISCOVERY_CONCURRENCY',
        'image_generation': 'CLUSTER_IMAGE_GENERATION_CONCURRENCY',
        'generation': 'CLUSTER_GENERATION_CONCURRENCY',
    }
    if (expected_phase == 'admission' and category_ in execution_limits
            and usage['running_count'] >= value(execution_limits[category_])):
        return False
    resource_name = queue['resource']
    resource_row = None
    if expected_phase == 'admission' and resource_name:
        cur.execute('SELECT * FROM media_resource_usage WHERE resource=%s AND is_deleted=0 FOR UPDATE', (resource_name,));resource_row=cur.fetchone()
        if not resource_row or resource_row['active_count'] >= value('SANDBOX_CAPACITY'):return False
    cur.execute('UPDATE media_job_queue SET state=\'leased\',lease_token=%s,lease_until=%s WHERE id=%s', (lease, lease_until, queue['id']))
    if not cur.execute('UPDATE media_owner_queue SET ready_count=ready_count-1,admission_ready_count=admission_ready_count-%s,'
                'continuation_ready_count=continuation_ready_count-%s,running_count=running_count+%s,last_started=NOW(6) WHERE id=%s',
                (expected_phase == 'admission', expected_phase == 'continuation', expected_phase == 'admission', owner['id'])):
        raise RuntimeError('Media owner ready projection underflow')
    if expected_phase == 'admission':
        cur.execute('UPDATE media_owner_usage SET running_count=running_count+1 WHERE id=%s', (usage_owner['id'],))
        cur.execute('UPDATE media_queue_usage SET running_count=running_count+1 WHERE id=%s', (usage['id'],))
        if resource_row:cur.execute('UPDATE media_resource_usage SET active_count=active_count+1 WHERE id=%s', (resource_row['id'],))
    _refresh_owner(cur, category_,job['owner_id'], usage_owner['running_count'] + int(expected_phase == 'admission'),expected_phase)
    return True


def pause(cur, job, next_at, phase):
    category_ = category(job['kind'], job['generation_domain']); owner,usage_owner = _lock_owner(cur,category_,job['owner_id'])
    cur.execute('SELECT id,state FROM media_job_queue WHERE job_id=%s AND is_deleted=0 FOR UPDATE', (job['id'],));queue=cur.fetchone()
    if not queue or queue['state'] != 'leased':return False
    cur.execute("UPDATE media_job_queue SET state='ready',phase_class='continuation',next_at=%s,lease_token=NULL,lease_until=NULL WHERE id=%s",
                (next_at, queue['id']))
    cur.execute('UPDATE media_owner_queue SET ready_count=ready_count+1,continuation_ready_count=continuation_ready_count+1 WHERE id=%s', (owner['id'],))
    _refresh_owner(cur, category_,job['owner_id'], usage_owner['running_count'],'continuation');return True


def finish(cur, job, *, cleanup=False):
    category_ = category(job['kind'], job['generation_domain']); owner,usage_owner = _lock_owner(cur,category_,job['owner_id'])
    cur.execute('SELECT id,state,phase_class,resource FROM media_job_queue WHERE job_id=%s AND is_deleted=0 FOR UPDATE', (job['id'],));queue=cur.fetchone()
    if not queue:return
    cur.execute('SELECT * FROM media_queue_usage WHERE category=%s AND is_deleted=0 FOR UPDATE', (category_,));usage=cur.fetchone()
    cur.execute("UPDATE media_job_queue SET state='done',is_deleted=1,lease_token=NULL,lease_until=NULL WHERE id=%s", (queue['id'],))
    if queue['state']=='ready':
        if not cur.execute('UPDATE media_owner_queue SET ready_count=ready_count-1,admission_ready_count=admission_ready_count-%s,'
                           'continuation_ready_count=continuation_ready_count-%s WHERE id=%s AND ready_count>0',
                           (queue['phase_class']=='admission',queue['phase_class']=='continuation',owner['id'])):
            raise RuntimeError('Media owner ready projection underflow')
    if not cur.execute('UPDATE media_owner_queue SET running_count=running_count-1 WHERE id=%s AND running_count>0', (owner['id'],)):
        raise RuntimeError('Media owner running projection underflow')
    if not cur.execute('UPDATE media_owner_usage SET running_count=running_count-1 WHERE id=%s AND running_count>0', (usage_owner['id'],)):
        raise RuntimeError('Media global owner projection underflow')
    _refresh_owner(cur, category_,job['owner_id'], usage_owner['running_count'] - 1,*([queue['phase_class']] if queue['state']=='ready' else []))
    if not cur.execute('UPDATE media_queue_usage SET running_count=running_count-1 WHERE id=%s AND running_count>0', (usage['id'],)):
        raise RuntimeError('Media global running projection underflow')
    if queue['resource'] and not cleanup:
        if not cur.execute('UPDATE media_resource_usage SET active_count=active_count-1 WHERE resource=%s AND active_count>0 AND is_deleted=0', (queue['resource'],)):
            raise RuntimeError('Media resource projection underflow')


def cancel_queued(cur, job):
    category_ = category(job['kind'], job['generation_domain']);owner,usage_owner=_lock_owner(cur,category_,job['owner_id'])
    cur.execute("SELECT id,phase_class,state FROM media_job_queue WHERE job_id=%s AND is_deleted=0 FOR UPDATE",(job['id'],));queue=cur.fetchone()
    if not queue:return
    if queue['state']=='ready':
        if not cur.execute('UPDATE media_owner_queue SET ready_count=ready_count-1,admission_ready_count=admission_ready_count-%s,'
                    'continuation_ready_count=continuation_ready_count-%s WHERE id=%s',
                    (queue['phase_class']=='admission',queue['phase_class']=='continuation',owner['id'])):
            raise RuntimeError('Media owner ready projection underflow')
    cur.execute("UPDATE media_job_queue SET state='done',is_deleted=1,lease_token=NULL,lease_until=NULL WHERE id=%s",(queue['id'],))
    _refresh_owner(cur, category_,job['owner_id'], usage_owner['running_count'],*([queue['phase_class']] if queue['state']=='ready' else []))


def cleanup_done(cur, job):
    resource_name=resource(job['kind'])
    if resource_name:
        if not cur.execute('UPDATE media_resource_usage SET active_count=active_count-1 WHERE resource=%s AND active_count>0 AND is_deleted=0',(resource_name,)):
            raise RuntimeError('Media resource projection underflow')
