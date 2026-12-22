"""Real SQL/workspace/CLI contract; owned storage and explicit publication fault hooks."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from threading import Barrier
import unittest

import check_real_machine_expansion as lab
import check_post_audio_expectation as audio_fixture
from shared import db, library_paths, turns
from shared.errors import Cancelled, WorkspaceChanged, from_exception
from shared.objects import ObjectStore
from shared.workspace_projection import replace
from tools import Tools
from scripts.real_machine_hooks import DirectToolEvidence


class PostAudioTools(lab.RealMySQL):
    def observed(self, invoke):
        def classify(error):
            if isinstance(error, db.LeaseLost):
                code = 'lease_lost'
            elif isinstance(error, Cancelled):
                code = 'cancelled'
            elif isinstance(error, WorkspaceChanged):
                failure = from_exception(error)
                self.assertEqual((failure.phase,failure.side_effect_state),('publication','none'))
                code = failure.code
            elif isinstance(error, TimeoutError) and str(error)=='owned preflight interruption':
                code = 'preflight_timeout'
            else:
                return {}
            return dict(error_code=code,error_phase='publication',reason=code,side_effect_state='none',
                        data=dict(result_count=0))
        return self.trace.call('plan_patch',invoke,
            lambda result: dict(result_category='tool_receipt',result_count=int(isinstance(result,dict))),
            failure=classify,injection_point=self._testMethodName)

    def tearDown(self):
        expired = self._testMethodName.startswith('test_expired_lease')
        expected = 2 if expired else 3

        def identity():
            with db.tx() as cur:
                cur.execute('SELECT conversation_id,owner_id FROM turns WHERE id=%s LIMIT 1',(self.tid,))
                row = cur.fetchone()
            self.assertEqual((row['conversation_id'],row['owner_id']),(self.cid,self.uid))
            self.assertEqual({(c['conversation_id'],c['turn_id']) for c in self.trace.calls},{(self.cid,self.tid)})
            return dict(matched_count=len(self.trace.calls))

        def route():
            self.assertEqual([c['name'] for c in self.trace.calls],['plan_patch']*expected)
            self.assertEqual(len({c['call_id'] for c in self.trace.calls}),expected)
            self.assertEqual(sum(c['outcome']=='failed' for c in self.trace.calls),
                             2 if expired or self._testMethodName.startswith('test_changed_workspace') else 1)
            return dict(result_count=len(self.trace.calls),expected_count=expected)

        def unique():
            with db.tx() as cur:
                cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 2',(self.tid,))
                effects = len(cur.fetchall())
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())
            self.assertEqual(effects,0 if expired else 1)
            with db.tx() as cur:
                cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1',(self.cid,))
                paid = cur.fetchall()
            self.assertEqual(len(paid),0)
            return dict(result_count=effects,submit_count=len(paid))

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

    def setUp(self):
        self.media_fixture = audio_fixture.PostAudioExpectation()
        self.media_fixture.setUp()
        self.addCleanup(self.media_fixture.doCleanups)
        self.folder = self.media_fixture.root
        self.run = self.media_fixture.run
        self.uid, self.cid, self.tid, self.lease = self.conversation(lease=True)
        self.raw_turn(self.uid, self.cid, self.tid, status='running')
        if isinstance(self, PostAudioTools):
            self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,
                {'conversation_id':self.cid, 'turn_id':self.tid}))
        previous = {key: os.environ.get(key) for key in ('XIAOBAI_BOS_BUCKET', 'XIAOBAI_LIBRARY_SYNC_ENABLED')}
        def restore():
            for key, value in previous.items():
                if value is None: os.environ.pop(key, None)
                else: os.environ[key] = value
        self.addCleanup(restore)
        os.environ.update(XIAOBAI_BOS_BUCKET='', XIAOBAI_LIBRARY_SYNC_ENABLED='0')
        self.store = ObjectStore(); self.store.local = self.folder / 'objects'
        manifest = self.store.snapshot(self.media_fixture.run_root.parent.parent, portable=True)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s',
                        (db.encode(manifest), self.run, self.cid))
            replace(cur, self.cid, manifest)

    def tool(self, name, after_cli=None):
        class PublicationHook(Tools):
            def cli(self, command, root, *, check=None):
                result = super().cli(command, root, check=check)
                if after_cli: after_cli()
                return result
        root = self.folder / name / self.cid; root.mkdir(parents=True)
        return PublicationHook({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, root, store=self.store)

    def apply(self, tool, expect_audio):
        with library_paths.bound(self.folder / 'templates'):
            return self.observed(lambda: tool.plan('plan_patch', self.run, {
                'run_id': self.run, 'stage': 'post_audio', 'payload': {'expect_audio': expect_audio}}))

    def workspace(self):
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s', (self.cid,))
            return db.decode(cur.fetchone()['workspace'])

    def test_multi_worker_race_and_receipt_replay_preserve_one_committed_version(self):
        barrier = Barrier(2)
        tools = [self.tool(str(i), lambda: barrier.wait(timeout=15)) for i in range(2)]
        def run(index):
            try: return self.apply(tools[index], bool(index))
            except ValueError as error: return str(error)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        winner = next(i for i, result in enumerate(results) if isinstance(result, dict))
        self.assertIn('工作区已更新', results[1-winner])
        before = self.workspace()
        self.assertEqual(self.apply(self.tool('replay'), bool(winner)), results[winner])
        self.assertEqual(self.workspace(), before)
        restored = self.folder / 'verified'; self.store.hydrate(before, restored, portable=True)
        state = json.loads((restored / 'runs' / self.run / 'run_state.json').read_text())
        self.assertEqual(state['plan_version'], 2)
        self.assertEqual(state['post_assembly']['expect_audio'], bool(winner))
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 2', (self.tid,))
            self.assertEqual(len(cur.fetchall()), 1)

    def test_expired_lease_or_cancel_after_cli_cannot_publish_plan(self):
        before = self.workspace()
        for failure in ('expired', 'cancelled'):
            with self.subTest(failure=failure):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s', (self.cid,))
                    cur.execute("UPDATE turns SET status='running',cancel_requested=NULL WHERE id=%s", (self.tid,))
                def interrupt():
                    with db.tx() as cur:
                        if failure == 'expired':
                            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
                        else:
                            turns.cancel(cur, self.cid, self.tid)
                with self.assertRaises(db.LeaseLost if failure == 'expired' else Cancelled):
                    self.apply(self.tool(failure, interrupt), False)
                self.assertEqual(self.workspace(), before)
        with db.tx() as cur:
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 1', (self.tid,))
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__': unittest.main(verbosity=2)
