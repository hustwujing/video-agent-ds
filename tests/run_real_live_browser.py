"""Run Chromium through the deployed Nginx/API/DSH stack and clean test identity."""

import json
import os
from pathlib import Path
import subprocess
import sys

from shared import db
import owned_case_cleanup


ROOT=Path(__file__).resolve().parents[1]


def main():
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('real browser flow requires explicit real-user authorization')
    env={**os.environ,
         'NODE_PATH':os.getenv('NODE_PATH',str(Path(os.environ['XIAOBAI_DATA'])/'browser-test/node_modules')),
         'CHROME_PATH':os.getenv('CHROME_PATH','/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')}
    result=setup=identity=None
    def records(stdout):
        nonlocal result,setup,identity
        if isinstance(stdout,bytes):stdout=stdout.decode('utf-8',errors='replace')
        for line in (stdout or '').splitlines():
            try:value=json.loads(line)
            except ValueError:continue
            if not isinstance(value,dict):continue
            if value.get('case')=='live_browser_identity':identity=value
            if value.get('case')=='live_browser_setup':setup=value
            if value.get('case')=='live_browser_user_flow':result=value
    try:
        try:
            run=subprocess.run(['node',str(ROOT/'tests/check_live_browser_user_flow.cjs')],cwd=ROOT,env=env,text=True,capture_output=True,timeout=240)
        except subprocess.TimeoutExpired as error:
            records(error.stdout)
            raise
        records(run.stdout)
        if run.returncode:raise RuntimeError((run.stdout+'\n'+run.stderr)[-8000:])
        if not result or result.get('passed') is not True:raise RuntimeError('Chromium did not emit a valid result')
    finally:
        original_failure=sys.exc_info()[0] is not None
        cleanup={'cleanup_complete':False,'reason':'child_identity_incomplete','conversation_id':None}
        # Never enumerate an account's conversations or invent a missing child cid.
        if (identity and setup and result and identity.get('username')==setup.get('username')==result.get('username')
                and setup.get('conversation_id')==result.get('conversation_id')
                and result.get('session_revoked') is True):
            username=result['username'];cid=result['conversation_id']
            if (isinstance(username,str) and username.startswith('real-browser-') and len(username)<=64
                    and isinstance(cid,str) and owned_case_cleanup.ID.fullmatch(cid)):
                try:
                    with db.tx() as cur:
                        cur.execute('SELECT id FROM accounts WHERE username=%s',(username,));row=cur.fetchone()
                    if row:
                        cleanup=owned_case_cleanup.finish({'uid':row['id'],'cid':cid,'username':username},session_revoked=True)
                except Exception as error:
                    cleanup={**cleanup,'reason':'cleanup_unknown','error_type':type(error).__name__}
        if result:
            result['cleanup_complete']=cleanup['cleanup_complete']
            result['passed']=bool(result.get('passed') and cleanup['cleanup_complete'] and not original_failure)
            print(json.dumps(result,ensure_ascii=False),flush=True)
        owned_case_cleanup.report(cleanup,original_failure=original_failure)


if __name__=='__main__':main()
