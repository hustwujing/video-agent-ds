"""Real SQL: expired queues bypass owner/sandbox limits without executing work."""
from contextlib import contextmanager
from unittest.mock import patch
from shared import db,media
from shared.admission import Overloaded
from shared.errors import from_exception


def main():
    uid,cid,running,expired=(db.ident() for _ in range(4))
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'expiry-'+uid[:12]))
        cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'expiry fixture',%s)",(cid,uid,cid))
        cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease_until) VALUES(%s,%s,%s,%s,'','run_generation',%s,'{}','running','await_provider',NOW(6)+INTERVAL 1 HOUR)",(running,cid,uid,db.ident(),db.fingerprint(running)))
        cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at,next_at) VALUES(%s,%s,%s,%s,'','edit_script',%s,'{}',NOW(6)-INTERVAL 2 DAY,NOW(6)+INTERVAL 1 HOUR)",(expired,cid,uid,db.ident(),db.fingerprint(expired)))
        original=cur.execute
        def execute(sql,args=None):
            if sql.endswith('FOR UPDATE OF j SKIP LOCKED'):
                assert 'WHERE j.is_deleted=0 AND j.status IN' in sql
                sql=sql.replace("WHERE j.is_deleted=0 AND j.status IN",'WHERE j.conversation_id=%s AND j.is_deleted=0 AND j.status IN',1)
                args=(cid,*args)
            return original(sql,args)
        @contextmanager
        def borrowed():yield cur
        with patch.object(cur,'execute',execute),patch('shared.db.tx',borrowed):
            assert media.claim('editing',admission=True) is None
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(expired,));assert cur.fetchone()['status']=='failed'
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(running,));assert cur.fetchone()['status']=='running'
        for personal in (False,True):
            failure=from_exception(Overloaded(personal));assert failure.phase=='admission' and failure.code in {'queue_busy','queue_owner_full'}
        for table in ('conversation_events','turns','media_jobs'):cur.execute('DELETE FROM '+table+' WHERE conversation_id=%s',(cid,))
        cur.execute('DELETE FROM conversations WHERE id=%s',(cid,));cur.execute('DELETE FROM accounts WHERE id=%s',(uid,))
    print('PASS: expired future-scheduled queue retires despite busy owner, active generation untouched; overload is admission, not service failure')


if __name__=='__main__':main()
