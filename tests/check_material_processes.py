"""Identical configuration produces independent caches and per-process status."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from shared import db,material_sync,library_paths
from unittest.mock import patch

CODE='''
import json,sys,os
from shared.library_paths import cache_root
from shared.material_sync import Synchronizer,sync_lock
root=cache_root();root.mkdir(parents=True);release=root/'releases'/'v1';release.mkdir(parents=True)
(release/'.release.json').write_text('{"revision":99887766}');(release/'.lease').touch();(root/'current').symlink_to(release)
sync=Synchronizer()
with sync_lock() as acquired:
 assert acquired
 sync.report('ready')
 print(json.dumps({'root':str(root),'node':sync.node,'pid':os.getpid()}),flush=True)
 sys.stdin.readline()
sync.report('stopped')
'''


def main():
    parent_root=library_paths.cache_root()
    child=os.fork()
    if child==0:os._exit(0 if library_paths.cache_root()!=parent_root else 1)
    _,result=os.waitpid(child,0);assert result==0,'prefork service reused parent cache identity'
    children=[];records=[];jid=db.ident()
    try:
        with tempfile.TemporaryDirectory(dir='.data/tmp') as tmp:
            env={**os.environ,'XIAOBAI_LIBRARY_CACHE_ROOT':str(Path(tmp).resolve()),'XIAOBAI_SERVICE':'dsh-worker','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}
            for _ in range(2):
                process=subprocess.Popen([sys.executable,'-c',CODE],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
                children.append(process);records.append(json.loads(process.stdout.readline()))
            assert records[0]['root']!=records[1]['root'] and records[0]['node']!=records[1]['node']
            (Path(records[0]['root'])/'only-first').touch()
            assert not (Path(records[1]['root'])/'only-first').exists()
            with db.tx() as cur:
                cur.execute('SELECT pid,service,state FROM material_sync_status WHERE node IN (%s,%s)',tuple(r['node'] for r in records))
                rows=cur.fetchall();assert len(rows)==2 and {r['pid'] for r in rows}=={r['pid'] for r in records}
                assert all(r['service']=='dsh-worker' and r['state']=='ready' for r in rows)
            for process in children:process.communicate('\n',timeout=10);assert process.returncode==0
            with db.tx() as cur:
                cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until) VALUES(%s,%s,%s,%s,'','video_read',%s,'{}','running','await_sandbox',%s,NOW(6)+INTERVAL 1 HOUR)",(jid,db.ident(),db.ident(),db.ident(),db.fingerprint(jid),db.ident()))
                cur.execute("INSERT INTO material_task_refs VALUES('media',%s,99887766,NOW(6))",(jid,))
            with patch.dict(os.environ,{'XIAOBAI_LIBRARY_CACHE_ROOT':str(Path(tmp).resolve())}):
                material_sync.collect_abandoned();assert all(Path(r['root']).exists() for r in records),'dead process cache lost active task reference'
                with db.tx() as cur:cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s",(jid,))
                material_sync.collect_abandoned();assert all(not Path(r['root']).exists() for r in records),'unreferenced dead process cache was not reclaimed'
        print('PASS: identical config, two independent process caches/locks, separate PID/service heartbeats, no shared files')
    finally:
        for process in children:
            if process.poll() is None:process.terminate();process.wait(timeout=10)
        with db.tx() as cur:
            cur.execute('DELETE FROM material_task_refs WHERE task_id=%s',(jid,));cur.execute('DELETE FROM media_jobs WHERE id=%s',(jid,))
            for row in records:cur.execute('DELETE FROM material_sync_status WHERE node=%s',(row['node'],))


if __name__=='__main__':main()
