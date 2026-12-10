"""Real SQL validates two conversations per account without overlapping one conversation."""
from contextlib import contextmanager
import os
from unittest.mock import patch
from shared import db,turns


def main():
    os.environ['XIAOBAI_QUEUE_OWNER_LIMIT']='100'
    owner=db.ident();cids=[db.ident() for _ in range(3)]
    value=turns.value
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(owner,'owner-limit-'+owner[:10]))
        for cid in cids:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'owner limit',%s)",(cid,owner,cid))
            for _ in range(2):
                tid=db.ident();db.enqueue(cur,cid,'user:'+tid,'user',{})
        original=cur.execute
        def execute(sql,args=None):
            if sql.endswith('FOR UPDATE OF c SKIP LOCKED'):
                assert 'WHERE (c.lease_until' in sql
                sql=sql.replace('WHERE (c.lease_until','WHERE c.owner_id=%s AND (c.lease_until',1);args=(owner,*(args or ()))
            return original(sql,args)
        @contextmanager
        def borrowed():yield cur
        with patch.object(cur,'execute',execute),patch('shared.turns.tx',borrowed),patch('shared.turns.value',side_effect=lambda n:10000 if n=='CLUSTER_DIRECTOR_CONCURRENCY' else 2 if n=='DIRECTOR_OWNER_CONCURRENCY' else value(n)):
            a,ta=turns.claim();b,tb=turns.claim()
            assert a['id']!=b['id'];assert turns.claim() is None
            waiting=next(cid for cid in cids if cid not in {a['id'],b['id']})
            cur.execute("UPDATE turns SET created_at=NOW(6)-INTERVAL 2 DAY,source='approval' WHERE conversation_id=%s ORDER BY sequence_id LIMIT 1",(waiting,))
            cur.execute("UPDATE director_conversation_queue SET deadline=NOW(6)-INTERVAL 1 SECOND WHERE conversation_id=%s AND state='ready'",(waiting,))
            assert turns.claim() is None
            cur.execute("SELECT COUNT(*) AS n FROM turns WHERE conversation_id=%s AND status='failed'",(waiting,))
            assert cur.fetchone()['n']==1,'expired approval remained blocked by owner quota'
            cur.execute("SELECT COUNT(*) AS n FROM turns WHERE id IN (%s,%s) AND status='running'",(ta['id'],tb['id']))
            assert cur.fetchone()['n']==2,'expiry interrupted active conversations'
            assert turns.claim() is None
            turns.finish(a,ta,checkpoint={'saved':'first'})
            c,tc=turns.claim();assert c['id']!=b['id']
            turns.finish(b,tb);turns.finish(c,tc)
        for cid in cids:
            cur.execute('DELETE FROM conversation_events WHERE conversation_id=%s',(cid,));cur.execute('DELETE FROM turns WHERE conversation_id=%s',(cid,));cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
        cur.execute('DELETE FROM owner_dispatch WHERE owner_id=%s',(owner,));cur.execute('DELETE FROM accounts WHERE id=%s',(owner,))
    print('PASS: same account runs two distinct conversations, third waits, same conversation stays serial, expired approval bypasses owner quota, released slot resumes work')


if __name__=='__main__':main()
