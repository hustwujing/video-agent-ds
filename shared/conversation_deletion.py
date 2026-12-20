"""Resumable bounded soft deletion for long conversations."""

from . import db
from .runtime_config import value

TABLES=(
 ('material_task_refs','id'),('conversation_material_refs','id'),('tool_receipts','pk_id'),
 ('provider_attempts','pk_id'),('discovery_model_attempts','id'),('reference_candidates','pk_id'),('sandbox_agent_updates','pk_id'),('model_gateway_requests','id'),('director_model_requests','id'),('sandbox_agent_jobs','pk_id'),
 ('interaction_gates','id'),('interaction_receipts','id'),('creative_plans','id'),('generation_plans','id'),
 ('conversation_workspace_files','id'),('conversation_events','pk_id'),('approvals','pk_id'),
 ('media_jobs','pk_id'),('asset_uploads','pk_id'),('assets','pk_id'),('turns','sequence_id'),('conversation_activity_state','id'),
 ('storyboard_tasks','id'),('storyboard_operations','id'),
 ('research_selection_groups','id'),('research_selection_candidates','id'),
 ('conversation_agent_settings','id'),('agent_settings_receipts','id'),
 ('scriptwriter_tasks','id'),('scriptwriter_operations','id'),
 ('director_context_state','id'),
 ('reference_analysis_dispatches','id'),
 ('catalog_character_selections','id'),
 ('design_review_states','id'),
 ('video_analysis_tasks','id'),('video_analysis_operations','id'),
)


PAGE_INDEX = {'research_selection_groups':'idx_research_group_page',
    'director_context_state':'uk_director_context_conversation',
    'reference_analysis_dispatches':'idx_reference_dispatch_page',
    'catalog_character_selections':'idx_catalog_selection_page',
    'design_review_states':'idx_design_review_page',
    'research_selection_candidates':'idx_research_candidate_page',
    'conversation_agent_settings':'idx_conversation_agent_page',
    'agent_settings_receipts':'idx_agent_settings_receipt_page',
    'scriptwriter_tasks':'idx_scriptwriter_conversation',
    'video_analysis_tasks':'idx_video_analysis_conversation',
    'video_analysis_operations':'idx_video_analysis_operation_conversation',
    'scriptwriter_operations':'idx_scriptwriter_operation_conversation'}


def _page(cur, conversation_id, table, key, after, batch):
    if (table,key) not in TABLES:
        raise ValueError('Unknown conversation deletion page')
    page_index=PAGE_INDEX.get(table)
    if table in {'conversation_events','media_jobs','approvals','conversation_workspace_files'}:
        page_index='ix_archive_'+table
    hint=f' FORCE INDEX({page_index})' if page_index else ''
    cur.execute(f'SELECT {key} AS pk FROM {table}{hint} WHERE conversation_id=%s AND is_deleted=0 '
                f'AND {key}>%s ORDER BY {key} LIMIT %s',(conversation_id,after,batch))
    return [row['pk'] for row in cur.fetchall()]


def enqueue(cur,conversation_id):
    cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id) VALUES(%s) ON DUPLICATE KEY UPDATE state='queued',next_at=NOW(6),is_deleted=0,error=NULL",
                (conversation_id,))


def _release_material_batch(cur,table,ids):
    from .materials import _increment_usage
    if table not in {'material_task_refs','conversation_material_refs'}:
        raise ValueError('Unknown material reference table')
    if not ids:return
    marks=','.join(['%s']*len(ids))
    parameters=(min(ids),max(ids),*ids)
    fields='item_id,item_version,active' if table=='material_task_refs' else 'item_id,item_version'
    # Normal pin/release locks the reference row before its usage counter.
    # Deletion must use the same order; otherwise a drifted active reference
    # can deadlock with a late terminal callback (usage -> ref vs ref -> usage).
    cur.execute(f'SELECT {fields} FROM {table} FORCE INDEX(PRIMARY) '
                f'WHERE id>=%s AND id<=%s AND id IN ({marks}) AND is_deleted=0 ORDER BY id FOR UPDATE',parameters)
    rows=cur.fetchall()
    if table=='material_task_refs':
        active=[(row['item_id'],row['item_version']) for row in rows if row['active']]
        if active:_increment_usage(cur,active,active=-1)
        cur.execute(f'UPDATE {table} FORCE INDEX(PRIMARY) SET active=0,released_at=COALESCE(released_at,NOW(6)),is_deleted=1,mtime=NOW(6) '
                    f'WHERE id>=%s AND id<=%s AND id IN ({marks}) AND is_deleted=0',parameters)
    else:
        retained=[(row['item_id'],row['item_version']) for row in rows]
        if retained:_increment_usage(cur,retained,retained=-1)
        cur.execute(f'UPDATE {table} FORCE INDEX(PRIMARY) SET is_deleted=1,mtime=NOW(6) '
                    f'WHERE id>=%s AND id<=%s AND id IN ({marks}) AND is_deleted=0',parameters)


def _finalize_one():
    # Do not hold the deletion-job row while updating the conversation. The
    # API delete path intentionally locks them in the opposite business order
    # (conversation, then job). A durable finalizing state makes this split
    # crash-safe and lets multiple cleaners repeat both idempotent writes.
    with db.tx() as cur:
        cur.execute("SELECT id,conversation_id FROM conversation_deletion_jobs FORCE INDEX(idx_conversation_deletion_due) WHERE state='finalizing' AND is_deleted=0 "
                    "AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1")
        job=cur.fetchone()
        if not job:return False
        if _defer_unresolved(cur,job):return True
    with db.tx() as cur:
        cur.execute("UPDATE conversations SET deletion_state='deleted',mtime=NOW(6) WHERE id=%s AND is_deleted=1",
                    (job['conversation_id'],))
    with db.tx() as cur:
        cur.execute("UPDATE conversation_deletion_jobs SET state='done',table_name=NULL,last_pk=0,error=NULL,mtime=NOW(6) "
                    "WHERE id=%s AND state='finalizing' AND is_deleted=0",(job['id'],))
    return True


def _defer_unresolved(cur, job):
    from .provider import unresolved_for_conversation
    from .discovery_models import unresolved_for_conversation as unresolved_discovery
    if not (unresolved_for_conversation(cur,job['conversation_id']) or unresolved_discovery(cur,job['conversation_id'])):return False
    # A deleted parent admits no new work. Late acceptance keeps an unresolved
    # attempt unresolved; terminal receipts cannot reopen it. A nonlocking
    # check therefore avoids job -> provider -> conversation lock inversions.
    cur.execute("UPDATE conversation_deletion_jobs SET next_at=NOW(6)+INTERVAL %s SECOND,"
                "error='provider_reconciliation_pending',mtime=NOW(6) WHERE id=%s AND is_deleted=0",
                (value('QUEUE_RETRY_SECONDS'),job['id']))
    return True


def process_one():
    if _finalize_one():return True
    batch=value('CONVERSATION_DELETE_BATCH_SIZE')
    with db.tx() as cur:
        probe="(SELECT id,conversation_id,table_name,last_pk,next_at FROM conversation_deletion_jobs FORCE INDEX(idx_conversation_deletion_due) WHERE state=%s AND is_deleted=0 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        cur.execute(probe+' UNION ALL '+probe,('queued','running'))
        job=min(cur.fetchall(),key=lambda row:(row['next_at'],row['id']),default=None)
        if not job:return False
        if _defer_unresolved(cur,job):return True
        table_name=job['table_name'] or TABLES[0][0]
        index=next((i for i,(name,_) in enumerate(TABLES) if name==table_name),None)
        if index is None:raise RuntimeError('Unknown conversation deletion table')
        table,key=TABLES[index]
        ids=_page(cur,job['conversation_id'],table,key,job['last_pk'],batch)
        # At most four empty probes and one nonempty page per transaction.
        # The next table has its own primary key space.
        stop = min(index + 4, len(TABLES) - 1)
        while not ids and index < stop and table in PAGE_INDEX and TABLES[index+1][0] in PAGE_INDEX:
            index+=1
            table,key=TABLES[index]
            ids=_page(cur,job['conversation_id'],table,key,0,batch)
        if ids:
            if table in {'material_task_refs','conversation_material_refs'}:_release_material_batch(cur,table,ids)
            else:
                marks=','.join(['%s']*len(ids))
                # Keep the exact page membership while preventing a dense IN
                # batch from choosing a scan over all preserved table history.
                cur.execute(f'UPDATE {table} FORCE INDEX(PRIMARY) SET is_deleted=1,mtime=NOW(6) '
                            f'WHERE {key}>=%s AND {key}<=%s AND {key} IN ({marks}) AND is_deleted=0',
                            (min(ids),max(ids),*ids))
            cur.execute("UPDATE conversation_deletion_jobs SET state='running',table_name=%s,last_pk=%s,next_at=NOW(6),error=NULL,mtime=NOW(6) WHERE id=%s",
                        (table,max(ids),job['id']))
            return True
        if index+1<len(TABLES):
            cur.execute("UPDATE conversation_deletion_jobs SET state='running',table_name=%s,last_pk=0,next_at=NOW(6),error=NULL,mtime=NOW(6) WHERE id=%s",
                        (TABLES[index+1][0],job['id']))
        else:
            from . import director_queue
            director_queue.retire_deleted(cur,job['conversation_id'])
            cur.execute("UPDATE conversation_deletion_jobs SET state='finalizing',table_name=NULL,last_pk=0,next_at=NOW(6),error=NULL,mtime=NOW(6) WHERE id=%s",(job['id'],))
        return True
