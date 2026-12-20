"""Offline fixture contracts: real Node/files/signals; no browser, cloud, or SQL."""
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import browser_case_evidence as evidence
import run_real_live_browser as entry

ROOT=Path(__file__).resolve().parents[1]
JS=ROOT/'tests/browser_case_journal.cjs'
SUCCESS=r'''
const {BrowserJournal}=require(process.argv[1]);
const j=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
const cid='a'.repeat(32),turn='b'.repeat(32),request='12345678-1234-4567-89ab-123456789abc';
function response(record,status,body){const raw=Buffer.from(JSON.stringify(body));record.response_bytes=raw.length;record.response_sha256=require('node:crypto').createHash('sha256').update(raw).digest('hex');j.resolve(record,status,body)}
function call(method,path,body,status,reply){const r=j.begin(method,j.api+path,body?JSON.stringify(body):'');response(r,status,reply);return r}
call('POST','register',{username:j.initial.username,password:j.initial.password},201,{username:j.initial.username});
call('POST','conversations',{},201,{id:cid});
const original={text:'hello',asset_ids:[],request_id:request};
call('POST',`conversations/${cid}/messages`,original,503,{waiting:true});
call('POST',`conversations/${cid}/messages`,original,202,{turn_id:turn});
call('DELETE',`conversations/${cid}`,null,200,{ok:true});
call('POST','logout',null,200,{ok:true});j.complete(10);
console.log(JSON.stringify({case:'live_browser_identity',username:j.initial.username,nonce:j.state.nonce}));
console.log(JSON.stringify({case:'live_browser_setup',username:j.initial.username,nonce:j.state.nonce,conversation_id:cid}));
console.log(JSON.stringify({case:'live_browser_user_flow',username:j.initial.username,nonce:j.state.nonce,conversation_id:cid,turn_id:turn,passed:true,session_revoked:true,visible_chars:10}));
'''


class BrowserCaseSafety(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=ROOT/'.data');self.addCleanup(self.tmp.cleanup)
        self.directory=Path(self.tmp.name)
        self.enterContext(patch.object(evidence,'DATA',self.directory))
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_DATA':str(self.directory),'XIAOBAI_RUN_REAL_USER_CHAOS':'1',
                                               'XIAOBAI_REAL_BROWSER_URL':'http://127.0.0.1/updream-video-agent-ds/'}))
        self.enterContext(patch.object(entry.db,'tx',side_effect=AssertionError('No SQL in offline test')))
        self.stdout=self.enterContext(redirect_stdout(io.StringIO()))

    def node(self,run,script):
        return subprocess.run(['node','-e',script,str(JS)],env=run.environment(os.environ),capture_output=True,text=True,timeout=8,check=True)

    def success(self):
        run=evidence.BrowserRun();result=self.node(run,SUCCESS);return run,result

    def test_browser_proof_requires_terminal_receipt_and_same_reply(self):
        from unittest.mock import Mock
        capture=Mock()
        result=dict(conversation_id='a'*32,turn_id='b'*32,session_revoked=True,
                    turn_status='completed',reply_reloaded=True,visible_chars=22)
        receipt=dict(passed=True,cleanup_complete=True)
        for field,value in [('session_revoked',False),('turn_status','running'),('reply_reloaded',False)]:
            with self.assertRaises(ValueError):
                entry.verify_browser(capture,dict(result,**{field:value}),receipt)
        with self.assertRaises(ValueError):
            entry.verify_browser(capture,result,dict(receipt,cleanup_complete=False))
        capture.finish_help.assert_not_called()
        entry.verify_browser(capture,result,receipt)
        owner,_,refs=capture.finish_help.call_args.args
        self.assertEqual(owner.last_turn_id,result['turn_id'])
        self.assertEqual(set(refs),{'submission','execution','delivery','cleanup'})

    def test_original_intent_is_private_exclusive_and_not_emitted(self):
        with patch.object(evidence,'sync',wraps=evidence.sync) as sync:
            run=evidence.BrowserRun()
        self.assertIn(self.directory,[call.args[0] for call in sync.call_args_list])
        self.assertIn(run.directory.parent,[call.args[0] for call in sync.call_args_list])
        self.assertIn(run.directory,[call.args[0] for call in sync.call_args_list])
        self.assertEqual(run.directory.stat().st_mode&0o777,0o700)
        self.assertEqual((run.directory/'intent.json').stat().st_mode&0o777,0o600)
        with self.assertRaises(FileExistsError):evidence.write_new(run.directory/'intent.json',{})
        self.assertNotIn(run.intent['password'],self.stdout.getvalue())

    def test_real_node_original_request_bytes_and_exact_503_retry_match_parent(self):
        run,result=self.success();verified=run.verified(result.stdout)
        self.assertEqual(verified['conversation_id'],'a'*32);self.assertEqual(verified['turn_id'],'b'*32)
        journal=json.loads((run.directory/'requests.json').read_text());rows=journal['requests']
        self.assertEqual(len(rows),6);self.assertEqual(rows[2]['body'],rows[3]['body'])
        self.assertEqual(rows[2]['request_id'],rows[3]['request_id']);self.assertEqual(rows[2]['state'],'admission_rejected')
        self.assertEqual(rows[3]['attempt'],2)
        self.assertEqual([r['operation'] for r in rows if r['state']=='completed'],['register','create','message','delete','logout'])
        self.assertNotIn(run.intent['password'],result.stdout+result.stderr)

    def test_unknown_and_confirmed_completion_never_allow_repeated_registration(self):
        for mode in ('unknown','completed'):
            run=evidence.BrowserRun()
            code=r'''
const assert=require('node:assert/strict'),fs=require('node:fs');const {BrowserJournal}=require(process.argv[1]);
const j=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
const body=JSON.stringify({username:j.initial.username,password:j.initial.password});const r=j.begin('POST',j.api+'register',body);
const saved=JSON.parse(fs.readFileSync(j.filename));assert.equal(saved.requests[0].state,'intent');assert.equal(saved.requests[0].body,body);
MODE
assert.throws(()=>j.begin('POST',j.api+'register',body));assert.equal(j.state.requests.length,1);
'''.replace('MODE',"j.fail(r,new Error('unknown'));" if mode=='unknown' else 'j.resolve(r,201,{username:j.initial.username});')
            self.node(run,code)

    def test_503_only_same_body_and_six_attempts_and_exact_origin(self):
        run=evidence.BrowserRun()
        self.node(run,r'''
const assert=require('node:assert/strict');const {BrowserJournal}=require(process.argv[1]);
const j=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
const body=JSON.stringify({username:j.initial.username,password:j.initial.password});
assert.throws(()=>j.begin('POST','https://example.invalid/api/register',body));assert.equal(j.state.requests.length,0);
for(let i=0;i<6;i++){const r=j.begin('POST',j.api+'register',body);j.resolve(r,503,{waiting:true});if(i===0)assert.throws(()=>j.begin('POST',j.api+'register',body+' '))}
assert.throws(()=>j.begin('POST',j.api+'register',body));assert.equal(j.state.requests.length,6);
''')

    def test_unknown_503_and_missing_identity_do_not_resolve(self):
        for reply in ('{waiting:false}','{username:"wrong"}'):
            run=evidence.BrowserRun();status=503 if 'waiting' in reply else 201
            self.node(run,r'''
const assert=require('node:assert/strict');const {BrowserJournal}=require(process.argv[1]);
const j=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
const body=JSON.stringify({username:j.initial.username,password:j.initial.password}),r=j.begin('POST',j.api+'register',body);
assert.throws(()=>j.resolve(r,STATUS,REPLY));assert.throws(()=>j.begin('POST',j.api+'register',body));
'''.replace('STATUS',str(status)).replace('REPLY',reply))

    def test_real_fsync_failure_stops_before_route_send_permission(self):
        run=evidence.BrowserRun()
        self.node(run,r'''
const assert=require('node:assert/strict'),fs=require('node:fs');const {BrowserJournal}=require(process.argv[1]);
const j=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
const original=fs.fsyncSync;fs.fsyncSync=()=>{throw Error('fixture disk failure')};let sent=0;
assert.throws(()=>{j.begin('POST',j.api+'register',JSON.stringify({username:j.initial.username,password:j.initial.password}));sent++});
fs.fsyncSync=original;assert.equal(sent,0);assert.throws(()=>j.begin('POST',j.api+'register','{}'));
''')

    def test_nonce_changed_intent_and_symlink_are_rejected(self):
        run,result=self.success()
        state=json.loads((run.directory/'requests.json').read_text());state['nonce']='f'*32
        (run.directory/'requests.json').write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'incomplete'):run.verified(result.stdout)
        alias=self.directory/'alias';alias.symlink_to(run.directory,target_is_directory=True)
        bad=subprocess.run(['node','-e',"const {BrowserJournal}=require(process.argv[1]);new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE)",str(JS)],env={**run.environment(os.environ),'XIAOBAI_BROWSER_JOURNAL_DIR':str(alias)},capture_output=True,timeout=8)
        self.assertNotEqual(bad.returncode,0)
        (run.directory/'intent.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'intent changed'):run.verified(result.stdout)

    def test_missing_and_foreign_child_receipts_cannot_authorize_cleanup(self):
        run,result=self.success()
        with self.assertRaisesRegex(ValueError,'Missing'):run.verified('')
        with self.assertRaisesRegex(ValueError,'identity mismatch'):run.verified(result.stdout.replace(run.intent['username'],'real-browser-'+'f'*32))
        with self.assertRaisesRegex(ValueError,'Duplicate'):run.verified(result.stdout+result.stdout)
        state=json.loads((run.directory/'requests.json').read_text());state['requests'][3]['request_id']='f'*32
        (run.directory/'requests.json').write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'request identity'):run.verified(result.stdout)

    def test_raw_stdout_stderr_are_exact_bounded_durable_files(self):
        run=evidence.BrowserRun();result=run.capture([sys.executable,'-c',"import os;os.write(1,b'original stdout\\n');os.write(2,b'original stderr\\n')"],env=os.environ,cwd=ROOT,timeout=3)
        self.assertEqual(result.returncode,0)
        for name,value in [('stdout',result.stdout),('stderr',result.stderr)]:
            raw=(run.directory/(name+'.log')).read_bytes();self.assertEqual(raw,value.encode())
            report=json.loads((run.directory/'capture.json').read_text())
            self.assertEqual(report['streams'][name],{'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})

    def test_child_output_overflow_and_timeout_keep_original_partial_bytes(self):
        for code,error in [("import os;os.write(1,b'x'*(1024*1024+1))",ValueError),("import os,time;os.write(1,b'before timeout');time.sleep(5)",subprocess.TimeoutExpired)]:
            run=evidence.BrowserRun()
            with self.assertRaises(error):run.capture([sys.executable,'-c',code],env=os.environ,cwd=ROOT,timeout=.2)
            self.assertGreater((run.directory/'stdout.log').stat().st_size,0)
            self.assertLessEqual((run.directory/'stdout.log').stat().st_size,evidence.LIMIT)
            report=json.loads((run.directory/'capture.json').read_text());self.assertEqual(report['error_type'],error.__name__)
            self.assertIsNotNone(report['returncode'])

    def test_timeout_original_error_and_no_sql_even_with_fake_success_stdout(self):
        with patch.object(entry.BrowserRun,'capture',side_effect=subprocess.TimeoutExpired('node',240,output='{"case":"live_browser_user_flow","passed":true}')):
            with self.assertRaises(subprocess.TimeoutExpired):entry.main()
        values=[json.loads(line) for line in self.stdout.getvalue().splitlines()]
        receipt=next(value for value in values if value.get('case')=='live_browser_user_flow')
        self.assertFalse(receipt['passed']);self.assertFalse(receipt['cleanup_complete'])
        self.assertEqual(receipt['error_type'],'TimeoutExpired')

    def test_prelaunch_journal_failure_never_starts_child(self):
        with patch.object(evidence,'write_new',side_effect=OSError('fixture disk')),patch.object(evidence.subprocess,'Popen') as child:
            with self.assertRaises(OSError):entry.main()
        child.assert_not_called()

    def test_cleanup_failure_reports_real_business_but_never_passed(self):
        run,result=self.success()
        with patch.object(entry,'BrowserRun',return_value=run),patch.object(run,'capture',return_value=result),patch.object(entry.db,'tx') as tx,patch.object(entry.owned_case_cleanup,'finish',return_value={'cleanup_complete':False,'reason':'fixture_retained'}):
            tx.return_value.__enter__.return_value.fetchone.return_value={'id':'d'*32}
            with self.assertRaises(entry.owned_case_cleanup.CleanupIncomplete):entry.main()
        saved=json.loads((run.directory/'result.json').read_text())
        self.assertTrue(saved['business_passed']);self.assertFalse(saved['passed']);self.assertFalse(saved['cleanup_complete'])
        self.assertIn('needs_review',saved['process_acceptance'])

    def test_cleanup_and_original_error_survive_final_report_failure(self):
        run=evidence.BrowserRun()
        original=ValueError('original child verification')
        with patch.object(entry,'BrowserRun',return_value=run),patch.object(run,'capture',side_effect=original),patch.object(entry,'write_new',side_effect=OSError('fixture final evidence')):
            with self.assertRaises(ValueError) as caught:entry.main()
        self.assertIs(caught.exception,original)
        self.assertIn('Browser final evidence save failed: OSError',original.__notes__)
        receipt=next(json.loads(line) for line in self.stdout.getvalue().splitlines() if '"case": "live_browser_user_flow"' in line)
        self.assertFalse(receipt['passed']);self.assertEqual(receipt['error_type'],'ValueError')

    def test_exact_owner_cleanup_is_required_before_success_receipt(self):
        run,result=self.success()
        with patch.object(entry,'BrowserRun',return_value=run),patch.object(run,'capture',return_value=result),patch.object(entry.db,'tx') as tx,patch.object(entry.owned_case_cleanup,'finish',return_value={'cleanup_complete':True,'reason':'done'}) as cleanup:
            cursor=tx.return_value.__enter__.return_value;cursor.fetchone.return_value={'id':'d'*32}
            entry.main()
            cursor.execute.assert_called_once_with('SELECT id FROM accounts WHERE username=%s',(run.intent['username'],))
            cleanup.assert_called_once_with({'uid':'d'*32,'cid':'a'*32,'username':run.intent['username']},session_revoked=True)
        receipt=json.loads((run.directory/'result.json').read_text());self.assertTrue(receipt['passed']);self.assertTrue(receipt['cleanup_complete'])

    def test_real_chromium_routes_before_send_and_unknown_is_not_replayed(self):
        node_path='/data3/wujing02/updream-video-agent-ds/.data/browser-test/node_modules'
        chrome='/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell'
        if not Path(node_path+'/playwright/package.json').is_file() or not Path(chrome).is_file():
            self.skipTest('Local Chromium/Playwright fixture not installed')
        # A fixed synthetic UI exercises real browser routing, not deployed business or models.
        login=b'''<button id="auth-toggle">register</button><input name="username"><input name="password"><button id="auth-submit">submit</button><script>
        document.querySelector('#auth-submit').onclick=async()=>{const body={username:document.querySelector('[name=username]').value,password:document.querySelector('[name=password]').value};const r=await fetch('/api/register',{method:'POST',body:JSON.stringify(body)});if(r.ok)location.replace('/')};
        </script>'''
        studio='''<div id="chat"></div><form id="message"><input id="text"><button type="submit">send</button></form><script>
        const S={mode:'live',bootstrapReady:false};let tab;const activeTab=()=>tab;
        (async()=>{let r=await fetch('/api/conversations');let rows=await r.json();let item=rows[0]||(await(await fetch('/api/conversations',{method:'POST',body:'{}'})).json());tab={id:item.id,busy:false,queued:false,history:item.history||[]};document.querySelector('#chat').textContent=tab.history.length?'你好':'';S.bootstrapReady=true})();
        document.querySelector('#message').onsubmit=async e=>{e.preventDefault();tab.busy=true;const r=await fetch('/api/conversations/'+tab.id+'/messages',{method:'POST',body:JSON.stringify({text:document.querySelector('#text').value,asset_ids:[],request_id:crypto.randomUUID()})});if(r.ok){tab.history=[{kind:'assistant',text:'你好'}];document.querySelector('#chat').textContent='你好';tab.busy=false}};
        </script>'''.encode()
        for mode in ('late_registration_body_abort','unknown_message','unknown_registration'):
            fail=mode!='late_registration_body_abort'
            state={'cid':None,'history':[],'calls':[],'issues':[]};run=None
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def response(self,status,body,kind='application/json'):
                    raw=body if isinstance(body,bytes) else json.dumps(body).encode()
                    self.send_response(status);self.send_header('Content-Length',str(len(raw)));self.send_header('Content-Type',kind+'; charset=utf-8');self.end_headers();self.wfile.write(raw)
                def do_GET(self):
                    if self.path=='/login.html':return self.response(200,login,'text/html')
                    if self.path=='/api/conversations/'+'a'*32+'/turns/'+'b'*32:
                        return self.response(200,{'status':'completed'})
                    if self.path.startswith('/api/conversations'):return self.response(200,[] if not state['cid'] else [{'id':state['cid'],'history':state['history']}])
                    self.response(200,studio,'text/html')
                def mutation(self):
                    size=int(self.headers.get('Content-Length','0'));raw=self.rfile.read(size)
                    state['calls'].append((self.command,self.path))
                    try:
                        saved=json.loads((run.directory/'requests.json').read_text());row=saved['requests'][-1]
                        assert row['state']=='intent' and row['body'].encode()==raw and row['url'].endswith(self.path)
                    except Exception as error:state['issues'].append(type(error).__name__)
                    body=json.loads(raw) if raw else {}
                    if self.path=='/api/register':
                        if mode=='unknown_registration':
                            self.close_connection=True;self.connection.shutdown(2);self.connection.close();return
                        if mode=='late_registration_body_abort':
                            raw=json.dumps({'username':body['username']}).encode()
                            self.send_response(201);self.send_header('Content-Length',str(len(raw)+128));self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(raw);self.wfile.flush();self.close_connection=True;return
                        return self.response(201,{'username':body['username']})
                    if self.path=='/api/conversations':state['cid']='a'*32;return self.response(201,{'id':state['cid']})
                    if self.path.endswith('/messages'):
                        if mode=='unknown_message':return self.response(500,{'error':'controlled unknown'})
                        state['history']=[{'kind':'assistant','text':'你好'}];return self.response(202,{'turn_id':'b'*32})
                    if self.command=='DELETE':state['cid']=None
                    self.response(200,{'ok':True})
                do_POST=mutation
                do_DELETE=mutation
            server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with patch.dict(os.environ,{'XIAOBAI_REAL_BROWSER_URL':f'http://127.0.0.1:{server.server_port}/'}):run=evidence.BrowserRun()
                env=run.environment({**os.environ,'NODE_PATH':node_path,'CHROME_PATH':chrome})
                child=run.capture(['node',str(ROOT/'tests/check_live_browser_user_flow.cjs')],env=env,cwd=ROOT,timeout=20)
                self.assertEqual(state['issues'],[])
                self.assertEqual(len(state['calls']),1 if mode=='unknown_registration' else 3 if fail else 5, json.dumps({'stderr':child.stderr,'records':[{k:r.get(k) for k in ('operation','state','error_type','error_message','status')} for r in json.loads((run.directory/'requests.json').read_text())['requests']]}))
                self.assertEqual(sum(path=='/api/register' for _,path in state['calls']),1)
                self.assertEqual(sum(path=='/api/conversations' for _,path in state['calls']),0 if mode=='unknown_registration' else 1)
                if fail:
                    self.assertNotEqual(child.returncode,0)
                    journal=json.loads((run.directory/'requests.json').read_text())
                    self.assertTrue(journal['blocked']);self.assertEqual(journal['requests'][-1]['state'],'unknown')
                    self.assertEqual(journal['requests'][-1].get('status'),500 if mode=='unknown_message' else None)
                    with self.assertRaises(ValueError):run.verified(child.stdout)
                else:
                    self.assertEqual(child.returncode,0,child.stderr)
                    self.assertEqual(run.verified(child.stdout)['conversation_id'],'a'*32)
                    register=json.loads((run.directory/'requests.json').read_text())['requests'][0]
                    self.assertTrue(register['late_transport_failure']);self.assertEqual(register['receipt_kind'],'headers_only')
                    self.assertNotIn('response_bytes',register);self.assertNotIn('response_sha256',register)
            finally:server.shutdown();server.server_close();thread.join(timeout=3)

    def test_gate_fails_before_private_identity_or_child(self):
        with patch.dict(os.environ,{'XIAOBAI_RUN_REAL_USER_CHAOS':'0'}),patch.object(entry,'BrowserRun') as run:
            with self.assertRaises(RuntimeError):entry.main()
        run.assert_not_called()


if __name__=='__main__':unittest.main(verbosity=2)
