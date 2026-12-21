"""Read-only consistent-snapshot audit of denormalized runtime state.

No repair or user/task replay. Requires stopped writers and a live maintenance
barrier. Full integrity aggregates are an explicit offline-only exception;
row walks are bounded and pause with no database connection held.
"""
import argparse
from itertools import islice
from scripts.maintenance_spool import spool
from collections import Counter
from contextlib import contextmanager
import time
from datetime import timedelta
import json

from shared import db, media_queue, maintenance
from shared.runtime_config import value


@contextmanager
def offline_reader():
    maintenance.require_offline()
    class Reader:
        def execute(self,sql,args=None):
            maintenance.require_offline()
            with db.tx() as cur:
                cur.execute(sql,args);self.rows=cur.fetchall()
        def fetchall(self):return self.rows
        def fetchone(self):return self.rows[0] if self.rows else None
    yield Reader()


def pages(cur,table,fields,where='1=1',args=(),*,key='id',size=500):
    allowed={'turns','media_jobs','director_conversation_queue','director_owner_queue',
             'material_task_refs','conversation_material_refs','material_version_usage',
             'material_search_documents','material_item_versions','material_items','conversations','queue_admission_usage'}
    if table not in allowed or key not in {'id','sequence_id'}:raise ValueError('Invalid audit table')
    maintenance.require_offline()
    after='' if table in {'media_jobs','conversations'} else 0
    while True:
        cur.execute(f'SELECT {fields} FROM {table} WHERE {key}>%s AND ({where}) ORDER BY {key} LIMIT %s',
                    (after,*args,size))
        rows=cur.fetchall()
        if not rows:return
        yield from rows
        after=rows[-1][key]
        maintenance.require_offline()
        time.sleep(0.1)  # Reader releases its SQL connection before yielding rows.


def batches(rows):
    it = iter(rows)
    while batch := list(islice(it, 500)):
        yield batch


def audit():
    maintenance.require_offline()
    with spool() as table:
        return _audit(table)


def _audit(table):
    issues=[];counts={};severities=Counter();sample_limit=100
    def issue(kind,*,severity='error',**detail):
        severities[severity]+=1
        counts[kind]=counts.get(kind,0)+1
        if sum(x['kind']==kind for x in issues)<sample_limit:issues.append({'kind':kind,'severity':severity,**detail})
    from scripts.migrate_media_buckets import audit as audit_media
    with db.tx() as quota_cursor:
        audit_media(quota_cursor)
    with offline_reader() as cur:
        cur.execute('SELECT NOW(6) AS observed_at');now=cur.fetchone()['observed_at']
        heads=table('heads');high_conversations=table('high');admission_counts=table('admission')
        for turn in pages(cur,'turns','sequence_id,id,conversation_id,owner_id,admission_bucket,source,status,created_at,queue_class',"is_deleted=0 AND status IN ('queued','running')",key='sequence_id'):
            heads.setdefault(turn['conversation_id'],turn)
            if turn['queue_class']==1:high_conversations[turn['conversation_id']]=True
            if turn['source'] in {'user','studio','copy','approval','interaction'}:
                for key in (('dialogue',turn['admission_bucket']),('dialogue',turn['owner_id'])):
                    admission_counts[key]=admission_counts.get(key,0)+1
        conversations=table('conversations')
        for batch in batches(heads):
            marks=','.join(['%s']*len(batch))
            cur.execute('SELECT id,owner_id,lease,lease_until,director_turn_id FROM conversations WHERE is_deleted=0 AND id IN ('+marks+')',batch)
            conversations.update({r['id']:r for r in cur.fetchall()})
        queues=table('queues')
        from shared.quota_buckets import DIRECTOR
        occupied=dict.fromkeys(DIRECTOR,0)
        for r in pages(cur,'director_conversation_queue','id,conversation_id,owner_id,head_turn_id,state,run_bucket,lease_token,lease_until,deadline,is_priority', 'is_deleted=0'):
            queues[r['conversation_id']]=r
        ready=table('ready');running=table('running');priority_ready=table('priority')
        for cid,queue in queues.items():
            counter = running if queue['state']=='running' else ready
            uid = queue['owner_id']
            counter[uid] = counter.get(uid,0)+1
            high=cid in high_conversations
            if bool(queue['is_priority'])!=high:issue('conversation_priority_mismatch',conversation_id=cid)
            if queue['state']=='ready' and high:priority_ready[uid]=priority_ready.get(uid,0)+1
            turn=heads.get(cid);conversation=conversations.get(cid)
            if not turn or not conversation:
                issue('queue_without_active_head',conversation_id=cid);continue
            if queue['head_turn_id']!=turn['id']:issue('queue_head_mismatch',conversation_id=cid)
            if queue['owner_id']!=conversation['owner_id'] or turn['owner_id']!=conversation['owner_id']:
                issue('director_owner_mismatch',conversation_id=cid)
            if queue['state']=='running':
                bucket=queue['run_bucket']
                occupied[bucket]=occupied.get(bucket,0)+1
                if turn['status']!='running':issue('running_projection_without_running_turn',conversation_id=cid)
                if queue['lease_token']!=conversation['lease'] or queue['lease_until']!=conversation['lease_until']:
                    issue('director_lease_mismatch',conversation_id=cid)
            elif turn['source'] in {'user','studio','copy','approval','interaction'}:
                expected=turn['created_at']+timedelta(seconds=value('QUEUE_MAX_WAIT_SECONDS'))
                if queue['deadline'] is None or abs((queue['deadline']-expected).total_seconds())>1:
                    issue('queue_deadline_mismatch',conversation_id=cid)
        for cid in heads:
            if cid not in queues:issue('active_turn_without_projection',conversation_id=cid)
        owners=table('owners')
        for owner in pages(cur,'director_owner_queue','id,owner_id,ready_count,running_count,eligible,priority_ready_count,priority_eligible,normal_eligible','is_deleted=0'):
            uid=owner['owner_id'];owners[uid]=True
            if owner['ready_count']!=ready.get(uid,0) or owner['running_count']!=running.get(uid,0):
                issue('owner_queue_count_mismatch',owner_id=uid,ready=owner['ready_count'],expected_ready=ready.get(uid,0),running=owner['running_count'],expected_running=running.get(uid,0))
            eligible=ready.get(uid,0)>0 and running.get(uid,0)<value('DIRECTOR_OWNER_CONCURRENCY')
            if bool(owner['eligible'])!=eligible:issue('owner_eligibility_mismatch',owner_id=uid)
            available=running.get(uid,0)<value('DIRECTOR_OWNER_CONCURRENCY')
            if owner['priority_ready_count']!=priority_ready.get(uid,0):issue('owner_priority_count_mismatch',owner_id=uid)
            if bool(owner['priority_eligible'])!=(available and priority_ready.get(uid,0)>0):issue('owner_priority_eligibility_mismatch',owner_id=uid)
            if bool(owner['normal_eligible'])!=(available and ready.get(uid,0)>priority_ready.get(uid,0)):issue('owner_normal_eligibility_mismatch',owner_id=uid)
        for uid in ready:
            if uid not in owners:issue('queue_without_owner',owner_id=uid)
        for uid in running:
            if uid not in ready and uid not in owners:issue('queue_without_owner',owner_id=uid)
        cur.execute("SELECT scope_key,running_count FROM director_queue_usage WHERE is_deleted=0 LIMIT 17")
        actual={r['scope_key']:r['running_count'] for r in cur.fetchall()}
        if actual!=occupied:issue('global_queue_count_mismatch')
        jobs = pages(cur,'media_jobs','id,owner_id,conversation_id,kind,generation_domain,admission_bucket',
                     "is_deleted=0 AND status IN ('queued','running')")
        for batch in batches(jobs):
            ids = sorted({job['conversation_id'] for job in batch})
            cur.execute('SELECT id,owner_id FROM conversations WHERE is_deleted=0 AND id IN ('
                        +','.join(['%s']*len(ids))+')',ids)
            parents = {row['id']:row['owner_id'] for row in cur.fetchall()}
            for job in batch:
                category=media_queue.category(job['kind'], job['generation_domain'])
                for key in ((category,job['admission_bucket']),(category,job['owner_id'])):
                    admission_counts[key]=admission_counts.get(key,0)+1
                if parents.get(job['conversation_id'])!=job['owner_id']:
                    issue('media_owner_mismatch',job_id=job['id'])
        for usage in pages(cur,'queue_admission_usage','id,category,owner_id,active_count'):
            key=(usage['category'],usage['owner_id']);expected=admission_counts.pop(key,0)
            if usage['active_count']!=expected:issue('admission_count_mismatch',category=key[0],owner_id=key[1],stored=usage['active_count'],expected=expected)
        for key,count in admission_counts.items():
            if count:issue('admission_count_missing',category=key[0],owner_id=key[1],expected=count)
        cur.execute("SELECT COUNT(*) n FROM conversation_activity_state a WHERE a.is_deleted=0 AND "
                    "(a.queued_turns<>(SELECT COUNT(*) FROM turns t WHERE t.conversation_id=a.conversation_id AND t.is_deleted=0 AND t.status='queued') OR "
                    "a.running_turns<>(SELECT COUNT(*) FROM turns t WHERE t.conversation_id=a.conversation_id AND t.is_deleted=0 AND t.status='running') OR "
                    "a.queued_media<>(SELECT COUNT(*) FROM media_jobs m WHERE m.conversation_id=a.conversation_id AND m.is_deleted=0 AND m.status='queued') OR "
                    "a.running_media<>(SELECT COUNT(*) FROM media_jobs m WHERE m.conversation_id=a.conversation_id AND m.is_deleted=0 AND m.status='running'))")
        mismatch=cur.fetchone()['n']
        if mismatch:issue('conversation_activity_mismatch',rows=mismatch)
        cur.execute("SELECT COUNT(*) n FROM media_jobs m WHERE m.is_deleted=0 AND m.status IN ('queued','running') AND NOT EXISTS "
                    "(SELECT 1 FROM media_job_queue q WHERE q.job_id=m.id AND q.is_deleted=0)")
        mismatch=cur.fetchone()['n']
        if mismatch:issue('media_job_queue_missing',rows=mismatch)
        cur.execute("SELECT COUNT(*) n FROM media_job_queue q WHERE q.is_deleted=0 AND NOT EXISTS "
                    "(SELECT 1 FROM media_jobs m WHERE m.id=q.job_id AND m.is_deleted=0 AND m.status IN ('queued','running'))")
        mismatch=cur.fetchone()['n']
        if mismatch:issue('media_job_queue_orphan',rows=mismatch)
        cur.execute("SELECT COUNT(*) n FROM media_owner_usage u WHERE u.is_deleted=0 AND u.running_count<>(SELECT COUNT(*) FROM media_jobs m "
                    "WHERE m.owner_id=u.owner_id AND m.is_deleted=0 AND m.status='running')")
        mismatch=cur.fetchone()['n']
        if mismatch:issue('media_owner_usage_mismatch',rows=mismatch)
        cur.execute("SELECT (SELECT COALESCE(SUM(JSON_LENGTH(workspace)),0) FROM conversations WHERE is_deleted=0) authority,"
                    "(SELECT COUNT(*) FROM conversation_workspace_files WHERE is_deleted=0) projection")
        workspace=cur.fetchone()
        if workspace['authority']!=workspace['projection']:issue('workspace_projection_count_mismatch',**workspace)
        cur.execute("SELECT (SELECT COUNT(*)*3 FROM sse_connections WHERE is_deleted=0) authority,"
                    "(SELECT COALESCE(SUM(active_count),0) FROM sse_quota_usage WHERE is_deleted=0) projection")
        sse=cur.fetchone()
        if sse['authority']!=sse['projection']:issue('sse_quota_count_mismatch',**sse)
        for authority in pages(cur,'conversations','id,owner_id,lease,lease_until,director_turn_id','is_deleted=0 AND lease IS NOT NULL'):
            if authority['id'] not in heads:
                live=authority['lease_until'] is not None and authority['lease_until']>now
                issue('lease_without_active_turn',severity='error' if live else 'warning',conversation_id=authority['id'])
        refs=table('refs')
        tasks = pages(cur,'material_task_refs','id,item_id,item_version,ref_type,task_id,conversation_id',
                      'active=1 AND is_deleted=0')
        active_total=retained_total=0
        for batch in batches(tasks):
            active_total+=len(batch)
            for row in batch:
                key=(row['item_id'],row['item_version'])
                refs[key]=[refs.get(key,[0,0])[0]+1,0]
            for ref_type,source in (('turn','turns'),('media','media_jobs'),('approval','approvals')):
                ids=sorted({r['task_id'] for r in batch if r['ref_type']==ref_type})
                if not ids:continue
                marks=','.join(['%s']*len(ids))
                cur.execute('SELECT id,conversation_id,status FROM '+source+' WHERE id IN ('+marks+') AND is_deleted=0',ids)
                found={row['id']:row for row in cur.fetchall()}
                for ref in batch:
                    if ref['ref_type']!=ref_type:continue
                    task=ref['task_id']
                    row=found.get(task)
                    valid={'pending','approved'} if ref_type=='approval' else {'queued','running'}
                    if not row or row['conversation_id']!=ref['conversation_id']:
                        issue('material_ref_parent_missing_or_wrong',ref_type=ref_type,task_id=task)
                    elif row['status'] not in valid:
                        issue('material_ref_parent_terminal',ref_type=ref_type,task_id=task,status=row['status'])
        for row in pages(cur,'conversation_material_refs','id,item_id,item_version','is_deleted=0'):
            retained_total+=1
            key=(row['item_id'],row['item_version'])
            active,retained=refs.get(key,[0,0])
            refs[key]=[active,retained+1]
        used=table('used')
        for row in pages(cur,'material_version_usage','id,item_id,item_version,active_count,retained_count','is_deleted=0'):
            key=(row['item_id'],row['item_version'])
            active,retained=refs.get(key,[0,0])
            if active or retained:used[key]=True
            if row['active_count']!=active or row['retained_count']!=retained:
                issue('material_usage_mismatch',item_id=key[0],item_version=key[1],active=row['active_count'],
                      expected_active=active,retained=row['retained_count'],expected_retained=retained)
        for batch in batches(refs):
            cur.execute('SELECT item_id,item_version FROM material_item_versions WHERE is_deleted=0 AND '
                        '(item_id,item_version) IN ('+','.join(['(%s,%s)']*len(batch))+')',
                        [n for key in batch for n in key])
            found={(r['item_id'],r['item_version']) for r in cur.fetchall()}
            for key in batch:
                if key not in used:issue('material_usage_row_missing',item_id=key[0],item_version=key[1])
                if key not in found:issue('referenced_material_version_missing',item_id=key[0],item_version=key[1])
        for batch in batches(pages(cur,'material_search_documents','id,item_id,item_version,doc_key','is_deleted=0')):
            ids=sorted({r['item_id'] for r in batch})
            cur.execute('SELECT id,current_version FROM material_items WHERE is_deleted=0 AND id IN ('
                        +','.join(['%s']*len(ids))+')',ids)
            current={r['id']:r['current_version'] for r in cur.fetchall()}
            for row in batch:
                if current.get(row['item_id'])!=row['item_version']:
                    issue('material_search_projection_stale',document=row['doc_key'])
        cur.execute("SELECT current_revision FROM material_release_state WHERE scope_key='global' AND is_deleted=0");release=cur.fetchone()
        cur.execute("SELECT applied_revision,state FROM material_search_index_state WHERE scope_key='global' AND is_deleted=0");index=cur.fetchone()
        lag=max(0,release['current_revision']-index['applied_revision']) if release and index else None
    return {'observed_at':str(now),'issue_counts':counts,'error_count':severities['error'],'warning_count':severities['warning'],'issues':issues,'samples_per_kind':sample_limit,
            'active_heads':len(heads),'active_queues':len(queues),'running':sum(running.values()),
            'material_active_refs':active_total,'material_retained_refs':retained_total,
            'search_revision_lag':lag,'search_state':index['state'] if index else None}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output');args=parser.parse_args()
    with maintenance.offline():result=audit()
    text=json.dumps(result,ensure_ascii=False,indent=2)
    if args.output:
        from pathlib import Path
        Path(args.output).write_text(text+'\n')
    print(text)
    raise SystemExit(1 if result['error_count'] else 0)
