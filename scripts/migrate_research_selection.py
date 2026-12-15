"""Offline exact discovery-selection projection; never infer name-based consent.

Stops all writers through maintenance.offline, snapshots before DDL, preserves
original discovery results and answered receipts. Active old research cards are
expired, so their unversioned assumptions cannot be reused after deployment.
"""
import argparse
import json
from pathlib import Path
import re

from shared import db, maintenance, research_selection as research
from shared.settings import ROOT
from scripts.research_migration_guard import exact_changes, legacy_tokens

TABLES=('research_selection_groups','research_selection_candidates')
PROTOCOL='research_selection_v1'
BATCH=100


def install():
    maintenance.require_offline()
    statements=(ROOT/'shared/schema.sql').read_text().split(';')
    definitions={table:next(sql.strip() for sql in statements if sql.strip().startswith('CREATE TABLE IF NOT EXISTS '+table+' (')) for table in TABLES}
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        cur.execute('SET SESSION lock_wait_timeout=5')
        for table,statement in definitions.items():
            temporary='expected_'+table
            cur.execute(statement.replace('CREATE TABLE IF NOT EXISTS '+table,'CREATE TEMPORARY TABLE '+temporary,1))
            try:
                cur.execute('SHOW CREATE TABLE '+temporary);expected=cur.fetchone()['Create Table']
                cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',(table,))
                if cur.fetchone():
                    cur.execute('SHOW CREATE TABLE '+table);actual=cur.fetchone()['Create Table']
                    normalize=lambda sql:re.sub(r' AUTO_INCREMENT=\d+','',sql.replace('CREATE TEMPORARY TABLE','CREATE TABLE').replace('`'+temporary+'`','`'+table+'`'))
                    if normalize(actual)!=normalize(expected):raise RuntimeError('Research selection schema drift; no DDL applied')
            finally:cur.execute('DROP TEMPORARY TABLE '+temporary)
        for definition in definitions.values():cur.execute(definition)



def historical_group(cur, cid, tokens, modality):
    """Offline bounded exact membership, including previously declined rows.

    Historical ambiguity revokes projection authority; original cards stay intact.
    No group is selected by its display name or by recency.
    """
    if len(tokens)>research.MAX_CANDIDATES:raise RuntimeError('Historical card exceeds candidate bound')
    marks=','.join(['%s']*len(tokens));bound=research.MAX_GROUPS*research.MAX_CANDIDATES
    cur.execute('SELECT group_id,ref_token FROM research_selection_candidates WHERE conversation_id=%s '
                'AND ref_token IN ('+marks+') AND is_deleted=0 ORDER BY id LIMIT %s',(cid,*sorted(tokens),bound+1))
    candidates=cur.fetchall()
    if len(candidates)>bound:raise RuntimeError('Historical identity exceeds bounded review; keep maintenance active')
    membership={}
    for candidate in candidates:membership.setdefault(candidate['group_id'],set()).add(candidate['ref_token'])
    ids=sorted(membership)
    if not ids:return None
    marks=','.join(['%s']*len(ids))
    cur.execute('SELECT group_id,modality FROM research_selection_groups WHERE conversation_id=%s '
                'AND group_id IN ('+marks+') AND is_deleted=0 LIMIT %s',(cid,*ids,bound))
    groups=cur.fetchall()
    eligible=[row['group_id'] for row in groups if row['modality']==modality and tokens<=membership[row['group_id']]]
    if len(eligible)==1:return eligible[0]
    cur.execute("UPDATE research_selection_groups SET state='pending',confirmation_gate_id=NULL,confirmation_revision=NULL,mtime=NOW(6) "
                'WHERE conversation_id=%s AND group_id IN ('+marks+') AND is_deleted=0',(cid,*ids))
    cur.execute('UPDATE research_selection_candidates SET selected=0,usable=1,mtime=NOW(6) '
                'WHERE conversation_id=%s AND group_id IN ('+marks+') AND is_deleted=0',(cid,*ids))
    return None


def apply():
    maintenance.require_offline();install()
    with db.tx() as cur:
        cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s AND is_deleted=0',(PROTOCOL,))
        existing=cur.fetchone()
        if existing and existing['state']=='ready':return {'already_ready':True}
    with exact_changes() as guard:
        totals=project_history()
        totals['preservation']=guard.verify()

    with db.tx() as cur:
        cur.execute("INSERT INTO runtime_protocol_state(protocol,state) VALUES(%s,'ready') ON DUPLICATE KEY UPDATE state='ready',is_deleted=0",(PROTOCOL,))
    return totals


def project_history():
    totals={'discovery_jobs':0,'groups_created':0,'decisions_restored':0,'decisions_need_review':0,'active_cards_expired':0}
    cursor=0
    while True:
        with db.tx() as cur:
            cur.execute("SELECT pk_id,id,conversation_id,turn_id,kind,payload,result FROM media_jobs WHERE pk_id>%s "
                        "AND kind IN ('image_search','reference_discover') AND status='completed' AND is_deleted=0 ORDER BY pk_id LIMIT %s",(cursor,BATCH))
            jobs=cur.fetchall()
            if not jobs:break
            ids=[job['id'] for job in jobs];marks=','.join(['%s']*len(ids))
            cur.execute('SELECT discovery_job_id FROM research_selection_groups WHERE discovery_job_id IN ('+marks+') LIMIT %s',(*ids,BATCH*2))
            done={row['discovery_job_id'] for row in cur.fetchall()}
            cids=sorted({job['conversation_id'] for job in jobs});marks=','.join(['%s']*len(cids))
            cur.execute('SELECT id FROM conversations WHERE id IN ('+marks+') AND is_deleted=0 LIMIT %s',(*cids,BATCH))
            live={row['id'] for row in cur.fetchall()}
            for job in jobs:
                if job['id'] in done or job['conversation_id'] not in live:continue
                result=db.decode(job['result']) or {}
                if not isinstance(result,dict):raise RuntimeError('Unrecognized historical discovery result; keep maintenance active')
                projected=research.record_completion(cur,job,result)
                totals['groups_created']+=len(projected.get('research_groups',[]));totals['discovery_jobs']+=1
            cursor=jobs[-1]['pk_id']
    cursor=0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT id,gate_id,conversation_id,turn_id,revision,state,content,response FROM interaction_gates '
                        'WHERE id>%s AND is_deleted=0 ORDER BY id LIMIT %s',(cursor,BATCH))
            rows=cur.fetchall()
            if not rows:break
            for row in rows:
                content=db.decode(row['content']) or {}
                if content.get('research_group_id'):continue
                tokens=legacy_tokens(content)
                if not tokens:continue
                if row['state'] in {'pending','refreshing'}:
                    from shared.interactions import _terminal
                    _terminal(cur,row['conversation_id'],row,'expired',notify=False)
                    totals['active_cards_expired']+=1
                elif row['state'] in {'answered','declined'}:
                    response=db.decode(row['response']) or {}
                    if response.get('action') not in {'select','decline'}:continue
                    group=historical_group(cur,row['conversation_id'],tokens,content.get('media_modality'))
                    if group is None:
                        totals['decisions_need_review']+=1
                        continue
                    content['research_group_id']=group
                    research.decide(cur,row['conversation_id'],content,response['action'],response.get('selected_ids',[]),row['gate_id'],row['revision'])
                    totals['decisions_restored']+=1
            cursor=rows[-1]['id']
    # Offline full scan is intentionally separate from online indexed LIMIT 1.
    with db.connect() as connection,connection.cursor() as cur:
        cur.execute("SELECT conversation_id,COUNT(*) AS pending FROM research_selection_groups WHERE state='pending' AND is_deleted=0 "
                    'GROUP BY conversation_id HAVING COUNT(*)>%s LIMIT 1',(research.MAX_GROUPS,))
        if cur.fetchone():raise RuntimeError('Historical unresolved groups exceed the bounded protocol; keep maintenance active for exact review')
    return totals


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir',type=Path,required=True);args=parser.parse_args()
    with maintenance.offline():
        snapshot=maintenance.snapshot(args.backup_dir)
        result=apply()
        report=args.backup_dir/'research-selection-migration.json'
        report.write_text(json.dumps({**result,'backup_sha256':snapshot['file_sha256']})+'\n');report.chmod(0o600)
    print(json.dumps(result))


if __name__=='__main__':main()
