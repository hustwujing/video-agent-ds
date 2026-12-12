"""Bounded, read-only snapshot for the long-running continuous observation protocol."""

import argparse
from datetime import datetime,timezone
import json
from pathlib import Path

from shared import db
from shared.runtime_config import value
from shared.storage_budget import require_data_path


def iso(value):return value.isoformat() if value else None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recent-seconds',type=int,default=300)
    parser.add_argument('--events-per-conversation',type=int,default=80)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if not 30<=args.recent_seconds<=3600:raise ValueError('recent-seconds must be 30..3600')
    if not 10<=args.events_per_conversation<=200:raise ValueError('events-per-conversation must be 10..200')
    turn_limit=value('QUEUE_DIALOGUE_LIMIT')+value('CLUSTER_DIRECTOR_CONCURRENCY')+1
    media_limit=value('QUEUE_GENERATION_LIMIT')+value('QUEUE_EDITING_LIMIT')+value('MEDIA_ADMISSION_SLOTS')+1
    recent_limit=max(100,media_limit)
    with db.tx() as cur:
        cur.execute("SELECT id,conversation_id,source,status,created_at,sequence_id FROM turns FORCE INDEX(ix_turn_queue) "
                    "WHERE status IN ('queued','running') AND is_deleted=0 ORDER BY status,created_at,sequence_id LIMIT %s",(turn_limit,));turns=cur.fetchall()
        cur.execute("SELECT id,conversation_id,kind,status,phase,created_at,started_at,finished_at,next_at,queue_deadline,allocation_deadline,execution_deadline,mtime "
                    "FROM media_jobs FORCE INDEX(ix_media_claim) WHERE status IN ('queued','running') AND is_deleted=0 ORDER BY status,next_at,id LIMIT %s",(media_limit,));media=cur.fetchall()
        cur.execute("SELECT id,conversation_id,kind,status,phase,finished_at,mtime FROM media_jobs FORCE INDEX(ix_media_finished) "
                    "WHERE finished_at>=NOW(6)-INTERVAL %s SECOND AND is_deleted=0 ORDER BY finished_at DESC,id DESC LIMIT %s",
                    (args.recent_seconds,recent_limit));recent=cur.fetchall()
        if len(turns)>=turn_limit:raise RuntimeError('Active turn snapshot exceeds configured queue bounds')
        if len(media)>=media_limit:raise RuntimeError('Active media snapshot exceeds configured queue bounds')
        conversation_ids=list(dict.fromkeys([row['conversation_id'] for row in [*turns,*media,*recent]]))
        conversations={cid:{'conversation_id':cid,'turns':[],'media':[],'recent_terminal':[],'signals':[]} for cid in conversation_ids}
        for row in turns:
            conversations[row['conversation_id']]['turns'].append({**row,'created_at':iso(row['created_at'])})
        for row in media:
            item={**row}
            for key in ('created_at','started_at','finished_at','next_at','queue_deadline','mtime'):item[key]=iso(item.get(key))
            conversations[row['conversation_id']]['media'].append(item)
        for row in recent:
            item={**row,'finished_at':iso(row['finished_at']),'mtime':iso(row['mtime'])}
            conversations[row['conversation_id']]['recent_terminal'].append(item)
        for cid,item in conversations.items():
            cur.execute("SELECT seq,kind,turn_id,ref_type,ref_id,ctime FROM conversation_events FORCE INDEX(ix_event_live) "
                        "WHERE conversation_id=%s AND is_deleted=0 ORDER BY seq DESC LIMIT %s",(cid,args.events_per_conversation))
            events=cur.fetchall();item['latest_events']=[{**row,'ctime':iso(row['ctime'])} for row in reversed(events)]
            failures=[row for row in events if row['kind'] in {'turn.failed','job.failed'}]
            if failures:item['signals'].append({'code':'recent_terminal_failure','count':len(failures)})
            issues=[row for row in events if row['kind']=='job.issue']
            if issues:item['signals'].append({'code':'intermediate_execution_issue','count':len(issues)})
    report={'observed_at':datetime.now(timezone.utc).isoformat(),'active_turns':len(turns),'active_media':len(media),
        'recent_terminal_media':len(recent),'conversation_count':len(conversations),'conversations':list(conversations.values())}
    if args.output:
        target=args.output.resolve();require_data_path(target);target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text(json.dumps(report,ensure_ascii=False,default=str,indent=2)+'\n')
        print(json.dumps({key:report[key] for key in ('observed_at','active_turns','active_media','recent_terminal_media','conversation_count')},ensure_ascii=False))
    else:print(json.dumps(report,ensure_ascii=False,default=str))


if __name__=='__main__':main()
