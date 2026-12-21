"""Real SQL: expired queues bypass owner/sandbox limits without executing work."""
from contextlib import contextmanager
from unittest.mock import patch
from shared import db,media,media_queue
from shared.admission import Overloaded
from shared.errors import from_exception


def main():
    uid,cid,running,expired=(db.ident() for _ in range(4))
    class Rollback(Exception):pass
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'expiry-'+uid[:12]))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'expiry fixture',%s)",(cid,uid,cid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease_until) VALUES(%s,%s,%s,%s,'','run_generation',%s,'{}','running','await_provider',NOW(6)+INTERVAL 1 HOUR)",(running,cid,uid,db.ident(),db.fingerprint(running)))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at,next_at,queue_deadline) VALUES(%s,%s,%s,%s,'','edit_script',%s,'{}',NOW(6)-INTERVAL 2 DAY,NOW(6)+INTERVAL 1 HOUR,NOW(6)-INTERVAL 1 DAY)",(expired,cid,uid,db.ident(),db.fingerprint(expired)))
            for job_id in (running,expired):
                cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(job_id,))
                media_queue.enqueue(cur,cur.fetchone())
            @contextmanager
            def borrowed():yield cur
            with patch('shared.db.tx',borrowed):
                assert media.claim('editing',admission=True) is None
                cur.execute('SELECT status FROM media_jobs WHERE id=%s',(expired,));assert cur.fetchone()['status']=='failed'
                cur.execute('SELECT status FROM media_jobs WHERE id=%s',(running,));assert cur.fetchone()['status']=='running'
            for personal in (False,True):
                failure=from_exception(Overloaded(personal));assert failure.phase=='admission' and failure.code in {'queue_busy','queue_owner_full'}
            raise Rollback()
    except Rollback:pass
    print('PASS: expired future-scheduled queue retires despite busy owner, active generation untouched; overload is admission, not service failure')


if __name__=='__main__':main()
