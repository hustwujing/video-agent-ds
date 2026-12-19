"""Offline replay of proven character clicks; no inferred or paid authority."""
from shared import db, maintenance, catalog_selection

PROTOCOL='catalog_selection_v1'
PAGE=50
JSON_BYTES=16384


def mark(state):
    maintenance.require_offline()
    if state not in {'building','ready'}:raise ValueError('Invalid catalog selection migration state')
    with db.tx() as cur:
        cur.execute('INSERT INTO runtime_protocol_state(protocol,state) VALUES(%s,%s) '
                    'ON DUPLICATE KEY UPDATE state=VALUES(state),mtime=NOW(6)',(PROTOCOL,state))


def _array(raw):
    result=db.decode(raw)
    if not isinstance(result,list) or len(result)>12 or any(not isinstance(item,str) for item in result):
        raise RuntimeError('Original catalog click evidence exceeds bounds; keep writers stopped')
    return result


def _convert(receipt):
    # Explicit offline exception: one short bounded transaction per original
    # click, never nested per-character reads or a page-long write transaction.
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 LIMIT 1',
                    (receipt['conversation_id'],))
        if not cur.fetchone():return 'deleted'
        cur.execute('SELECT conversation_id,revision,state,'
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.gate_type')),32) AS kind,"
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.media_modality')),16) AS modality,"
            "CASE WHEN OCTET_LENGTH(JSON_EXTRACT(content,'$.options[*].id'))<=%s "
            "THEN JSON_EXTRACT(content,'$.options[*].id') END AS option_ids,"
            "CASE WHEN OCTET_LENGTH(JSON_EXTRACT(content,'$.options[*].ref_token'))<=%s "
            "THEN JSON_EXTRACT(content,'$.options[*].ref_token') END AS tokens "
            'FROM interaction_gates WHERE gate_id=%s AND is_deleted=0 LIMIT 1',
            (JSON_BYTES,JSON_BYTES,receipt['gate_id']))
        gate=cur.fetchone()
        if not gate or gate['kind']!='catalog_assets' or gate['modality']!='image':return 'other'
        if (gate['conversation_id']!=receipt['conversation_id'] or gate['state']!='answered'
                or gate['revision']!=int(receipt['revision'])):
            raise RuntimeError('Original catalog receipt identity differs from card; keep writers stopped')
        ids,tokens,selected=_array(gate['option_ids']),_array(gate['tokens']),_array(receipt['selected'])
        if len(ids)!=len(tokens) or len(set(ids))!=len(ids) or not set(selected)<=set(ids):
            raise RuntimeError('Original catalog choices differ from card; keep writers stopped')
        pairs={catalog_selection.parse(token) for ident,token in zip(ids,tokens)
               if ident in selected and token.startswith('char:')}
        if not pairs:return 'other'
        packs=sorted({pack for pack,_ in pairs});cid=receipt['conversation_id']
        try:versions=catalog_selection.bound_versions(cur,cid,packs)
        except ValueError:
            catalog_selection._pending(cur,cid,packs)
            return 'reconfirm'
        item_ids=tuple(sorted({row['item_id'] for row in versions.values()}))
        cur.execute('SELECT item_id,item_version FROM material_task_refs FORCE INDEX(uk_material_task_ref) '
            "WHERE ref_type='interaction' AND task_id=%s AND conversation_id=%s AND item_id IN %s "
            'AND is_deleted=0 LIMIT %s',(receipt['gate_id'],cid,item_ids,len(item_ids)+1))
        refs=cur.fetchall()
        expected={(row['item_id'],row['item_version']) for row in versions.values()}
        # Released active=0 rows still prove what the original card displayed.
        # A current conversation pin alone cannot prove an old click version.
        if len(refs)!=len(expected) or {(row['item_id'],row['item_version']) for row in refs}!=expected:
            catalog_selection._pending(cur,cid,packs)
            return 'reconfirm'
        catalog_selection.record(cur,cid,packs,versions,pairs,receipt['gate_id'],int(receipt['revision']))
        return 'confirmed'


def run():
    maintenance.require_offline()
    after=0;counts={'confirmed':0,'reconfirm':0,'deleted':0,'other':0}
    while True:
        with db.connect() as connection,connection.cursor() as cur:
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
        for receipt in page:
            if not receipt['is_deleted'] and receipt['status']=='answered' and receipt['action']=='select':
                counts[_convert(receipt)]+=1
    return counts
