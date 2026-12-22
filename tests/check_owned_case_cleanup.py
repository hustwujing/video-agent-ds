"""Owned MySQL + loopback HTTP cleanup evidence; no cloud or production rows."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from fastapi import HTTPException
from api.studio import delete_conversation
from check_real_machine_expansion import RealMySQL
from scripts.real_machine_hooks import DirectToolEvidence
from shared import conversation_deletion, db
import owned_case_cleanup as cleanup

POLICY = {'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False, 'expected_errors': []}


class OwnedCaseCleanup(RealMySQL):
    def fixture(self):
        uid, cid, tid, _ = self.conversation()
        username = 'real-user-' + uid[:12]
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', (username, uid))
        self.raw_turn(uid, cid, tid)
        return {'uid': uid, 'cid': cid, 'tid': tid, 'username': username}

    def account(self, case):
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM accounts WHERE id=%s', (case['uid'],))
            return cur.fetchone()['is_deleted']

    def snapshot(self, case):
        with db.tx() as cur:
            cur.execute('SELECT * FROM conversations WHERE id=%s', (case['cid'],)); parent = cur.fetchone()
            cur.execute('SELECT * FROM conversation_deletion_jobs WHERE conversation_id=%s', (case['cid'],)); job = cur.fetchone()
        return (parent, job, self.account(case))

    def evidence(self, case):
        return DirectToolEvidence(self._testMethodName,
                                  {'conversation_id': case['cid'], 'turn_id': case['tid']})

    def checks(self, ev, case, expected, calls):
        def measured():
            self.assertEqual(self.account(case), expected)
            self.assertEqual(self.snapshot(case)[0]['owner_id'], case['uid'])
            self.assertEqual(self.snapshot(case)[0]['id'], case['cid'])
            self.assertTrue(all(count <= 1 for count in calls))
            return {'submit_count': sum(calls), 'result_count': self.account(case), 'expected_count': expected}
        for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
            ev.assertion(name, measured)

    @contextmanager
    def server(self, case, mode='normal'):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                from api.main import logout
                from api.auth import owner
                from starlette.requests import Request
                from starlette.responses import Response
                calls.append(self.path)
                request = Request({'type': 'http', 'headers': [(b'cookie', self.headers.get('Cookie', '').encode())]})
                try:
                    logout(request, Response(), owner(request)); status = 200
                except HTTPException as error: status = error.status_code
                self.send_response(status); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'{}')
            def do_DELETE(self):
                calls.append(self.path)
                if mode == 'reset':
                    self.connection.shutdown(2); self.connection.close(); return
                if mode == 'busy': status = 503
                elif self.path != '/api/conversations/' + case['cid']: status = 404
                else:
                    try: delete_conversation(case['cid'], case['uid']); status = 200
                    except HTTPException as error: status = error.status_code
                self.send_response(status); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'{}')
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def request():
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/conversations/{case["cid"]}', method='DELETE')
            try:
                with urllib.request.urlopen(req, timeout=2) as response: response.read(2); return response.status
            except urllib.error.HTTPError as error: error.read(2); return error.code
        request.base = f'http://127.0.0.1:{server.server_port}'
        try: yield request, calls
        finally: server.shutdown(); server.server_close(); thread.join(timeout=3)

    def drain(self):
        # This is the isolated test's worker, never the acceptance helper.
        for _ in range(200):
            if not conversation_deletion.process_one(): return
        self.fail('Owned test worker exceeded bounded batches')

    def test_exact_owned_wait_never_claims_foreign_job(self):
        case, foreign = self.fixture(), self.fixture()
        with db.tx() as cur: conversation_deletion.enqueue(cur, foreign['cid'])
        before = self.snapshot(foreign)
        with self.evidence(case) as ev, self.server(case) as (request, calls):
            with patch('shared.conversation_deletion.process_one', side_effect=AssertionError('global worker used')):
                result = ev.call('owned_delete_wait', lambda: cleanup.finish(case, request_delete=request, timeout=0),
                                 summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result['reason'], 'deletion_incomplete'); self.assertEqual(len(calls), 1)
            self.assertEqual(self.snapshot(foreign), before)
            self.checks(ev, case, 0, [len(calls)])

    def test_background_completion_and_concurrent_idempotent_archive(self):
        case = self.fixture()
        with self.evidence(case) as ev, self.server(case) as (request, calls):
            self.assertEqual(request(), 200)
            ev.call('owned_background_worker', self.drain,
                    summarize=lambda _: {'result_category': 'background_done', 'result_count': int(cleanup.wait_done(case, timeout=0))})
            def archive(): return cleanup.finish(case, session_revoked=True, timeout=0)
            def concurrent():
                with ThreadPoolExecutor(max_workers=2) as pool: return list(pool.map(lambda _: archive(), range(2)))
            results = ev.call('owned_terminal_archive', concurrent,
                             summarize=lambda rows: {'result_category': 'account_retired', 'result_count': sum(r['cleanup_complete'] for r in rows)})
            self.assertTrue(all(row['cleanup_complete'] for row in results)); self.assertEqual(len(calls), 1)
            self.checks(ev, case, 1, [len(calls)])

    def refused(self, blocker):
        case = self.fixture()
        jid = self.raw_job(case['uid'], case['cid'], case['tid'], status='running' if blocker == 'running' else 'failed', phase='done')
        if blocker != 'running':
            with db.tx() as cur:
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,is_deleted) VALUES(%s,%s,'video','owned',%s,%s,1)",
                            (jid, db.ident(), case['cid'], blocker))
        before = self.snapshot(case)
        with self.evidence(case) as ev, self.server(case) as (request, calls):
            result = ev.call('owned_delete_refused', lambda: cleanup.finish(case, request_delete=request, timeout=0),
                             summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result.get('http_status'), 409); self.assertEqual(len(calls), 1)
            self.assertEqual(self.snapshot(case), before)
            self.checks(ev, case, 0, [len(calls)])

    def test_active_delete_refuses_without_identity_changes(self): self.refused('running')
    def test_accepted_delete_refuses_without_identity_changes(self): self.refused('accepted')
    def test_unknown_delete_refuses_without_identity_changes(self): self.refused('unknown')

    def test_unknown_http_and_missing_session_preserve_account(self):
        case = self.fixture()
        with self.evidence(case) as ev:
            for mode in ('reset', 'busy'):
                with self.server(case, mode) as (request, calls):
                    before = self.snapshot(case)
                    result = ev.call('owned_delete_' + mode, lambda: cleanup.finish(case, request_delete=request, timeout=0),
                                     summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
                    self.assertFalse(result['cleanup_complete']); self.assertEqual(len(calls), 1)
                    self.assertEqual(self.snapshot(case), before)
            with self.server(case) as (request, calls): self.assertEqual(request(), 200)
            self.drain()
            result = ev.call('owned_session_guard', lambda: cleanup.finish(case, timeout=0),
                             summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result['reason'], 'session_not_revoked')
            self.checks(ev, case, 0, [1, 1, len(calls)])

    def test_material_unknown_model_preserves_original_lease_and_request(self):
        from run_real_material_shoot import begin_cleanup
        case = self.fixture(); case['lease'] = db.ident(); case['username'] = 'real-material-' + case['uid'][:12]
        jid = self.raw_job(case['uid'], case['cid'], case['tid'], status='failed', phase='done')
        request_key = db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', (case['username'], case['uid']))
            cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s WHERE id=%s',
                        (case['lease'], case['tid'], case['cid']))
            cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,is_deleted) "
                        "VALUES(%s,%s,%s,%s,'video_review','unknown',256,1)", (case['cid'], jid, db.ident(), request_key))
            cur.execute('SELECT * FROM discovery_model_attempts WHERE job_id=%s AND request_key=%s', (jid, request_key)); receipt = cur.fetchone()
        before = self.snapshot(case)
        with self.evidence(case) as ev:
            result = ev.call('owned_material_model_guard', lambda: begin_cleanup(case),
                             summarize=lambda value: {'result_category': 'fixture_guard_result', 'result_count': int(value)})
            self.assertFalse(result); self.assertEqual(self.snapshot(case), before)
            with db.tx() as cur:
                cur.execute('SELECT * FROM discovery_model_attempts WHERE job_id=%s AND request_key=%s', (jid, request_key))
                self.assertEqual(cur.fetchone(), receipt)
            self.checks(ev, case, 0, [0])

    def test_original_logout_rejects_original_session_before_account_archive(self):
        from api.auth import owner
        from starlette.requests import Request
        from run_pagination_check import owned_redis
        from shared import accounts
        case = self.fixture(); token = db.ident() + db.ident()
        with owned_redis():
            with db.tx() as cur: accounts.create_session(cur, case['uid'], token)
            auth_request = Request({'type': 'http', 'headers': [(b'cookie', ('xiaobai_session=' + token).encode())]})
            self.assertEqual(owner(auth_request), case['uid'])
            with self.evidence(case) as ev, self.server(case) as (request, calls):
                self.assertEqual(request(), 200); self.drain()
                def revoke():
                    req = urllib.request.Request(request.base + '/api/logout', method='POST', headers={'Cookie': 'xiaobai_session=' + token})
                    with urllib.request.urlopen(req, timeout=5) as response: response.read(2); return response.status
                result = ev.call('owned_logout_and_archive', lambda: cleanup.finish(case, revoke_session=revoke, timeout=0),
                                 summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
                self.assertTrue(result['cleanup_complete'])
                with self.assertRaises(HTTPException) as rejected: owner(auth_request)
                self.assertEqual(rejected.exception.status_code, 401)
                self.assertEqual(calls, ['/api/conversations/' + case['cid'], '/api/logout'])
                self.checks(ev, case, 1, [calls.count('/api/logout'), calls.count('/api/conversations/' + case['cid'])])

    def test_changed_owner_extra_conversation_and_timeout_preserve(self):
        case = self.fixture()
        with self.evidence(case) as ev:
            result = ev.call('owned_wait_timeout', lambda: cleanup.finish(case, timeout=.03, interval=.01),
                             summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result['reason'], 'deletion_incomplete')
            wrong = {**case, 'uid': db.ident()}
            result = ev.call('owned_identity_guard', lambda: cleanup.finish(wrong, timeout=0),
                             summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result['reason'], 'fixture_identity')
            with self.server(case) as (request, calls): self.assertEqual(request(), 200)
            self.drain()
            with db.tx() as cur:
                cid = db.ident()
                cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'owned extra',%s)", (cid, case['uid'], cid))
            result = ev.call('owned_account_bound', lambda: cleanup.finish(case, session_revoked=True, timeout=0),
                             summarize=lambda value: {'result_category': value['reason'], 'result_count': int(value['cleanup_complete'])})
            self.assertEqual(result['reason'], 'completion_changed')
            self.checks(ev, case, 0, [len(calls)])


class CleanupContracts(unittest.TestCase):
    def test_cleanup_failure_does_not_replace_original_exception(self):
        from run_real_user_chaos_matrix import Client
        result = {'cleanup_complete': False, 'reason': 'cleanup_unknown'}
        with patch('owned_case_cleanup.finish', return_value=result):
            with self.assertRaisesRegex(ValueError, 'original'):
                try: raise ValueError('original')
                finally: Client().cleanup()
            with self.assertRaises(cleanup.CleanupIncomplete): Client().cleanup()

    def test_reshoot_final_report_preserves_original_failure_and_cleanup_status(self):
        import tempfile
        import sys
        import run_real_upload_reshoot as entry
        root = Path(__file__).resolve().parents[1]/'.data/source-migration/tmp'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            for failed in (False, True):
                output = Path(directory)/('failed.json' if failed else 'success-body.json')
                def verify(*_, **kwargs):
                    if failed: raise ValueError('original verify failure')
                    return {'job_id': 'owned-fixture-only'}
                import legacy_paid_budget as budget
                import run_real_material_shoot as shoot
                with patch.multiple(entry, require_enabled=lambda: None, select_items=lambda *_: [], reshoot_boundary=lambda **_: None,
                                    upload_fixture_assets=lambda *_: ('video','image'),
                                    compile_user_reshoot=lambda *_: ({},{},'shot',[]), submit=lambda *_,**kw: 'job',
                                    wait_job=lambda *_: {'status':'completed'}, verify=verify), \
                     patch.object(budget,'DATA',Path(directory)), \
                     patch.object(shoot,'create_case',side_effect=lambda _,original_identity: original_identity), \
                     patch.object(budget.PaidInvocation,'settle'), \
                     patch.object(shoot, 'cleanup', side_effect=cleanup.CleanupIncomplete('cleanup refused')), \
                     patch.object(sys, 'argv', ['run_real_upload_reshoot.py','--consent-original-audio','--max-credits','1','--output',str(output)]):
                    with self.assertRaisesRegex(ValueError if failed else cleanup.CleanupIncomplete,
                                                'original verify failure' if failed else 'cleanup refused'):
                        entry.main()
                report = json.loads(output.read_text())
                self.assertEqual(report['status'], 'failed'); self.assertFalse(report['passed'])
                self.assertEqual(len(report['fixtures']),1)
                self.assertFalse(report['fixtures'][0]['cleanup_complete'])
                if failed:self.assertEqual(report['error_type'], 'ValueError')

    def test_browser_missing_cid_never_enumerates_or_deletes(self):
        import subprocess
        import run_real_live_browser as browser
        output = json.dumps({'case': 'live_browser_identity', 'username': 'real-browser-owned'})
        with patch.dict(os.environ, {'XIAOBAI_RUN_REAL_USER_CHAOS': '1', 'XIAOBAI_DATA': str(Path(__file__).resolve().parents[1]/'.data')}), \
             patch.object(browser.BrowserRun, 'capture', side_effect=subprocess.TimeoutExpired('node', 240, output=output)), \
             patch.object(browser.db, 'tx', side_effect=AssertionError('SQL must not guess a cid')):
            with self.assertRaises(subprocess.TimeoutExpired): browser.main()


if __name__ == '__main__': unittest.main(verbosity=2)
