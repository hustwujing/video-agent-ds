"""Build the 100k-scale director queue projection without joining runtime tables."""

from collections import defaultdict
from datetime import timedelta

from shared import db
from shared.director_queue import EXTERNAL
from shared.runtime_config import value
from shared.settings import ROOT
from shared import maintenance
from shared.settings import DATA
import time


def install_schema(cur):
    for statement in (ROOT/'shared/schema.sql').read_text().split(';'):
        if statement.strip():cur.execute(statement)


def batches(values,size=500):
    values=list(values)
    for index in range(0,len(values),size):yield values[index:index+size]


def rebuild():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:install_schema(cur)
    with db.tx() as cur:
        heads={};cursor=0;page=value('LIBRARY_INDEX_BUILD_PAGE_SIZE')
        while True:
            cur.execute('SELECT sequence_id,id,conversation_id,owner_id,source,status,created_at FROM turns WHERE sequence_id>%s ORDER BY sequence_id LIMIT %s',(cursor,page));rows=cur.fetchall()
            if not rows:break
            for row in rows:
                if row['status'] in {'queued','running'} and row['conversation_id'] not in heads:heads[row['conversation_id']]=row
            cursor=rows[-1]['sequence_id']
        conversations={}
        for batch in batches(heads):
            marks=','.join(['%s']*len(batch));cur.execute('SELECT id,owner_id,lease,director_turn_id,lease_until FROM conversations WHERE id IN ('+marks+')',batch)
            conversations.update({row['id']:row for row in cur.fetchall()})
        owners=defaultdict(lambda:{'ready':0,'running':0})
        # Rebuild derived rows atomically, including partial and tombstone-only
        # states. Authority rows (turns/conversations/events) are never rewritten.
        cur.execute("UPDATE director_conversation_queue SET is_deleted=1,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE is_deleted=0")
        cur.execute("UPDATE director_owner_queue SET ready_count=0,running_count=0,eligible=0,is_deleted=1,mtime=NOW(6) WHERE is_deleted=0")
        for cid,turn in heads.items():
            conversation=conversations.get(cid)
            if not conversation or turn['owner_id']!=conversation['owner_id']:
                raise RuntimeError('Missing or mismatched conversation authority; projection rolled back')
            running=turn['status']=='running' and conversation['director_turn_id']==turn['id'] and conversation['lease'] and conversation['lease_until']
            state='running' if running else 'ready';deadline=turn['created_at']+timedelta(seconds=value('QUEUE_MAX_WAIT_SECONDS')) if turn['source'] in EXTERNAL else None
            cur.execute('INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,state,deadline,lease_token,lease_until) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) '
                        'ON DUPLICATE KEY UPDATE owner_id=VALUES(owner_id),head_turn_id=VALUES(head_turn_id),head_sequence_id=VALUES(head_sequence_id),state=VALUES(state),deadline=VALUES(deadline),lease_token=VALUES(lease_token),lease_until=VALUES(lease_until),is_deleted=0,mtime=NOW(6)',
                        (cid,conversation['owner_id'],turn['id'],turn['sequence_id'],state,deadline,conversation['lease'] if running else None,conversation['lease_until'] if running else None))
            owners[conversation['owner_id']]['running' if running else 'ready']+=1
        dispatch={}
        for batch in batches(owners):
            marks=','.join(['%s']*len(batch));cur.execute('SELECT owner_id,last_started FROM owner_dispatch WHERE owner_id IN ('+marks+')',batch)
            dispatch.update({row['owner_id']:row['last_started'] for row in cur.fetchall()})
        for owner_id,count in owners.items():
            cur.execute('INSERT INTO director_owner_queue(owner_id,ready_count,running_count,eligible,last_started) VALUES(%s,%s,%s,%s,COALESCE(%s,\'1970-01-01\')) '
                        'ON DUPLICATE KEY UPDATE ready_count=VALUES(ready_count),running_count=VALUES(running_count),eligible=VALUES(eligible),last_started=VALUES(last_started),is_deleted=0,mtime=NOW(6)',
                        (owner_id,count['ready'],count['running'],int(count['ready']>0 and count['running']<value('DIRECTOR_OWNER_CONCURRENCY')),dispatch.get(owner_id)))
        running=sum(count['running'] for count in owners.values())
        cur.execute("UPDATE director_queue_usage SET running_count=%s,mtime=NOW(6) WHERE scope_key='global' AND is_deleted=0",(running,))
        cur.execute('SELECT COALESCE(SUM(ready_count),0) AS ready,COALESCE(SUM(running_count),0) AS running FROM director_owner_queue WHERE is_deleted=0');totals=cur.fetchone()
        if totals['ready']+totals['running']!=len(heads) or totals['running']!=running:raise RuntimeError('Director projection count mismatch')
    print('Director projection migrated:',len(heads),'active conversations,',running,'running')


def main():
    with maintenance.offline():
        backup=DATA/'maintenance'/('director-'+str(time.time_ns()))
        maintenance.snapshot(backup)
        rebuild()
        print('Data backup:',backup)


if __name__=='__main__':main()
