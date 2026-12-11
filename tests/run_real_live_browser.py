"""Run Chromium through the deployed Nginx/API/DSH stack and clean test identity."""

import json
import os
from pathlib import Path
import subprocess

from shared import conversation_deletion,db


ROOT=Path(__file__).resolve().parents[1]


def main():
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('real browser flow requires explicit real-user authorization')
    env={**os.environ,
         'NODE_PATH':os.getenv('NODE_PATH',str(Path(os.environ['XIAOBAI_DATA'])/'browser-test/node_modules')),
         'CHROME_PATH':os.getenv('CHROME_PATH','/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')}
    result=setup=identity=None
    try:
        run=subprocess.run(['node',str(ROOT/'tests/check_live_browser_user_flow.cjs')],cwd=ROOT,env=env,text=True,capture_output=True,timeout=240)
        for line in run.stdout.splitlines():
            try:value=json.loads(line)
            except ValueError:continue
            if value.get('case')=='live_browser_identity':identity=value
            if value.get('case')=='live_browser_setup':setup=value
            if value.get('case')=='live_browser_user_flow':result=value
        if run.returncode:raise RuntimeError((run.stdout+'\n'+run.stderr)[-8000:])
        if not result or result.get('passed') is not True:raise RuntimeError('Chromium did not emit a valid result')
        print(json.dumps(result,ensure_ascii=False),flush=True)
    finally:
        username=(result or setup or identity or {}).get('username')
        if username:
            with db.tx() as cur:
                cur.execute('SELECT id FROM accounts WHERE username=%s',(username,));row=cur.fetchone()
            if row:
                with db.tx() as cur:
                    cur.execute("SELECT id FROM conversations WHERE owner_id=%s AND is_deleted=0",(row['id'],));conversations=cur.fetchall()
                    for conversation in conversations:
                        cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting',lease=NULL,lease_until=NULL,director_turn_id=NULL WHERE id=%s",(conversation['id'],))
                        conversation_deletion.enqueue(cur,conversation['id'])
                for _ in range(100):
                    if not conversation_deletion.process_one():break
                with db.tx() as cur:
                    cur.execute('UPDATE login_sessions SET is_deleted=1,mtime=NOW(6) WHERE owner_id=%s',(row['id'],))
                    cur.execute('UPDATE accounts SET is_deleted=1,mtime=NOW(6) WHERE id=%s',(row['id'],))


if __name__=='__main__':main()
