"""Offline exact-click backfill; never infer consent or resend historical analysis."""
from shared import db, maintenance, reference_dispatch

PROTOCOL = 'reference_dispatch_v1'
PAGE = 100
JSON_BYTES = 16384


def mark(state):
    maintenance.require_offline()
    if state not in {'building','ready'}:
        raise ValueError('Invalid reference dispatch migration state')
    with db.tx() as cur:
        cur.execute('INSERT INTO runtime_protocol_state(protocol,state) VALUES(%s,%s) '
                    'ON DUPLICATE KEY UPDATE state=VALUES(state),mtime=NOW(6)',(PROTOCOL,state))


def _array(value):
    value=db.decode(value)
    if not isinstance(value,list) or len(value)>12:
        raise RuntimeError('Reference selection evidence exceeds protocol bounds; keep writers stopped')
    return value


def _live(cur, rows):
    ids=tuple(sorted({row['conversation_id'] for row in rows}))
    if not ids:return set()
    cur.execute('SELECT id FROM conversations WHERE id IN %s AND is_deleted=0 LIMIT %s',(ids,len(ids)))
    return {row['id'] for row in cur.fetchall()}


def _attempts():
    after=0
    total=0
    while True:
        with db.tx() as cur:
            # Explicit offline PK scan: filters do not limit the scanned history.
            cur.execute('SELECT pk_id,id,conversation_id,kind,'
                "JSON_CONTAINS_PATH(payload,'one','$.ref_id') AS has_ref,"
                "CASE WHEN OCTET_LENGTH(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.ref_id')))<=100 "
                "THEN JSON_UNQUOTE(JSON_EXTRACT(payload,'$.ref_id')) END AS ref_id "
                'FROM media_jobs FORCE INDEX(PRIMARY) WHERE pk_id>%s ORDER BY pk_id LIMIT %s',(after,PAGE))
            rows=cur.fetchall()
            if not rows:break
            after=rows[-1]['pk_id']
            live=_live(cur,rows)
            # Includes queued cancellations whose old candidate pointer was cleared.
            for row in rows:
                if row['kind']!='reference_analyze' or row['conversation_id'] not in live:
                    continue
                ref=row['ref_id']
                if row['has_ref'] and ref is None:
                    raise RuntimeError('Oversized original analysis reference; keep writers stopped')
                if ref in (None,'null',''):
                    continue  # Uploaded attachments have no reference dispatch.
                if not reference_dispatch.REF.fullmatch(ref):
                    raise RuntimeError('Invalid original analysis reference; keep writers stopped')
                reference_dispatch.accepted(cur,row['conversation_id'],ref,row['id'])
                total+=1
    return total


def _url_groups():
    """Correct only unconfirmed supplied-URL groups, preserving every receipt."""
    after=total=0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT pk_id,id,conversation_id,turn_id,kind,status,is_deleted,'
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(result,'$.mode')),16) AS mode,"
                "JSON_CONTAINS_PATH(result,'one','$.ref_id') AS has_ref,"
                "CASE WHEN OCTET_LENGTH(JSON_UNQUOTE(JSON_EXTRACT(result,'$.ref_id')))<=100 "
                "THEN JSON_UNQUOTE(JSON_EXTRACT(result,'$.ref_id')) END AS ref_id "
                'FROM media_jobs FORCE INDEX(PRIMARY) WHERE pk_id>%s ORDER BY pk_id LIMIT %s',(after,PAGE))
            page=cur.fetchall()
            if not page:break
            after=page[-1]['pk_id']
            live=_live(cur,page)
            urls={}
            for row in page:
                if (row['kind']!='reference_discover' or row['status']!='completed' or row['mode']!='url'
                        or row['is_deleted'] or row['conversation_id'] not in live):continue
                if row['has_ref'] and row['ref_id'] is None:
                    raise RuntimeError('Original URL result identity is invalid; keep writers stopped')
                if row['ref_id'] in (None,'null',''):continue  # No candidate was produced.
                if not reference_dispatch.REF.fullmatch(row['ref_id']):
                    raise RuntimeError('Original URL result identity is invalid; keep writers stopped')
                group=db.fingerprint([row['id'],'video'])[:32]
                urls[group]=row
            if not urls:continue
            cur.execute('SELECT group_id,conversation_id,discovery_job_id,discovery_turn_id '
                "FROM research_selection_groups FORCE INDEX(uk_research_group) WHERE group_id IN %s "
                "AND modality='video' AND state='pending' AND confirmation_gate_id IS NULL "
                'AND confirmation_revision IS NULL AND is_deleted=0 LIMIT %s',(tuple(urls),len(urls)))
            groups=cur.fetchall()
            if not groups:continue
            ids=tuple(group['group_id'] for group in groups)
            cur.execute('SELECT group_id,conversation_id,ref_token,selected,usable '
                'FROM research_selection_candidates FORCE INDEX(uk_research_candidate) '
                'WHERE group_id IN %s AND is_deleted=0 ORDER BY group_id,ref_token LIMIT %s',(ids,12*len(ids)+1))
            candidates={group:[] for group in ids}
            rows=cur.fetchall()
            if len(rows)>12*len(ids):raise RuntimeError('Original URL group exceeds the candidate bound')
            for candidate in rows:candidates[candidate['group_id']].append(candidate)
            for original in groups:
                group=original['group_id'];row=urls[group]
                if (original['conversation_id']!=row['conversation_id'] or original['discovery_job_id']!=row['id']
                        or original['discovery_turn_id']!=row['turn_id']):
                    raise RuntimeError('Original URL group identity differs from discovery; keep writers stopped')
                expected={'group_id':group,'conversation_id':row['conversation_id'],
                          'ref_token':'research_ref:'+row['ref_id'],'selected':0,'usable':1}
                if candidates[group]!=[expected]:
                    raise RuntimeError('Original URL candidate differs from discovery; keep writers stopped')
                total+=cur.execute("UPDATE research_selection_groups SET state='available',mtime=mtime "
                    "WHERE group_id=%s AND conversation_id=%s AND discovery_job_id=%s AND discovery_turn_id=%s "
                    "AND modality='video' AND state='pending' AND confirmation_gate_id IS NULL "
                    'AND confirmation_revision IS NULL AND is_deleted=0',
                    (group,row['conversation_id'],row['id'],row['turn_id']))
    return total


def _selections():
    after=0
    total=0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,gate_id,is_deleted,'
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(result,'$.status')),32) AS status,"
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(result,'$.response.action')),16) AS action,"
                "JSON_EXTRACT(result,'$.revision') AS revision,"
                "CASE WHEN OCTET_LENGTH(JSON_EXTRACT(result,'$.response.selected_ids'))<=%s "
                "THEN JSON_EXTRACT(result,'$.response.selected_ids') END AS selected "
                'FROM interaction_receipts FORCE INDEX(PRIMARY) WHERE id>%s ORDER BY id LIMIT %s',
                (JSON_BYTES,after,PAGE))
            page=cur.fetchall()
            if not page:break
            after=page[-1]['id']
            live=_live(cur,page)
            receipts=[row for row in page if row['conversation_id'] in live and not row['is_deleted']
                      and row['status']=='answered' and row['action']=='select']
            if not receipts:continue
            ids=tuple(sorted({row['gate_id'] for row in receipts}))
            cur.execute('SELECT gate_id,conversation_id,state,revision,'
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.gate_type')),32) AS gate_type,"
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.media_modality')),16) AS modality,"
                "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.research_group_id')),33) AS group_id,"
                "CASE WHEN OCTET_LENGTH(JSON_EXTRACT(content,'$.options[*].id'))<=%s "
                "THEN JSON_EXTRACT(content,'$.options[*].id') END AS option_ids,"
                "CASE WHEN OCTET_LENGTH(JSON_EXTRACT(content,'$.options[*].ref_token'))<=%s "
                "THEN JSON_EXTRACT(content,'$.options[*].ref_token') END AS tokens "
                'FROM interaction_gates FORCE INDEX(uk_interaction_gate) WHERE gate_id IN %s '
                'AND is_deleted=0 LIMIT %s',(JSON_BYTES,JSON_BYTES,ids,len(ids)))
            gates={row['gate_id']:row for row in cur.fetchall()}
            group_ids=tuple(sorted({row['group_id'] for row in gates.values()
                if row['gate_type']=='reference_select' and row['modality']=='video' and row['group_id']}))
            if not group_ids:continue
            cur.execute('SELECT group_id,conversation_id,state,confirmation_gate_id,confirmation_revision '
                'FROM research_selection_groups FORCE INDEX(uk_research_group) WHERE group_id IN %s '
                'AND is_deleted=0 LIMIT %s',(group_ids,len(group_ids)))
            groups={row['group_id']:row for row in cur.fetchall()}
            cur.execute('SELECT conversation_id,group_id,ref_token FROM research_selection_candidates '
                'FORCE INDEX(uk_research_candidate) WHERE group_id IN %s '
                'AND selected=1 AND usable=1 AND is_deleted=0 ORDER BY group_id,ref_token LIMIT %s',
                (group_ids,12*len(group_ids)+1))
            candidates=cur.fetchall()
            if len(candidates)>12*len(group_ids):
                raise RuntimeError('Historical reference candidate bound exceeded; keep writers stopped')
            selected={(row['conversation_id'],row['group_id'],row['ref_token']) for row in candidates}
            pairs=[]
            for receipt in receipts:
                gate=gates.get(receipt['gate_id'])
                if not gate or gate['state']!='answered' or gate['gate_type']!='reference_select' or gate['modality']!='video':
                    continue
                group=groups.get(gate['group_id'])
                revision=db.decode(receipt['revision'])
                cid=receipt['conversation_id']
                if (not group or group['state']!='selected' or gate['conversation_id']!=cid or group['conversation_id']!=cid
                    or gate['revision']!=revision or group['confirmation_revision']!=revision
                    or group['confirmation_gate_id']!=gate['gate_id']):
                    continue
                option_ids,tokens,chosen=_array(gate['option_ids']),_array(gate['tokens']),_array(receipt['selected'])
                if len(option_ids)!=len(tokens) or len(set(option_ids))!=len(option_ids) or not set(chosen)<=set(option_ids):
                    raise RuntimeError('Historical reference click identities mismatch; keep writers stopped')
                for option,token in zip(option_ids,tokens):
                    if option not in chosen or (cid,group['group_id'],token) not in selected:
                        continue
                    if not isinstance(token,str) or not token.startswith('research_ref:'):
                        raise RuntimeError('Historical reference token invalid; keep writers stopped')
                    ref=token[len('research_ref:'):]
                    if not reference_dispatch.REF.fullmatch(ref):
                        raise RuntimeError('Historical reference identity invalid; keep writers stopped')
                    pairs.append((cid,ref,group['group_id'],gate['gate_id'],revision))
            if pairs:
                # Attempts were installed first; never overwrite that evidence.
                cur.executemany('INSERT IGNORE INTO reference_analysis_dispatches'
                    '(conversation_id,ref_id,group_id,confirmation_gate_id,confirmation_revision,state) '
                    "VALUES(%s,%s,%s,%s,%s,'pending')",pairs)
                total+=len(pairs)
    return total


def run():
    maintenance.require_offline()
    return {'historical_attempts':_attempts(),'available_url_groups':_url_groups(),
            'verified_click_references':_selections()}
