"""Real UI with durable original requests and exact owned cleanup after success."""
import json
import os
from pathlib import Path
import sys

from shared import db
import owned_case_cleanup
from browser_case_evidence import BrowserRun, write_new

ROOT=Path(__file__).resolve().parents[1]


def verify_browser(capture, result, receipt):
    from types import SimpleNamespace
    if (result.get('turn_status') != 'completed' or result.get('reply_reloaded') is not True
            or not result.get('session_revoked') or receipt.get('cleanup_complete') is not True):
        raise ValueError('Missing completed browser turn, restored reply or logout')
    owner = SimpleNamespace(cid=result['conversation_id'],last_turn_id=result['turn_id'])
    refs = {key:capture.phase(owner,key,**fields) for key,fields in (
        ('submission',dict(submit_count=1)), ('execution',dict(result_count=1)),
        ('delivery',dict(result_count=result['visible_chars'])), ('cleanup',dict(matched_count=1)))}
    capture.finish_help(owner,receipt,refs)
    receipt.update(process_acceptance='passed' if receipt['passed'] else 'needs_review',
                   turn_status='completed',reply_reloaded=True)


def main(*, capture=None, output=None):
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
        audit_failure=None
        if capture and receipt['passed']:
            try:
                verify_browser(capture,result,receipt)
            except Exception as error:
                receipt.update(passed=False,process_error_type=type(error).__name__)
                audit_failure=error
        try:
            write_new(evidence.directory/'result.json',receipt)
            if output:
                write_new(output,receipt)
        except BaseException as error:
            receipt['passed']=False;receipt['evidence_save_error']=type(error).__name__
            if failure is None and audit_failure is None:
                print(json.dumps(receipt,ensure_ascii=False),flush=True)
                raise
            (failure or audit_failure).add_note('Browser final evidence save failed: '+type(error).__name__)
        print(json.dumps(receipt,ensure_ascii=False),flush=True)
        owned_case_cleanup.report(cleanup,original_failure=failure is not None)
        if audit_failure:
            raise audit_failure


def cli():
    import argparse
    from real_edit_acceptance import log_argument
    from user_help_acceptance import HelpCapture
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path)
    parser.add_argument('--process-log',action='append',default=[])
    args=parser.parse_args()
    if args.output and args.output.exists() or args.process_log and not args.output:
        parser.error('Process capture requires a new output path')
    audit=None
    if args.process_log:
        audit=HelpCapture([log_argument(item) for item in args.process_log],
                          args.output.with_suffix('.process'),'live_browser_user_flow')
        audit.preflight()
    try:
        main(capture=audit,output=args.output)
    finally:
        if audit and not audit.finished:
            original=sys.exc_info()[1]
            try:
                audit.capture.finish(directory=audit.directory)
            except Exception as error:
                if original is None:
                    raise
                original.add_note('Process capture failed: '+type(error).__name__)


if __name__=='__main__':cli()
