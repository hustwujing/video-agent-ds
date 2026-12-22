"""Disposable MySQL and actual loopback HTTP; terminal private archive fixtures."""
from contextlib import contextmanager
from http.cookiejar import Cookie, CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Request, Response
from api.auth import owner
from api.main import logout
from check_material_exports import ExportFixture
from material_export_acceptance import Journal, call_once, cleanup, owned_snapshot, write_new, read_private
from run_pagination_check import owned_redis
from run_real_material_exports import ExportClient
from scripts.real_machine_hooks import DirectToolEvidence
from shared import accounts, db, material_exports as exports

POLICY = {'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False, 'expected_errors': [
    {'code':'fixture_export_http_503','phase':'acceptance','injection_point':'logout503','min_count':1,'max_count':1,
     'expected_data':{'result_revision':503,'submit_count':1}},
    {'code':'fixture_export_http_503','phase':'acceptance','injection_point':'export_http_503','min_count':1,'max_count':1,
     'expected_data':{'result_revision':503,'submit_count':1}},
    {'code':'fixture_export_transport_unknown','phase':'acceptance','injection_point':'lost_logout_response','min_count':1,'max_count':1,
     'expected_data':{'result_count':1,'submit_count':1}},
    {'code':'fixture_export_transport_unknown','phase':'acceptance','injection_point':'export_response_lost','min_count':1,'max_count':1,
     'expected_data':{'result_count':1,'submit_count':1}},
    {'code':'fixture_export_journal_failure','phase':'acceptance','injection_point':'journal_failure','min_count':1,'max_count':1,
     'expected_data':{'result_count':0,'submit_count':0}},
    {'code':'fixture_export_journal_failure','phase':'acceptance','injection_point':'committed_archive_before_journal','min_count':1,'max_count':1,
     'expected_data':{'result_count':1,'submit_count':1}}
]}


def failure(code, effect='none'):
    return {'error_code':code,'error_phase':'acceptance','side_effect_state':effect,'reason':code}



def cookies(token):
    jar = CookieJar()
    jar.set_cookie(Cookie(0, 'xiaobai_session', token, None, False, '127.0.0.1', False, False,
                          '/', True, False, None, True, None, None, {}))
    return jar


@contextmanager
def local_api(status=200, *, lose_logout_response=False):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def handle_request(self):
            calls.append((self.command, self.path))
            request = Request({'type': 'http', 'headers': [(b'cookie', self.headers.get('Cookie', '').encode())]})
            code = status
            if status == 'disconnect':
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if code == 200:
                try:
                    uid = owner(request)
                    if self.path == '/api/logout':
                        logout(request, Response(), uid)
                except HTTPException as error:
                    code = error.status_code
            if lose_logout_response and self.path == '/api/logout':
                self.connection.shutdown(socket.SHUT_RDWR); self.connection.close(); return
            body = json.dumps({'ok': code == 200}).encode()
            self.send_response(code); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
        do_POST = handle_request
        do_GET = handle_request
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        with patch('run_real_user_chaos_matrix.BASE', 'http://127.0.0.1:' + str(server.server_port)):
            yield calls
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


class LiveExportContract(ExportFixture):
    def fixture(self, scope='all'):
        journal = Journal(self.folder / (db.ident() + '.json'), scope)
        token = db.ident()
        uid = accounts.create(journal.credentials['username'], journal.credentials['password'], session_token=token)
        client = ExportClient(); client.cookies = cookies(token)
        journal.bind_owner(uid, client.cookies)
        body = journal.intent(scope, [] if scope == 'all' else [self.items[0]['id']])
        row = exports.submit(uid, body['request_id'], scope, body['item_ids']); journal.accepted(row['id'])
        self.terminal(row['id'])
        if scope == 'selected':
            second = {'request_id': db.ident(), 'scope': 'selected', 'item_ids': [self.items[1]['id']]}
            write_new(journal.directory / 'browser-intent.json', {'owner_id': uid, 'body': second})
            job = exports.submit(uid, second['request_id'], 'selected', second['item_ids'])
            write_new(journal.directory / 'browser-receipt.json',
                      {'owner_id': uid, 'request_id': second['request_id'], 'job_id': job['id']})
            journal.browser_receipt(); self.terminal(job['id'])
        journal.state['business_passed'] = True
        return journal, client

    def terminal(self, key):
        # Explicit SQL fixture: only the cleanup contract is under test, not cloud delivery.
        with db.tx() as cur:
            ref = db.encode({'prefix': 'material-exports/v2/' + key, 'size': 100, 'sha256': 'a'*64})
            cur.execute("UPDATE material_export_jobs SET status='completed',phase='completed',lease=NULL,result_ref=%s WHERE job_key=%s", (ref,key))
            cur.execute("INSERT INTO material_export_transfers(job_key,state,verified,local_ref) VALUES(%s,'done',1,%s)", (key,ref))

    def state(self, journal):
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM accounts WHERE id=%s', (journal.state['owner_id'],)); account = cur.fetchone()
            cur.execute('SELECT job_key,status,is_deleted FROM material_export_jobs FORCE INDEX(idx_export_owner) '
                        'WHERE owner_id=%s ORDER BY is_deleted,id LIMIT 4', (journal.state['owner_id'],))
            return account, list(cur.fetchall())

    def test_original_exports_are_bounded_durable_and_cleanup_exact(self):
        outcomes = []; http_calls = []; journals = []
        with owned_redis(), DirectToolEvidence(self._testMethodName, {'execution_id': db.ident()}) as ev:
            for mode in ('all', 'selected'):
                journal, client = self.fixture(mode); journals.append(journal)
                with local_api() as calls:
                    result = ev.call('cleanup_exact_original_exports', lambda: cleanup(journal, client),
                                     lambda value: {'result_category': value['status'], 'result_count': int(value['cleanup_complete'])})
                    self.assertTrue(result['cleanup_complete'], result)
                    self.assertEqual(calls, [('POST', '/api/logout'), ('GET', '/api/library/exports?page_size=1')])
                    http_calls.extend(calls)
                    repeated = cleanup(journal, client)
                    self.assertTrue(repeated['cleanup_complete'], repeated)
                    self.assertEqual(len(calls), 3)
                account, jobs = self.state(journal)
                self.assertEqual(account['is_deleted'], 1)
                self.assertTrue(all(row['is_deleted'] for row in jobs))
                outcomes.append(result)
            for fault in ('running', 'transfer_pending', 'extra_job', 'wrong_request', 'logout503', 'journal_failure'):
                journal, client = self.fixture(); journals.append(journal)
                key = journal.state['requests'][0]['job_id']
                with db.tx() as cur:
                    if fault == 'running':
                        cur.execute("UPDATE material_export_jobs SET status='running' WHERE job_key=%s", (key,))
                    elif fault == 'transfer_pending':
                        cur.execute("UPDATE material_export_transfers SET local_pending=1 WHERE job_key=%s", (key,))
                    elif fault == 'wrong_request':
                        cur.execute('UPDATE material_export_jobs SET request_hash=%s WHERE job_key=%s', ('0'*64, key))
                if fault == 'extra_job':
                    for _ in range(2):
                        extra = exports.submit(journal.state['owner_id'], db.ident(), 'all', []); self.terminal(extra['id'])
                before = self.state(journal)
                with local_api(503 if fault == 'logout503' else 200) as calls:
                    def attempt():
                        if fault == 'journal_failure':
                            with patch.object(journal, 'save', side_effect=OSError('controlled evidence disk failure')):
                                return cleanup(journal, client)
                        return cleanup(journal, client)
                    def retained_summary(value):
                        summary={'result_category':value['status'],'result_count':int(value['cleanup_complete']),
                                 'submit_count':len(calls)}
                        if fault=='logout503':
                            self.assertEqual(value['http_status'],503)
                            summary.update(result_revision=value['http_status'],failure=failure('fixture_export_http_503'))
                        elif fault=='journal_failure':
                            self.assertEqual(value['error_type'],'OSError')
                            summary['failure']=failure('fixture_export_journal_failure')
                        return summary
                    result = ev.call('retain_unconfirmed_export_fixture', attempt, retained_summary,
                                     injection_point=fault if fault in {'logout503','journal_failure'} else None)
                    self.assertFalse(result['cleanup_complete'])
                    self.assertEqual(len(calls), 1 if fault == 'logout503' else 0)
                    http_calls.extend(calls)
                self.assertEqual(before, self.state(journal))
                outcomes.append(result)
            for boundary in ('lost_logout_response', 'committed_archive_before_journal'):
                journal, client = self.fixture(); journals.append(journal)
                def interrupted_cleanup():
                    if boundary == 'lost_logout_response':
                        with local_api(lose_logout_response=True) as calls:
                            first = cleanup(journal, client)
                            self.assertEqual(calls, [('POST', '/api/logout')])
                    else:
                        original_save = journal.save
                        def save(phase):
                            if phase == 'original_jobs_and_account_archived':
                                raise OSError('controlled post-commit journal failure')
                            return original_save(phase)
                        with local_api(), patch.object(journal, 'save', side_effect=save):
                            first = cleanup(journal, client)
                        journal.state['cleanup_complete'] = False  # Recovered prior durable snapshot.
                    self.assertFalse(first['cleanup_complete'])
                    self.assertEqual(first['error_type'],'RemoteDisconnected' if boundary=='lost_logout_response' else 'OSError')
                    with local_api() as calls:
                        recovered = cleanup(journal, client)
                        self.assertEqual(calls, [('GET', '/api/library/exports?page_size=1')])
                    self.assertTrue(recovered['cleanup_complete'], recovered)
                    return recovered
                ev.call('reconcile_original_cleanup_interruption', interrupted_cleanup,
                        lambda result: {'result_category': result['status'], 'result_count': int(result['cleanup_complete']),
                            'submit_count':1,'failure':failure('fixture_export_transport_unknown' if boundary=='lost_logout_response'
                                                             else 'fixture_export_journal_failure','unknown')},
                        injection_point=boundary)
            client = ExportClient()
            with local_api(503) as calls:
                def rejected_once():
                    status, _ = call_once(client, 'POST', '/api/library/exports', {'request_id': db.ident()}, expected=(503,))
                    self.assertEqual(status, 503)
                    self.assertEqual(len(calls), 1)
                    return status,len(calls)
                ev.call('observe_single_rejected_http_request', rejected_once,
                        lambda actual: {'result_category': 'explicit_http_rejection', 'result_revision':actual[0],
                            'submit_count':actual[1],'failure':failure('fixture_export_http_503')}, injection_point='export_http_503')
                http_calls.extend(calls)
            with local_api('disconnect') as calls:
                def disconnected_once():
                    with self.assertRaises((OSError, ConnectionError)) as raised:
                        call_once(client, 'POST', '/api/library/exports', {'request_id': db.ident()})
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(type(raised.exception).__name__,'RemoteDisconnected')
                    return len(calls)
                ev.call('preserve_unknown_http_without_replay', disconnected_once,
                        lambda count: {'result_category': 'unconfirmed_original_request', 'result_count': count,'submit_count':count,
                            'failure':failure('fixture_export_transport_unknown','unknown')}, injection_point='export_response_lost')
                http_calls.extend(calls)
            def verify():
                self.assertEqual(sum(x['cleanup_complete'] for x in outcomes), 2)
                self.assertEqual(len(outcomes), 8)
                self.assertEqual(sum(method == 'POST' and path == '/api/logout' for method, path in http_calls), 3)
                self.assertEqual(sum(path == '/api/library/exports' for _, path in http_calls), 2)
                for journal in journals:
                    original = read_private(journal.directory / 'journal-001.json')
                    self.assertEqual(original['execution_id'], journal.state['execution_id'])
                    self.assertTrue((journal.directory / 'session.json').stat().st_mode & 0o077 == 0)
                return {'matched_count': len(outcomes), 'expected_count': 8, 'submit_count': 2}
            for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
                ev.assertion(name, verify)


if __name__ == '__main__':
    unittest.main()
