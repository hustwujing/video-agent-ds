"""Real owned SQL/object storage/CLI approval publication and fault fencing."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Barrier
import unittest

import check_real_machine_expansion as lab
import check_post_audio_availability as availability_fixture
from shared import db, library_paths, turns
from shared.errors import Cancelled
from shared.objects import ObjectStore
from shared.workspace_projection import replace
from tools import Tools


class PostAudioApproval(lab.RealMySQL):
    def setUp(self):
        fixture = availability_fixture.PostAudioAvailability(); fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture.fixture
        self.folder = fixture.root; self.run = self.fixture.run
        self.uid, self.cid, self.tid, self.lease = self.conversation(lease=True)
        self.raw_turn(self.uid, self.cid, self.tid, status='running')
        previous = {k: os.environ.get(k) for k in ('XIAOBAI_S3_BUCKET', 'XIAOBAI_LIBRARY_SYNC_ENABLED')}
        def restore():
            for key, value in previous.items():
                if value is None: os.environ.pop(key, None)
                else: os.environ[key] = value
        self.addCleanup(restore)
        os.environ.update(XIAOBAI_S3_BUCKET='', XIAOBAI_LIBRARY_SYNC_ENABLED='0')
        self.store = ObjectStore(); self.store.local = self.folder / 'objects'
        self.fixture.execute('''
from core.orchestrator import load_run_state, save_run_state, build_default_script_doc
state = load_run_state(args['run'])
state['script_doc'] = build_default_script_doc(state)
save_run_state(state)
print('{}')
''')
        self.manifest = self.store.snapshot(self.fixture.run_root.parent.parent, portable=True)
        self.publish_workspace(self.manifest)
        state = json.loads((self.fixture.run_root / 'run_state.json').read_text())
        from shared import generation_scope
        prepared=generation_scope.prepare(state,self.manifest,self.fixture.run_root.parent.parent)
        with db.tx() as cur:
            lab.confirmed_script(cur, self.cid, self.run, state)
            generation_scope.sync(cur,self.cid,prepared)

    def publish_workspace(self, manifest):
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s',
                        (db.encode(manifest), self.run, self.cid))
            replace(cur, self.cid, manifest)

    def ask(self, name, after_preflight=None, summary='加入山林音乐与环境声'):
        class PublicationHook(Tools):
            def cli(self, command, root):
                result = super().cli(command, root)
                if after_preflight and command[0] == 'post-audio-preflight': after_preflight()
                return result
        root = self.folder / name / self.cid; root.mkdir(parents=True, exist_ok=True)
        tool = PublicationHook({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, root, store=self.store)
        with library_paths.bound(self.folder / 'templates'):
            return tool.call('request_approval', {'run_id': self.run, 'phase': 'post', 'summary': summary})

    def rows(self):
        with db.tx() as cur:
            cur.execute('SELECT id,summary FROM approvals WHERE conversation_id=%s LIMIT 3', (self.cid,))
            approvals = list(cur.fetchall())
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='approval.required' LIMIT 3", (self.cid,))
            events = [db.decode(row['payload']) for row in cur.fetchall()]
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone(), 'read-only preflight submitted media')
        return approvals, events

    def test_two_workers_publish_one_visible_warning_card_and_replay(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda i: self.ask(str(i), lambda: barrier.wait(timeout=15), '合片' * 250), range(2)))
        self.assertEqual(results[0]['approval_id'], results[1]['approval_id'])
        self.assertEqual(self.ask('replay')['approval_id'], results[0]['approval_id'])
        approvals, events = self.rows()
        self.assertEqual((len(approvals), len(events)), (1, 1))
        self.assertIn('背景音乐文件缺失', approvals[0]['summary'])
        self.assertIn('1 处音效文件缺失', approvals[0]['summary'])
        self.assertLessEqual(len(approvals[0]['summary']), 500)
        self.assertEqual(events[0]['summary'], approvals[0]['summary'])
        self.assertEqual(events[0]['quote']['audio_availability'], results[0]['quote']['audio_availability'])

    def test_expired_lease_and_cancellation_after_preflight_never_publish(self):
        for reason in ('expired', 'cancelled'):
            with self.subTest(reason=reason):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s', (self.cid,))
                    cur.execute("UPDATE turns SET status='running',cancel_requested=NULL WHERE id=%s", (self.tid,))
                def interrupt():
                    with db.tx() as cur:
                        if reason == 'expired':
                            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
                        else: turns.cancel(cur, self.cid, self.tid)
                with self.assertRaises(db.LeaseLost if reason == 'expired' else Cancelled):
                    self.ask(reason, interrupt)
                self.assertEqual(self.rows(), ([], []))

    def test_changed_workspace_and_failed_preflight_never_publish(self):
        def change():
            self.publish_workspace({**self.manifest, 'new.bin': next(iter(self.manifest.values()))})
        with self.assertRaisesRegex(ValueError, '工作区已更新'): self.ask('stale', change)
        self.assertEqual(self.rows(), ([], []))
        self.publish_workspace(self.manifest)
        def failed(): raise TimeoutError('owned preflight interruption')
        with self.assertRaises(TimeoutError): self.ask('timeout', failed)
        self.assertEqual(self.rows(), ([], []))
        self.assertEqual(self.ask('after-recovery')['status'], 'pending')


if __name__ == '__main__': unittest.main(verbosity=2)
