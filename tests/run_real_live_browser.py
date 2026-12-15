"""Real UI with durable original requests and exact owned cleanup after success."""
import json
import os
from pathlib import Path
import sys

from shared import db
import owned_case_cleanup
from browser_case_evidence import BrowserRun, write_new

ROOT=Path(__file__).resolve().parents[1]


def main():
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':
        raise RuntimeError('real browser flow requires explicit real-user authorization')
    evidence=BrowserRun()
    env=evidence.environment({**os.environ,
        'NODE_PATH':os.getenv('NODE_PATH',str(Path(os.environ['XIAOBAI_DATA'])/'browser-test/node_modules')),
        'CHROME_PATH':os.getenv('CHROME_PATH','/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')})
    print(json.dumps({'event':'real_case.journal','path':str(evidence.directory/'intent.json')}),flush=True)
    result=None;failure=None
    try:
        child=evidence.capture(['node',str(ROOT/'tests/check_live_browser_user_flow.cjs')],cwd=ROOT,env=env,timeout=240)
        if child.returncode:
            raise RuntimeError('Original browser child failed; inspect bounded private evidence without replay')
        result=evidence.verified(child.stdout)
    except BaseException as error:
        failure=error
        raise
    finally:
        cleanup={'cleanup_complete':False,'reason':'original_browser_unconfirmed','conversation_id':None}
        # Failed/unknown requests never trigger inferred cleanup or another mutation.
        if failure is None and result is not None:
            try:
                with db.tx() as cur:
                    cur.execute('SELECT id FROM accounts WHERE username=%s',(result['username'],));row=cur.fetchone()
                if row:
                    cleanup=owned_case_cleanup.finish({'uid':row['id'],'cid':result['conversation_id'],
                                                       'username':result['username']},session_revoked=True)
            except Exception as error:
                cleanup={**cleanup,'reason':'cleanup_unknown','error_type':type(error).__name__}
        receipt={'case':'live_browser_user_flow','passed':bool(result and cleanup['cleanup_complete'] and failure is None),
                 'business_passed':bool(result),'cleanup_complete':cleanup['cleanup_complete'],
                 'cleanup':cleanup,'evidence_directory':str(evidence.directory),
                 'nonce':evidence.intent['nonce'],'process_acceptance':'needs_review; requires original role logs and tool routing'}
        if result:
            receipt.update({key:result[key] for key in ('username','conversation_id','turn_id','visible_chars','session_revoked')})
        if failure: receipt['error_type']=type(failure).__name__
        try:
            write_new(evidence.directory/'result.json',receipt)
        except BaseException as error:
            receipt['passed']=False;receipt['evidence_save_error']=type(error).__name__
            if failure is None:
                print(json.dumps(receipt,ensure_ascii=False),flush=True)
                raise
            failure.add_note('Browser final evidence save failed: '+type(error).__name__)
        print(json.dumps(receipt,ensure_ascii=False),flush=True)
        owned_case_cleanup.report(cleanup,original_failure=failure is not None)


if __name__=='__main__':main()
