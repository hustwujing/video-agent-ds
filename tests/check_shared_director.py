"""Exercise the actual director execution path and SQL checkpoint with a local model."""
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

from model_stub import Model
from check_shared_runtime import Store
from shared import db,director_queue
from mcp import Bridge, Handler
from shared_runtime import Pool

spec=importlib.util.spec_from_file_location('director_execution',Path(__file__).resolve().parents[1]/'dsh-worker/main.py')
worker=importlib.util.module_from_spec(spec); spec.loader.exec_module(worker)


def main():
    model=ThreadingHTTPServer(('127.0.0.1',0),Model)
    threading.Thread(target=model.serve_forever,daemon=True).start()
    owner=db.ident(); cids=[db.ident() for _ in range(4)]
    store=Store()
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')",(owner,'shared-worker-'+owner[:10]))
        for cid in cids:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES (%s,%s,'shared worker check',%s)",
                        (cid,owner,'session-'+cid))
    try:
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ,{
            'DEEPSEEK_BASE_URL':f'http://127.0.0.1:{model.server_port}','DEEPSEEK_API_KEY':'local-stub-only',
            'XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'100','XIAOBAI_DIRECTOR_OWNER_CONCURRENCY':'100'}), \
            patch.object(worker,'ObjectStore',return_value=store):
            root=Path(temp)
            with Bridge(str(root/'mcp.sock'),Handler) as bridge:
                pool=Pool(root,str(root/'mcp.sock'))
                try:
                    pool.ensure(); pid=pool.harness.client._proc.pid
                    def run(cid):
                        lease=db.ident(); tid=db.ident()
                        with db.tx() as cur:
                            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,owner_id) SELECT %s,%s,%s,'user',%s,c.owner_id FROM conversations c WHERE c.id=%s",(tid,cid,tid,db.encode({'text':'conversation-anchor report-progress'}),cid))
                            cur.execute('SELECT * FROM turns WHERE id=%s',(tid,));pending=cur.fetchone();director_queue.enqueue(cur,cid,owner,pending)
                            account=director_queue.owner(cur,owner,lock=True)
                            cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE',(cid,));queue=cur.fetchone()
                            cur.execute('SELECT NOW(6)+INTERVAL 1 HOUR AS lease_until');lease_until=cur.fetchone()['lease_until']
                            assert director_queue.start(cur,account,queue,lease,lease_until)
                            cur.execute("UPDATE conversations SET lease=%s,lease_until=%s,director_turn_id=%s WHERE id=%s",(lease,lease_until,tid,cid))
                            cur.execute("UPDATE turns SET status='running' WHERE id=%s",(tid,))
                            cur.execute('SELECT * FROM conversations WHERE id=%s',(cid,)); conversation=cur.fetchone()
                            cur.execute('SELECT * FROM turns WHERE id=%s',(tid,)); turn=cur.fetchone()
                        worker.execute(pool.turn(conversation),bridge,conversation,turn)
                        with db.tx() as cur:
                            cur.execute('SELECT status FROM turns WHERE id=%s',(tid,))
                            assert cur.fetchone()['status']=='completed'
                            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s',(cid,))
                            assert db.decode(cur.fetchone()['checkpoint'])
                            cur.execute("SELECT kind,payload FROM conversation_events WHERE conversation_id=%s AND turn_id=%s",(cid,tid))
                            events=cur.fetchall()
                            assert any(e['kind']=='assistant.message' for e in events)
                            assert any(e['kind']=='turn.progress' and db.decode(e['payload']).get('message')=='正在梳理你的需求' for e in events)
                        assert pool.harness.client._proc.pid==pid
                    with ThreadPoolExecutor(max_workers=4) as executor:
                        list(executor.map(run,cids)); list(executor.map(run,cids))
                    assert pool.harness.client._request_raw('xiaobai/capabilities')['sessions']==[]
                    print('PASS: actual director runs four conversations, restores SQL checkpoints, routes real progress tools, releases sessions and preserves native PID')
                finally: pool.close()
    finally:
        with db.tx() as cur:
            for cid in cids:
                cur.execute('DELETE FROM conversation_events WHERE conversation_id=%s',(cid,))
                cur.execute('DELETE FROM turns WHERE conversation_id=%s',(cid,))
                cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
            cur.execute('DELETE FROM accounts WHERE id=%s',(owner,))
        model.shutdown(); model.server_close()


if __name__=='__main__': main()
