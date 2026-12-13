"""Owned MySQL verifies native-script input rejection before durable admission."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest

import check_real_machine_expansion as lab
from shared import db, media, turns
from shared.errors import Cancelled, from_exception
from shared.settings import DATA, MAX_INPUT_FILES
from tools import Tools


class EditScriptInputs(lab.RealMySQL):
    def setUp(self):
        self.manifest = {name: {'size': size, 'sha256': str(i) * 64}
                         for i, (name, size) in enumerate((('inputs/source.mp4', 4),
                             ('inputs/document.pdf', 7), ('inputs/no-extension', 0)))}
        self.uid, self.cid, self.tid, self.lease = self.conversation(workspace=self.manifest, lease=True)
        self.raw_turn(self.uid, self.cid, self.tid, status='running')
        self.folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='script-inputs-')
        self.addCleanup(self.folder.cleanup)
        previous = os.environ.get('XIAOBAI_LIBRARY_SYNC_ENABLED')
        self.addCleanup(lambda: os.environ.pop('XIAOBAI_LIBRARY_SYNC_ENABLED', None)
                        if previous is None else os.environ.update(XIAOBAI_LIBRARY_SYNC_ENABLED=previous))
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'

    def spec(self, **changes):
        return {'language': 'python', 'code': 'import edit_kit; edit_kit.report({"summary":"ok"})',
                'title': 'owned input check', 'output_target': 'report', 'input_mode': 'none', **changes}

    def submit(self, spec):
        return media.submit(self.cid, self.lease, self.tid, 'edit_script', '', spec)

    def tool(self):
        return Tools({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, Path(self.folder.name))

    def assert_empty(self):
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.queued' LIMIT 1", (self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT job_id FROM media_job_queue WHERE owner_id=%s LIMIT 1', (self.uid,))
            self.assertIsNone(cur.fetchone())

    def cancel(self, jid):
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur, self.cid, jid), 'cancelled')
            cur.execute('SELECT job_id FROM media_job_queue WHERE job_id=%s AND is_deleted=0 LIMIT 1', (jid,))
            self.assertIsNone(cur.fetchone())

    def test_empty_undeclared_and_oversized_inputs_never_enqueue(self):
        cases = [self.spec(input_mode='selected'), self.spec(input_mode=None),
                 self.spec(workspace_paths=['inputs/source.mp4']),
                 self.spec(input_mode='selected', workspace_paths='inputs/source.mp4'),
                 self.spec(input_mode='selected', workspace_paths=['inputs/source.mp4'] * (MAX_INPUT_FILES + 1))]
        for spec in cases:
            with self.subTest(mode=spec['input_mode']):
                with self.assertRaises(ValueError) as caught: self.submit(spec)
                failure = from_exception(caught.exception)
                self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                                 ('invalid_input', 'input_validation', 'none'))
                self.assert_empty()

    def test_tool_reports_missing_mode_and_can_correct_before_submission(self):
        tool = self.tool(); spec = self.spec(); spec.pop('input_mode')
        with self.assertRaisesRegex(ValueError, 'input_mode'): tool.call('run_edit_script', spec)
        self.assert_empty()
        result = tool.call('run_edit_script', self.spec())
        self.assertEqual(result['status'], 'queued')
        self.cancel(result['job_id'])

    def test_unbound_literal_selectors_reject_before_admission_and_exact_refs_can_correct(self):
        codes = ['import edit_kit\np=edit_kit.require_input(role="main_document")',
                 'import edit_kit as kit\np=kit.require_input()',
                 'from edit_kit import require_input as choose\np=choose(ref="workspace:elsewhere.txt")']
        for code in codes:
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, 'require_input'):
                self.tool().call('run_edit_script', self.spec(input_mode='selected', code=code,
                                workspace_paths=['inputs/document.pdf', 'inputs/source.mp4']))
            self.assert_empty()
        code = 'import edit_kit\np=edit_kit.require_input(ref="workspace:inputs/document.pdf")'
        result = self.tool().call('run_edit_script', self.spec(input_mode='selected', code=code,
                                 workspace_paths=['inputs/document.pdf']))
        self.assertEqual(result['status'], 'queued')
        self.cancel(result['job_id'])

    def test_selected_files_keep_arbitrary_types_and_exact_selection(self):
        aid = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'empty','application/octet-stream',%s)",
                        (aid, self.cid, db.encode({'size': 0, 'sha256': 'e' * 64})))
        spec = self.spec(input_mode='selected', workspace_paths=list(self.manifest), upload_ids=[aid])
        result = self.tool().call('run_edit_script', spec)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (result['job_id'],))
            payload = db.decode(cur.fetchone()['payload'])
        self.assertEqual(payload['workspace_paths'], list(self.manifest))
        self.assertEqual(payload['upload_ids'], [aid])
        self.assertTrue(payload['continue_after'])
        self.cancel(result['job_id'])

    def test_unavailable_workspace_and_foreign_attachment_rejected_before_admission(self):
        _, other, _, _ = self.conversation(); aid = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'foreign.bin','application/octet-stream',%s)",
                        (aid, other, db.encode({'size': 1, 'sha256': 'f' * 64})))
        for selection in ({'workspace_paths': ['inputs/missing.mp4']}, {'upload_ids': [aid]}):
            with self.assertRaises(ValueError): self.submit(self.spec(input_mode='selected', **selection))
            self.assert_empty()

    def test_parallel_duplicate_submissions_and_cancel_keep_one_job(self):
        barrier = Barrier(4); spec = self.spec(input_mode='selected', workspace_paths=['inputs/source.mp4'])
        def submit(_):
            barrier.wait(timeout=10)
            return self.submit(spec)
        with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(submit, range(4)))
        self.assertEqual(len({row['job_id'] for row in results}), 1)
        jid = results[0]['job_id']
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 2', (self.cid,))
            self.assertEqual(len(cur.fetchall()), 1)
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.queued' LIMIT 2", (self.cid,))
            self.assertEqual(len(cur.fetchall()), 1)
        self.cancel(jid)
        self.assertEqual(self.submit(spec), {'job_id': jid, 'status': 'cancelled'})

    def test_expired_lease_and_cancelled_turn_cannot_enqueue_valid_selection(self):
        spec = self.spec(input_mode='selected', workspace_paths=['inputs/source.mp4'])
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
        with self.assertRaises(db.LeaseLost): self.submit(spec)
        self.assert_empty()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s', (self.cid,))
            turns.cancel(cur, self.cid, self.tid)
        with self.assertRaises(Cancelled): self.submit(spec)
        self.assert_empty()


if __name__ == '__main__': unittest.main(verbosity=2)
