"""Identical configuration produces independent package caches and status rows."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from shared import db,library_paths

CODE='''
import json,sys,os
from shared.library_paths import cache_root
from shared.material_cache import initialize
from shared.material_sync import Synchronizer,sync_lock
root=cache_root();initialize();sync=Synchronizer()
with sync_lock() as acquired:
 assert acquired
 sync.report('ready',revision=99887766)
 print(json.dumps({'root':str(root),'node':sync.node,'pid':os.getpid()}),flush=True)
 sys.stdin.readline()
sync.report('stopped',revision=99887766)
'''


def main():
    parent=library_paths.cache_root();child=os.fork()
    if child==0:os._exit(0 if library_paths.cache_root()!=parent else 1)
    _,result=os.waitpid(child,0);assert result==0,'prefork process reused parent cache identity'
    children=[];records=[]
    try:
        with tempfile.TemporaryDirectory(dir='.data/tmp') as temporary:
            env={**os.environ,'XIAOBAI_LIBRARY_CACHE_ROOT':str(Path(temporary).resolve()),'XIAOBAI_SERVICE':'dsh-worker','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}
            for _ in range(2):
                process=subprocess.Popen([sys.executable,'-c',CODE],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True);children.append(process);records.append(json.loads(process.stdout.readline()))
            assert records[0]['root']!=records[1]['root'] and records[0]['node']!=records[1]['node']
            (Path(records[0]['root'])/'only-first').touch();assert not (Path(records[1]['root'])/'only-first').exists()
            for record in records:assert (Path(record['root'])/'cache-state.sqlite').is_file()
            with db.tx() as cur:
                cur.execute('SELECT pid,service,state,revision FROM material_sync_status WHERE node IN (%s,%s)',tuple(record['node'] for record in records));rows=cur.fetchall()
                assert len(rows)==2 and {row['pid'] for row in rows}=={record['pid'] for record in records}
                assert all(row['service']=='dsh-worker' and row['state']=='ready' and row['revision']==99887766 for row in rows)
            for process in children:process.communicate('\n',timeout=10);assert process.returncode==0
        print('PASS: identical config, independent cache-state/package roots and separate PID/status heartbeats')
    finally:
        for process in children:
            if process.poll() is None:process.terminate();process.wait(timeout=10)
        if records:
            with db.tx() as cur:
                for record in records:cur.execute('UPDATE material_sync_status SET is_deleted=1 WHERE node=%s',(record['node'],))


if __name__=='__main__':main()
