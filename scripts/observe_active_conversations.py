"""Bounded, read-only snapshot for the long-running continuous observation protocol."""

import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import re

from shared import db
from shared.runtime_config import value
from shared.storage_budget import require_data_path


def iso(value):return value.isoformat() if value else None


TERMINAL={'completed','failed','cancelled','interrupted'}


def pending_ids(state,key,limit):
    ids=state.get(key,[])
    if (not isinstance(ids,list) or len(ids)>=limit or
            any(not isinstance(item,str) or not re.fullmatch('[0-9a-f]{32}',item) for item in ids)):
        raise RuntimeError('Continuous observation pending identities are corrupt or exceed bounds')
    return ids


def validate_reported(reported,limit):
    if (not isinstance(reported,dict) or len(reported)>limit or any(
            not re.fullmatch('[0-9a-f]{32}',key) or type(number) is not int or number<1
            for key,number in reported.items())):
        raise RuntimeError('Invalid terminal deduplication checkpoint')


def merge_terminals(active,new,previous,reported,archived_reported,pk,cursor,limit):
    validate_reported(reported,limit);validate_reported(archived_reported,limit)
    rows={row['id']:row for row in [*active,*new,*previous]}
    terminals=[row for row in rows.values() if row['status'] in TERMINAL and row['id'] not in reported]
    archived=[row for row in rows.values() if row['status'] not in TERMINAL and row.get('is_deleted') and row['id'] not in archived_reported]
    ahead={key:number for key,number in reported.items() if number>cursor}
    ahead.update({row['id']:row[pk] for row in terminals if row[pk]>cursor})
    archived_ahead={key:number for key,number in archived_reported.items() if number>cursor}
    archived_ahead.update({row['id']:row[pk] for row in archived if row[pk]>cursor})
    if len(ahead)>limit or len(archived_ahead)>limit:raise RuntimeError('Terminal deduplication exceeds observation bounds')
    return (terminals,[row['id'] for row in rows.values() if row['status'] not in TERMINAL and not row.get('is_deleted')],ahead,archived,archived_ahead)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recent-seconds',type=int,default=300)
    parser.add_argument('--events-per-conversation',type=int,default=80)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--state',type=Path,help='Private terminal cursor; defaults beside --output')
    args=parser.parse_args()
    if not 30<=args.recent_seconds<=3600:raise ValueError('recent-seconds must be 30..3600')
    if not 10<=args.events_per_conversation<=200:raise ValueError('events-per-conversation must be 10..200')
    turn_limit=value('QUEUE_DIALOGUE_LIMIT')+value('CLUSTER_DIRECTOR_CONCURRENCY')+1
    media_limit=sum(value('QUEUE_'+category+'_LIMIT') for category in ('GENERATION','EDITING','DISCOVERY'))+value('MEDIA_ADMISSION_SLOTS')+1
    recent_limit=max(100,media_limit);state_path=args.state or (args.output.parent/'cursor.json' if args.output else None)
    cursor=None;state={}
    if state_path and state_path.is_file():
        try:
            state=json.loads(state_path.read_text());cursor=int(state.get('last_terminal_media_pk',0))
        except (ValueError,TypeError,json.JSONDecodeError):raise RuntimeError('Continuous observation cursor is corrupt') from None
    watched_media=pending_ids(state,'pending_media',media_limit)
    watched_turns=pending_ids(state,'pending_turns',turn_limit)
    with db.connect() as connection,connection.cursor() as cur:
        cur.execute('SET SESSION MAX_EXECUTION_TIME=3000')
        cur.execute('SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        cur.execute("SELECT id,conversation_id,source,status,created_at,sequence_id FROM turns FORCE INDEX(ix_turn_queue) "
                    "WHERE status IN ('queued','running') AND is_deleted=0 ORDER BY status,created_at,sequence_id LIMIT %s",(turn_limit,));turns=cur.fetchall()
        cur.execute("SELECT id,conversation_id,kind,status,phase,created_at,started_at,finished_at,next_at,queue_deadline,allocation_deadline,execution_deadline,mtime "
                    "FROM media_jobs FORCE INDEX(ix_media_claim) WHERE status IN ('queued','running') AND is_deleted=0 ORDER BY status,next_at,id LIMIT %s",(media_limit,));media=cur.fetchall()
        if cursor is None:
            cur.execute("SELECT COALESCE(MIN(pk_id),0) first_pk FROM media_jobs FORCE INDEX(ix_media_finished) WHERE finished_at>=NOW(6)-INTERVAL %s SECOND AND is_deleted=0",
                        (args.recent_seconds,));first=cur.fetchone()['first_pk']
            if first:cursor=first-1
            else:
                cur.execute('SELECT pk_id AS last_pk FROM media_jobs FORCE INDEX(PRIMARY) WHERE is_deleted IN (0,1) ORDER BY pk_id DESC LIMIT 1')
                cursor=(cur.fetchone() or {'last_pk':0})['last_pk']
        # Advance over every created row and persist nonterminal identities.
        # Completion order is independent of auto-increment allocation order.
        cur.execute("SELECT pk_id,id,conversation_id,kind,status,phase,finished_at,mtime,is_deleted FROM media_jobs FORCE INDEX(PRIMARY) "
                    "WHERE pk_id>%s AND is_deleted IN (0,1) ORDER BY pk_id LIMIT %s",
                    (cursor,recent_limit+1));new_media=list(cur.fetchall())
        media_backlog=len(new_media)>recent_limit;new_media=new_media[:recent_limit]
        prior_media=[]
        if watched_media:
            cur.execute("SELECT pk_id,id,conversation_id,kind,status,phase,finished_at,mtime,is_deleted FROM media_jobs "
                        "WHERE id IN %s AND is_deleted IN (0,1) LIMIT %s",(tuple(watched_media),media_limit))
            prior_media=list(cur.fetchall())
        turn_cursor=state.get('last_turn_sequence')
        if turn_cursor is None:
            cur.execute('SELECT sequence_id FROM turns FORCE INDEX(PRIMARY) WHERE is_deleted IN (0,1) ORDER BY sequence_id DESC LIMIT %s',(turn_limit,))
            latest=cur.fetchall();turn_cursor=min((row['sequence_id'] for row in latest),default=1)-1
        if type(turn_cursor) is not int or turn_cursor<0:raise RuntimeError('Invalid director observation cursor')
        cur.execute("SELECT sequence_id,id,conversation_id,source,status,created_at,mtime,is_deleted FROM turns FORCE INDEX(PRIMARY) "
                    "WHERE sequence_id>%s AND is_deleted IN (0,1) ORDER BY sequence_id LIMIT %s",(turn_cursor,turn_limit+1))
        new_turns=list(cur.fetchall());turn_backlog=len(new_turns)>turn_limit;new_turns=new_turns[:turn_limit]
        prior_turns=[]
        if watched_turns:
            cur.execute("SELECT sequence_id,id,conversation_id,source,status,created_at,mtime,is_deleted FROM turns "
                        "WHERE id IN %s AND is_deleted IN (0,1) LIMIT %s",(tuple(watched_turns),turn_limit))
            prior_turns=list(cur.fetchall())
        next_cursor=max([cursor,*[row['pk_id'] for row in new_media]])
        next_turn_cursor=max([turn_cursor,*[row['sequence_id'] for row in new_turns]])
        recent,next_media,reported_media,archived_media,archived_reported_media=merge_terminals(media,new_media,prior_media,state.get('reported_media',{}),state.get('reported_archived_media',{}),'pk_id',next_cursor,media_limit)
        recent_turns,next_turns,reported_turns,archived_turns,archived_reported_turns=merge_terminals(turns,new_turns,prior_turns,state.get('reported_turns',{}),state.get('reported_archived_turns',{}),'sequence_id',next_turn_cursor,turn_limit)
        if len(turns)>=turn_limit:raise RuntimeError('Active turn snapshot exceeds configured queue bounds')
        if len(media)>=media_limit:raise RuntimeError('Active media snapshot exceeds configured queue bounds')
        if len(next_media)>=media_limit or len(next_turns)>=turn_limit:raise RuntimeError('Pending observation exceeds active queue bounds')
        conversation_ids=list(dict.fromkeys([row['conversation_id'] for row in [*turns,*media,*recent,*recent_turns]]))
        conversations={cid:{'conversation_id':cid,'turns':[],'media':[],'recent_terminal':[],'recent_terminal_turns':[],'signals':[]} for cid in conversation_ids}
        for row in turns:
            conversations[row['conversation_id']]['turns'].append({**row,'created_at':iso(row['created_at'])})
        for row in media:
            item={**row}
            for key in ('created_at','started_at','finished_at','next_at','queue_deadline','mtime'):item[key]=iso(item.get(key))
            conversations[row['conversation_id']]['media'].append(item)
        for row in recent:
            item={key:value for key,value in row.items() if key!='pk_id'};item.update(finished_at=iso(row['finished_at']),mtime=iso(row['mtime']))
            conversations[row['conversation_id']]['recent_terminal'].append(item)
        for row in recent_turns:
            conversations[row['conversation_id']]['recent_terminal_turns'].append({**row,'created_at':iso(row['created_at']),'mtime':iso(row['mtime'])})
        for cid,item in conversations.items():
            cur.execute("SELECT seq,kind,turn_id,ref_type,ref_id,ctime FROM conversation_events FORCE INDEX(ix_event_live) "
                        "WHERE conversation_id=%s AND is_deleted=0 ORDER BY seq DESC LIMIT %s",(cid,args.events_per_conversation))
            events=cur.fetchall();item['latest_events']=[{**row,'ctime':iso(row['ctime'])} for row in reversed(events)]
            failures=[row for row in events if row['kind'] in {'turn.failed','job.failed'}]
            if failures:item['signals'].append({'code':'recent_terminal_failure','count':len(failures)})
            issues=[row for row in events if row['kind']=='job.issue']
            if issues:item['signals'].append({'code':'intermediate_execution_issue','count':len(issues)})
        model_limit = value('DISCOVERY_MODEL_INFLIGHT_LIMIT')
        cur.execute("SELECT job_id,request_key,kind,state,is_deleted,ctime,mtime "
                    "FROM discovery_model_attempts FORCE INDEX(idx_discovery_pending) "
                    "WHERE state IN ('started','unknown') ORDER BY state,id LIMIT %s", (model_limit + 1,))
        pending_models = cur.fetchall()
        model_overflow = len(pending_models) > model_limit
        connection.rollback()
    report={'observed_at':datetime.now(timezone.utc).isoformat(),'active_turns':len(turns),'active_media':len(media),
        'pending_discovery_models': pending_models, 'discovery_model_capacity_exceeded': model_overflow,
        'new_terminal_media':len(recent),'new_failed_media':sum(row['status']=='failed' for row in recent),
        'new_terminal_turns':len(recent_turns),'new_failed_turns':sum(row['status'] in {'failed','interrupted'} for row in recent_turns),
        'new_archived_unfinished_media':len(archived_media),'new_archived_unfinished_turns':len(archived_turns),
        'archived_unfinished':{'media':archived_media,'turns':archived_turns},
        'turn_bootstrap':state.get('last_turn_sequence') is None,
        'media_backlog':media_backlog,'turn_backlog':turn_backlog,
        'conversation_count':len(conversations),'conversations':list(conversations.values())}
    if args.output:
        target=args.output.resolve();require_data_path(target);target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text(json.dumps(report,ensure_ascii=False,default=str,indent=2)+'\n')
        if state_path:
            state_target=state_path.resolve();require_data_path(state_target);state_target.parent.mkdir(parents=True,exist_ok=True)
            checkpoint={'version':2,'last_terminal_media_pk':next_cursor,
                        'last_turn_sequence':next_turn_cursor,'pending_media':next_media,'pending_turns':next_turns,
                        'reported_media':reported_media,'reported_turns':reported_turns,
                        'reported_archived_media':archived_reported_media,'reported_archived_turns':archived_reported_turns}
            temp=state_target.with_suffix(state_target.suffix+'.tmp');temp.write_text(json.dumps(checkpoint)+'\n');temp.replace(state_target)
        print(json.dumps({key:report[key] for key in ('observed_at','active_turns','active_media','new_terminal_media','new_failed_media','new_terminal_turns','new_failed_turns','new_archived_unfinished_media','new_archived_unfinished_turns','media_backlog','turn_backlog','conversation_count')},ensure_ascii=False))
    else:print(json.dumps(report,ensure_ascii=False,default=str))


if __name__=='__main__':main()
