"""Bounded event windows with enough context to render a recent conversation."""
from fastapi import HTTPException
from shared import db, interactions
from shared.runtime_config import value
from api.event_reads import page


SELECT = "FROM conversation_events e "


def decode(row):
    from shared.generation_public import event as public_event
    payload=public_event(row['kind'], row.get('_payload') or db.decode(row['payload']))
    return {k:row[k] for k in ('seq','kind','turn_id')}|{'payload':{**payload,'_turn_status':row.get('turn_status'),
            '_approval_status':row.get('approval_status'), **({'_interaction': row['interaction']} if 'interaction' in row else {})}}


def hydrate(cur,cid,rows):
    """Resolve mutable control state once per bounded page, without event joins."""
    turn_ids={row['turn_id'] for row in rows if row['turn_id']}
    turns={}
    if turn_ids:
        marks=','.join(['%s']*len(turn_ids))
        cur.execute(f'SELECT id,status FROM turns WHERE conversation_id=%s AND is_deleted=0 AND id IN ({marks})',(cid,*turn_ids))
        turns={row['id']:row['status'] for row in cur.fetchall()}
    approval_ids=set()
    for row in rows:
        row['_payload']=db.decode(row['payload'])
        if row['kind'].startswith('approval.') and isinstance(row['_payload'].get('id'),str):
            approval_ids.add(row['_payload']['id'])
        row['turn_status']=turns.get(row['turn_id'])
    approvals={}
    if approval_ids:
        marks=','.join(['%s']*len(approval_ids))
        cur.execute(f'SELECT id,status FROM approvals WHERE conversation_id=%s AND is_deleted=0 AND id IN ({marks})',(cid,*approval_ids))
        approvals={row['id']:row['status'] for row in cur.fetchall()}
    for row in rows:
        row['approval_status']=approvals.get(row['_payload'].get('id'))
    gate_ids={row['_payload']['id'] for row in rows if row['kind'].startswith('interaction.') and isinstance(row['_payload'].get('id'), str)}
    if gate_ids:
        marks=','.join(['%s']*len(gate_ids))
        cur.execute('SELECT *,UNIX_TIMESTAMP(expires_at)*1000 AS expires_ms FROM interaction_gates '
                    f'WHERE conversation_id=%s AND is_deleted=0 AND gate_id IN ({marks}) LIMIT %s', (cid,*gate_ids,len(gate_ids)))
        cards={row['gate_id']:interactions._public(row) for row in cur.fetchall()}
        for row in rows:
            if row['kind'].startswith('interaction.'):
                row['interaction']=cards.get(row['_payload'].get('id'))


def window(cid,uid,*,after=0,before=0,tail=False):
    if after<0 or before<0 or (before and after):raise HTTPException(422,'消息分页游标无效')
    size=value('EVENT_BATCH_SIZE');context=[];state=None;context_budget=[value('EVENT_CONTEXT_BYTES')]
    with db.tx() as cur:
        cur.execute('SELECT id,next_seq FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0',(cid,uid));conversation=cur.fetchone()
        if not conversation:raise HTTPException(404,'对话不存在')
        cursor=conversation['next_seq']-1
        condition='e.conversation_id=%s AND e.is_deleted=0 AND e.seq<=%s';args=[cid,cursor]
        descending=tail or bool(before)
        if before:condition+=' AND e.seq<%s';args.append(before)
        elif not tail:condition+=' AND e.seq>%s';args.append(after)
        rows=page(cur,cid,SELECT+'FORCE INDEX(ix_event_live) WHERE '+condition+' ORDER BY e.seq '+('DESC' if descending else 'ASC')+' LIMIT %s',(*args,size+1),size)
        more=rows.more
        if descending:rows.reverse()
        ids={row['turn_id'] for row in rows if row['turn_id']}
        if tail:
            # Control state is bounded by admitted account work, independently of
            # event history. There is no full-history replay on initial loading.
            cap=value('QUEUE_OWNER_LIMIT')+3
            cur.execute("SELECT id,status FROM turns FORCE INDEX(ix_turn_active) WHERE conversation_id=%s AND is_deleted=0 AND status IN ('queued','running') ORDER BY sequence_id LIMIT %s",(cid,cap))
            active_turns=cur.fetchall();ids.update(row['id'] for row in active_turns)
            cur.execute("SELECT id,status,UNIX_TIMESTAMP(created_at)*1000 AS queued_at,UNIX_TIMESTAMP(started_at)*1000 AS processing_started_at,TIMESTAMPDIFF(MICROSECOND,created_at,started_at)/1000 AS queue_wait_ms FROM media_jobs FORCE INDEX(ix_media_conversation_active) WHERE conversation_id=%s AND is_deleted=0 AND status IN ('queued','running') ORDER BY created_at LIMIT %s",(cid,cap));jobs=cur.fetchall()
            cur.execute("SELECT id FROM approvals FORCE INDEX(ix_approval_conv) WHERE conversation_id=%s AND is_deleted=0 AND status='pending' ORDER BY id LIMIT %s",(cid,cap));approvals=[row['id'] for row in cur.fetchall()]
            state={'turns':active_turns,'jobs':jobs,'approvals':approvals}
            cur.execute("SELECT *,UNIX_TIMESTAMP(expires_at)*1000 AS expires_ms FROM interaction_gates FORCE INDEX(idx_interaction_active) "
                        "WHERE conversation_id=%s AND state IN ('pending','refreshing') AND is_deleted=0 ORDER BY state,id LIMIT 5", (cid,))
            active_cards=cur.fetchall()
            if len(active_cards)>interactions.MAX_ACTIVE:raise RuntimeError('Interaction active-card invariant violated')
            state['interactions']=[interactions._public(row) for row in active_cards]
            for kind,field,values in (('job.queued','job_id',[row['id'] for row in jobs]),('job.started','job_id',[row['id'] for row in jobs]),('approval.required','id',approvals)):
                if values:
                    marks=','.join(['%s']*len(values))
                    ref_type='job' if field=='job_id' else 'approval'
                    context.extend(page(cur,cid,SELECT+f"WHERE e.conversation_id=%s AND e.ref_type=%s AND e.ref_id IN ({marks}) AND e.kind=%s AND e.is_deleted=0 ORDER BY e.seq DESC LIMIT %s",(cid,ref_type,*values,kind,cap),cap,context_budget=context_budget))
        if tail and jobs:
            for job in jobs:
                context.extend(page(cur,cid,SELECT+"WHERE e.conversation_id=%s AND e.ref_type='job' AND e.ref_id=%s AND e.kind='job.progress' AND e.is_deleted=0 ORDER BY e.seq DESC LIMIT 1",(cid,job['id']),1,context_budget=context_budget))
        if ids:
            marks=','.join(['%s']*len(ids))
            context.extend(page(cur,cid,SELECT+f"WHERE e.conversation_id=%s AND e.kind IN ('turn.queued','turn.started') AND e.turn_id IN ({marks}) AND e.is_deleted=0 ORDER BY e.seq LIMIT %s",(cid,*ids,2*(size+value('QUEUE_OWNER_LIMIT')+3)),2*(size+value('QUEUE_OWNER_LIMIT')+3),context_budget=context_budget))
        hydrate(cur,cid,rows+context)
    first=rows[0]['seq'] if rows else before or cursor+1
    last=rows[-1]['seq'] if rows else after
    row_ids={row['seq'] for row in rows}
    return {'events':[decode(row) for row in rows],
            'context':[decode(row) for row in sorted({row['seq']:row for row in context if row['seq'] not in row_ids}.values(),key=lambda row:row['seq'])],
            'first_seq':first,'last_seq':last,'cursor':cursor,
            'more_before':(more if descending else first>1),'more':(last<cursor),
            **({'state':state} if state is not None else {})}
