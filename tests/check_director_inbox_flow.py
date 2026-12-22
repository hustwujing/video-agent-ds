"""Real queue, worker, native DS and tool bridge with an owned loopback model."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from check_shared_runtime import Store
from shared import db, media, turns, telemetry
from scripts.real_machine_hooks import DirectToolEvidence
from shared.errors import Failure, OperationError
from shared_runtime import Pool, Group
from mcp import Bridge, Handler
from tools import REPORT_STAGES, Tools
from v6_research_hooks import OwnedRedis


class Model(BaseHTTPRequestHandler):
    model = 'deepseek-chat'
    blocked = threading.Event()
    release = threading.Event()
    requests = []
    drop_response = False
    def log_message(self, *args): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if body.get('model') != self.model:
            self.send_error(400, 'Unexpected inbox fixture model')
            return
        # The native provider can coalesce a tool result and a new user input
        # into one user message. Match only its top-level text blocks.
        latest = '\n'.join(block.get('text', '') for block in body['messages'][-1]['content']
                           if block.get('type') == 'text')
        self.requests.append(latest)
        if 'INITIAL-BLOCK' in latest:
            self.blocked.set()
            if not self.release.wait(10):
                raise TimeoutError('Owned response barrier timeout')
            if self.drop_response:
                self.close_connection = True
                return
        submit = 'INITIAL-SUBMIT' in latest
        tool = submit or 'APPENDED-TOOL' in latest
        content = ({'type': 'tool_use', 'id': 'owned-progress', 'name': 'mcp__xiaobai__report_progress',
                    'input': {'stage': next(iter(REPORT_STAGES))}} if tool else
                   {'type': 'text', 'text': '已收到这条消息。'})
        if submit:
            content = {'type': 'tool_use', 'id': 'owned-submit', 'name': 'mcp__xiaobai__run_sandbox_task',
                       'input': {'input_mode': 'none', 'instruction': '核验环境并返回结论',
                                 'result_mode': 'text', 'expected_artifacts': [], 'title': 'owned fixture'}}
        message = {'id': 'owned-message', 'type': 'message', 'role': 'assistant', 'model': body['model'],
                   'content': [], 'stop_reason': None, 'usage': {'input_tokens': 10, 'output_tokens': 0}}
        events = [('message_start', {'message': message}),
                  ('content_block_start', {'index': 0, 'content_block': content}),
                  ('content_block_stop', {'index': 0}),
                  ('message_delta', {'delta': {'stop_reason': 'tool_use' if tool else 'end_turn'},
                                     'usage': {'output_tokens': 5}}), ('message_stop', {})]
        self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
        try:
            for kind, fields in events:
                self.wfile.write(('event: ' + kind + '\ndata: ' + json.dumps({'type': kind, **fields}) + '\n\n').encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError): pass


class DirectorInboxFlow(OwnedRedis, lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        lab.RealMySQL.setUpClass.__func__(cls)
        try: OwnedRedis.setUpClass.__func__(cls)
        except BaseException:
            lab.RealMySQL.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        try: OwnedRedis.tearDownClass.__func__(cls)
        finally: lab.RealMySQL.tearDownClass.__func__(cls)

    def enqueue_child(self, cur, cid, key, body):
        return self.trace.call('inbox.enqueue', lambda: db.enqueue(cur, cid, key, 'user', body),
                               lambda value: dict(result_category='enqueued', submit_count=int(bool(value))))

    def run_worker(self, execute, runtime, bridge, conversation, turn):
        with telemetry.bind(case=self._testMethodName, **self.trace.identities,
                            injection_point=self._testMethodName, conversation_id=conversation['id'],
                            turn_id=turn['id']):
            return execute(runtime, bridge, conversation, turn)

    def verify_delivery(self, pairs, expected, jobs, operations):
        def route():
            names = [row['name'] for row in self.trace.calls]
            self.assertCountEqual(names, ['inbox.enqueue'] * len(pairs) + operations)
            return dict(matched_count=len(names))

        def identity():
            with db.tx() as cur:
                for cid, parent, child in pairs:
                    cur.execute('SELECT id,origin_turn_id,status FROM turns WHERE conversation_id=%s '
                                'ORDER BY sequence_id LIMIT 3', (cid,))
                    rows = cur.fetchall()
                    self.assertEqual([(r['id'], r['status']) for r in rows], [(parent, expected), (child, expected)])
                    self.assertEqual(rows[1]['origin_turn_id'], parent)
            return dict(matched_count=len(pairs))

        def unique():
            self.assertEqual(len({child for _, _, child in pairs}), len(pairs))
            with db.tx() as cur:
                for cid, parent, _ in pairs:
                    cur.execute('SELECT turn_id FROM media_jobs WHERE conversation_id=%s LIMIT 2', (cid,))
                    self.assertEqual([r['turn_id'] for r in cur.fetchall()], [parent] * jobs)
            return dict(submit_count=jobs*len(pairs), result_count=len(pairs))

        self.trace.assertion('dedicated_tools_first', route)
        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('no_duplicate_side_effects', unique)

    def setUp(self):
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id': db.ident()}))
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_REDIS_URL': self.redis_url, 'XIAOBAI_REDIS_PREFIX': 'inbox-flow:' + db.ident() + ':',
            'XIAOBAI_DSH_MODEL': Model.model,
            'XIAOBAI_SANDBOX_HARNESSES': 'deepseek', 'XIAOBAI_SANDBOX_MODEL_DEEPSEEK': 'controlled'}))

    def test_twelve_live_sessions_receive_append_with_one_executor_each(self):
        settings = {'XIAOBAI_LIBRARY_SYNC_ENABLED': '0', 'XIAOBAI_DSH_WORKER_COUNT': '3',
                    'XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY': '12', 'XIAOBAI_CLUSTER_DSH_HARNESS_COUNT': '6',
                    'XIAOBAI_QUEUE_OWNER_LIMIT': '2', 'XIAOBAI_QUEUE_DIALOGUE_LIMIT': '24'}
        with patch.dict(os.environ, settings), tempfile.TemporaryDirectory(dir='.data', prefix='inbox-12-') as temp:
            claims = []
            for _ in range(12):
                _, cid, _, _ = self.conversation()
                with db.tx() as cur: db.enqueue(cur, cid, 'user:root', 'user', {'text': 'INITIAL-BLOCK'})
                claims.append(turns.claim())
            module = runpy.run_path('dsh-worker/main.py')
            Model.blocked.clear(); Model.release.clear(); Model.requests = []
            root = Path(temp).resolve(); server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            groups = []
            try:
                with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'local-stub-only',
                        'DEEPSEEK_BASE_URL': f'http://127.0.0.1:{server.server_port}'}), \
                        Bridge(str(root / 'mcp.sock'), Handler) as bridge, \
                        patch.dict(module['execute_turn'].__globals__, {'ObjectStore': Store}):
                    for _ in range(3):
                        path = root / db.ident(); path.mkdir()
                        group = Group(path, str(root / 'mcp.sock')); groups.append(group)
                        group.start_supervisor()
                        self.assertTrue(all(pool.ready.wait(10) for pool in group.pools))
                    with ThreadPoolExecutor(max_workers=12) as executor:
                        futures = [executor.submit(self.run_worker, module['execute_turn'], groups[i // 4].turn(conversation),
                                   bridge, conversation, turn) for i, (conversation, turn) in enumerate(claims)]
                        try:
                            deadline = time.monotonic() + 5
                            while len(Model.requests) < 12 and time.monotonic() < deadline: time.sleep(.02)
                            self.assertEqual(len(Model.requests), 12)
                            started = time.monotonic(); children = []
                            for conversation, _ in claims:
                                with db.tx() as cur:
                                    children.append(self.enqueue_child(cur, conversation['id'], 'user:append', {'text': 'APPENDED-TOOL'}))
                            deadline = time.monotonic() + 4
                            while time.monotonic() < deadline:
                                with db.tx() as cur:
                                    cur.execute('SELECT id,native_message_id FROM turns WHERE id IN (' + ','.join(['%s'] * 12) + ')', children)
                                    rows = cur.fetchall()
                                    if len(rows) == 12 and all(row['id'] == row['native_message_id'] for row in rows): break
                                time.sleep(.02)
                            else: self.fail('Concurrent inputs waited for their blocked model calls')
                            elapsed = time.monotonic() - started
                            self.assertTrue(all(not future.done() for future in futures))
                            with db.tx() as cur:
                                cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
                                self.assertEqual(cur.fetchone()['running_count'], 12)
                        finally: Model.release.set()
                        for future in futures: future.result(timeout=15)
                    for conversation, _ in claims:
                        with db.tx() as cur:
                            cur.execute('SELECT status FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 3', (conversation['id'],))
                            self.assertEqual([row['status'] for row in cur.fetchall()], ['completed', 'completed'])
                    self.assertEqual(len(Model.requests), 36)
                    self.assertTrue(all(group.active == [0, 0] for group in groups))
                    self.verify_delivery([(c['id'], t['id'], child) for (c, t), child in zip(claims, children, strict=True)],
                                         'completed', 0, [])
                    print('inbox_12_sessions_all_ack_seconds=' + str(round(elapsed, 4)))
            finally:
                Model.release.set()
                for group in groups: group.close()
                server.shutdown(); server.server_close()

    def test_input_contexts_keep_attachments_handoff_and_unknown_side_effect_guards(self):
        from shared import director_inbox
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'
        _, cid, _, _ = self.conversation()
        attachment = {'asset_id': db.ident(), 'filename': 'measurements.dat', 'media_type': 'application/octet-stream'}
        with db.tx() as cur:
            tid = db.enqueue(cur, cid, 'user:root', 'user', {'text': '整理原始数据'})
        conversation, turn = turns.claim(); self.assertEqual(turn['id'], tid)
        with db.tx() as cur:
            appended = self.enqueue_child(cur, cid, 'user:more', {'text': '再增加附表', 'attachments': [attachment]})
        child = director_inbox.reserve(conversation, turn); director_inbox.acknowledge(conversation, turn, child)
        with tempfile.TemporaryDirectory(dir='.data', prefix='input-contexts-') as folder:
            tools = Tools(conversation, turn, Path(folder), store=Store())
            context = self.trace.call('inbox.add_input', lambda: tools.add_input(child),
                                      lambda result: dict(result_category='attached', matched_count=int(result.turn == appended)))
            self.assertEqual(context.turn, appended)
            self.assertEqual(context.request['attachments'], [attachment])
            self.assertIn('measurements.dat', turns.input_text(child))
            tools.background_job = {'status': 'queued'}
            self.assertTrue(tools.should_yield(tid)); self.assertFalse(tools.should_yield(appended))
            with self.assertRaises(ValueError): tools.for_input(db.ident())
            failure = OperationError(Failure('owned_unknown', '原操作结果未知', 'reconciliation', '核对原任务', False, 'unknown'))
            with patch.object(tools, '_call', side_effect=failure) as dispatch:
                for tool, instruction in ((tools, 'one'), (context, 'two')):
                    with self.assertRaises(OperationError) as blocked:
                        self.trace.call('run_sandbox_task',
                            lambda: tool.call('run_sandbox_task', {'instruction': instruction}),
                            lambda _: dict(result_category='unexpected'),
                            failure=lambda exc: dict(error_code=exc.failure.code, error_phase=exc.failure.phase,
                                side_effect_state=exc.failure.side_effect_state, reason='unknown_submission')
                                if isinstance(exc, OperationError) else {},
                            injection_point=self._testMethodName)
                    self.assertEqual(blocked.exception.failure.code, 'owned_unknown')
                    self.assertEqual(blocked.exception.failure.side_effect_state, 'unknown')
                self.assertEqual(dispatch.call_count, 1)
        turns.finish(conversation, turn)
        self.verify_delivery([(cid, tid, appended)], 'completed', 0,
                             ['inbox.add_input', 'run_sandbox_task', 'run_sandbox_task'])

    def test_user_append_during_model_call_uses_its_own_tools_and_completes_once(self):
        self.exercise()

    def test_user_append_during_background_submission_survives_original_handoff(self):
        self.exercise(background=True)

    def test_accepted_append_with_lost_rpc_receipt_fails_unknown_without_replay(self):
        self.exercise(lost_receipt=True)

    def test_cancel_attached_input_wins_worker_completion(self):
        self.exercise(cancel=True)

    def test_native_process_death_fails_both_inputs_without_replaying(self):
        self.exercise(crash=True)

    def test_parallel_card_reply_reaches_busy_native_session_before_parent_finishes(self):
        self.exercise(grouped=True)

    def exercise(self, *, grouped=False, background=False, lost_receipt=False, cancel=False, crash=False):
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'
        _, cid, _, _ = self.conversation()
        with db.tx() as cur:
            tid = db.enqueue(cur, cid, 'user:initial', 'user', {'text': 'INITIAL-SUBMIT' if background else 'INITIAL-BLOCK'})
        conversation, turn = turns.claim(); self.assertEqual(turn['id'], tid)
        module = runpy.run_path('dsh-worker/main.py')
        if lost_receipt or crash:
            self.enterContext(patch.object(Model, 'drop_response', True))
            # A relay thread does not inherit contextvars. Bind only this
            # isolated conversation and leave every other record untouched.
            def bind_fault(record):
                raw = record.getMessage()
                data = json.loads(raw)
                if (data.get('conversation_id') == cid and data.get('event') in {
                        'director.append.unknown', 'model.http.stream_error', 'director.model_result', 'model.http.end'}
                        and data.get('error_code') and not any(k in data for k in ('case','execution_id','injection_point'))):
                    data.update(case=self._testMethodName, **self.trace.identities,
                                original_record_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                                injection_point=self._testMethodName)
                    data.update(original_null_fields=[], original_missing_fields=['case','execution_id','injection_point'])
                    record.msg, record.args = telemetry.packed(data), ()
                return True
            telemetry.log.addFilter(bind_fault)
            self.addCleanup(telemetry.log.removeFilter, bind_fault)
        Model.blocked.clear(); Model.release.clear(); Model.requests = []
        with tempfile.TemporaryDirectory(dir='.data', prefix='inbox-flow-') as temp:
            root = Path(temp).resolve()
            server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'local-stub-only',
                    'DEEPSEEK_BASE_URL': f'http://127.0.0.1:{server.server_port}'}), \
                    Bridge(str(root / 'mcp.sock'), Handler) as bridge, \
                    patch.dict(module['execute_turn'].__globals__, {'ObjectStore': Store}):
                pool = Pool(root, str(root / 'mcp.sock')); runtime = pool.turn(conversation)
                original_submit, original_append = media.submit, runtime.append
                def submit(*args, **kwargs):
                    result = original_submit(*args, **kwargs)
                    if background:
                        Model.blocked.set(); Model.release.wait(10)
                    return result
                def append(*args, **kwargs):
                    result = self.trace.call('native.append', lambda: original_append(*args, **kwargs),
                        lambda reply: dict(result_category=reply['status'], result_count=int(reply['status']=='accepted')))
                    self.assertEqual(result['status'], 'accepted')
                    if lost_receipt: raise TimeoutError('owned lost receipt after native acceptance')
                    return result
                try:
                    with ThreadPoolExecutor(max_workers=1) as executor, patch.object(media, 'submit', submit), \
                            patch.object(runtime, 'append', append):
                        future = executor.submit(self.run_worker, module['execute_turn'], runtime, bridge, conversation, turn)
                        try:
                            self.assertTrue(Model.blocked.wait(8))
                            with db.tx() as cur:
                                if grouped:
                                    from shared import interactions
                                    specs = [(dict(gate_type='clarify_choice', title=title,
                                        options=[dict(id='a', label='APPENDED-TOOL')]), {}, db.fingerprint({}))
                                        for title in ('选景', '选色')]
                                    cards = interactions.create_group(cur, cid, tid, conversation['lease'], specs)
                                    def answer():
                                        return interactions.respond(cur, cid, conversation['owner_id'], cards[1]['id'],
                                            dict(request_id=db.ident(), revision=1, action='select', selected_ids=['a']))['turn_id']
                                    child = self.trace.call('inbox.enqueue', answer,
                                        lambda value: dict(result_category='enqueued', submit_count=int(bool(value))))
                                else:
                                    child = self.enqueue_child(cur, cid, 'user:append', {'text': 'APPENDED-TOOL'})
                            deadline = time.monotonic() + 4
                            while time.monotonic() < deadline:
                                with db.tx() as cur:
                                    cur.execute('SELECT native_message_id,status FROM turns WHERE id=%s', (child,))
                                    row = cur.fetchone()
                                    if (row['status'] == 'failed' if lost_receipt else row['native_message_id'] == child):
                                        break
                                time.sleep(.02)
                            else:
                                self.fail('User message waited for the first model request to finish')
                            if not lost_receipt: self.assertFalse(future.done())
                            if cancel:
                                with db.tx() as cur: turns.cancel(cur, cid, child)
                            if crash:
                                native = runtime.harness.client._proc
                                native.kill(); native.wait(timeout=5)
                        finally:
                            Model.release.set()
                        future.result(timeout=15)
                finally:
                    Model.release.set(); runtime.close(); pool.close(); server.shutdown(); server.server_close()
        with db.tx() as cur:
            cur.execute('SELECT id,status FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 4', (cid,))
            status = 'failed' if lost_receipt or crash else 'cancelled' if cancel else 'completed'
            self.assertEqual({r['id']: r['status'] for r in cur.fetchall()}, {tid: status, child: status})
            cur.execute("SELECT turn_id,payload FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='turn.progress' ORDER BY seq LIMIT 32", (cid,))
            progress = [r for r in cur.fetchall() if db.decode(r['payload']).get('message') in REPORT_STAGES.values()]
            self.assertEqual([r['turn_id'] for r in progress], [] if lost_receipt or cancel or crash else [child])
            cur.execute('SELECT checkpoint,lease FROM conversations WHERE id=%s', (cid,))
            row = cur.fetchone(); self.assertEqual(bool(db.decode(row['checkpoint'])), not (lost_receipt or cancel or crash))
            self.assertIsNone(row['lease'])
            cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
            self.assertEqual(cur.fetchone()['running_count'], 0)
            if lost_receipt or crash:
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='turn.failed' "
                            "ORDER BY seq LIMIT 3", (cid,))
                failures = cur.fetchall()
                self.assertEqual(len(failures), 2)
                errors = [db.decode(row['payload'])['error'] for row in failures]
                for failure in errors:
                    self.assertEqual(failure['side_effect_state'], 'unknown')
                    self.assertFalse(failure['retryable'])
                    self.assertEqual(failure['code'], 'director_append_unknown' if lost_receipt else 'director_model_outcome_unknown')
                    if lost_receipt:
                        self.assertIn('追加消息', failure['message'])
                        self.assertIn('模型请求', failure['message'])
            if background:
                cur.execute('SELECT id,turn_id,status FROM media_jobs WHERE conversation_id=%s LIMIT 3', (cid,))
                jobs = cur.fetchall(); self.assertEqual(len(jobs), 1)
                self.assertEqual((jobs[0]['turn_id'], jobs[0]['status']), (tid, 'queued'))
        self.verify_delivery([(cid, tid, child)], status, int(background), ['native.append'])
        if crash or lost_receipt:
            self.assertEqual(len(Model.requests), 1)
            with db.tx() as cur:
                cur.execute('SELECT input_id,state FROM director_model_requests WHERE conversation_id=%s LIMIT 2', (cid,))
                self.assertEqual([(r['input_id'], r['state']) for r in cur.fetchall()], [(tid, 'unknown')])
        elif not lost_receipt and not cancel: self.assertEqual(len(Model.requests), 3)


if __name__ == '__main__': unittest.main(verbosity=2)
