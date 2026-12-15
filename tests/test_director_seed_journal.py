"""Offline original identity/intent durability. No SQL, services or cloud."""
import json
from contextlib import contextmanager, redirect_stdout
import io
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

import director_seed_journal as module
import run_real_v3_director_extensions as entry


class DirectorSeedJournal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(module, 'DATA', self.root))
        self.enterContext(patch.object(module.db, 'tx', side_effect=AssertionError('No SQL in offline contract')))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('No network')))

    def test_identity_exists_privately_before_first_operation(self):
        journal = module.SeedJournal()
        original = json.loads(journal.path.read_text())['identity']
        self.assertEqual(original, journal.original)
        self.assertEqual(len({original[key] for key in ('uid', 'cid', 'tid', 'lease')}), 4)
        self.assertEqual(original['username'], 'real-material-' + original['uid'][:12])
        self.assertEqual(journal.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(journal.path.stat().st_mode & 0o777, 0o600)
        module.db.tx.assert_not_called()

    def test_exact_arguments_are_frozen_before_submission_and_not_repeated(self):
        journal = module.SeedJournal()
        args = {'cid': journal.original['cid'], 'dedupe_key': 'user:owned-original',
                'payload': {'text': 'controlled fixture'}}
        record = journal.begin('enqueue_user', args)
        args['payload']['text'] = 'changed after intent'
        stored = json.loads(journal.path.read_text())['operations'][0]
        self.assertEqual(stored['arguments']['payload']['text'], 'controlled fixture')
        self.assertEqual(stored['state'], 'intent')
        with self.assertRaises(RuntimeError): journal.begin('handoff_seed', {})
        journal.received(record, {'turn_id': 'a' * 32, 'private_body': 'not retained'})
        self.assertEqual(record['receipt'], {'turn_id': 'a' * 32})
        self.assertNotIn('private_body', journal.path.read_text())
        with self.assertRaises(ValueError): journal.begin('enqueue_user', args)

    def test_missing_identity_and_commit_unknown_never_unlock(self):
        for name, receipt in [('create_fixture', {}), ('enqueue_user', {}),
                              ('submit_video_read', {'job_id': 'invalid'}),
                              ('prepare_workspace', {'run_id': '../not-original'}),
                              ('handoff_seed', {'tid': 'a' * 32, 'seed_released': True})]:
            with self.subTest(name=name):
                journal = module.SeedJournal(); record = journal.begin(name, {})
                with self.assertRaises(ValueError): journal.received(record, receipt)
                self.assertTrue(journal.blocked)
                journal.unknown(record, ConnectionError('sensitive response body'))
                with self.assertRaises(RuntimeError): journal.begin('prepare_workspace', {})
                self.assertNotIn('sensitive response body', journal.path.read_text())
                self.assertEqual(json.loads(journal.path.read_text())['operations'][0]['state'], 'unknown')

    def test_initial_and_intent_fsync_fail_before_caller_can_submit(self):
        with patch.object(module, 'sync_directory', side_effect=OSError('controlled fsync')):
            with self.assertRaises(OSError): module.SeedJournal()
        journal = module.SeedJournal()
        with patch.object(module, 'sync_directory', side_effect=OSError('controlled fsync')):
            with self.assertRaises(OSError): journal.begin('create_fixture', {})
        self.assertTrue(journal.blocked)
        module.db.tx.assert_not_called()

    def test_received_fsync_failure_retains_identity_and_blocks_followup(self):
        journal = module.SeedJournal(); record = journal.begin('create_fixture', {})
        with patch.object(module, 'sync_directory', side_effect=OSError('controlled fsync')):
            with self.assertRaises(OSError): journal.received(record, journal.original.copy())
        self.assertTrue(journal.blocked)
        journal.unknown(record, OSError('receipt persistence failed'))
        self.assertEqual(json.loads(journal.path.read_text())['identity'], journal.original)
        with self.assertRaises(RuntimeError): journal.begin('prepare_workspace', {})

    def test_foreign_identity_and_foreign_record_rejected(self):
        journal = module.SeedJournal(); record = journal.begin('create_fixture', {})
        foreign = dict(journal.original, cid='f' * 32)
        with self.assertRaises(ValueError): journal.received(record, foreign)
        with self.assertRaises(ValueError): journal.received(dict(record), journal.original)
        self.assertTrue(journal.blocked)
        journal.received(record, journal.original)
        self.assertFalse(journal.blocked)

    def test_expired_deadline_and_argument_bytes_stop_before_new_intent(self):
        journal = module.SeedJournal()
        with self.assertRaises(ValueError): journal.begin('enqueue_user', {'text': 'x' * module.MAX_ARGUMENT_BYTES})
        self.assertEqual(journal.state['operations'], [])
        journal.deadline = 0
        with self.assertRaises(TimeoutError): journal.begin('enqueue_user', {})
        self.assertEqual(journal.state['operations'], [])

    def test_data_parent_symlink_does_not_redirect_private_evidence(self):
        target = self.root / 'other'; target.mkdir()
        (self.root / 'real-machine-results').symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError): module.SeedJournal()
        self.assertEqual(list(target.iterdir()), [])


class DirectorSeedEntry(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data')
        self.addCleanup(temporary.cleanup); self.root = Path(temporary.name)
        self.enterContext(patch.object(module, 'DATA', self.root))
        self.enterContext(patch.object(entry, 'DATA', self.root))
        self.enterContext(patch.object(entry.db, 'tx', side_effect=AssertionError('No real SQL')))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('No network')))
        self.output = io.StringIO(); self.enterContext(redirect_stdout(self.output))
        self.case = entry.preallocate_seed_case(); self.journal = self.case['_seed']

    def test_create_uses_durable_preallocated_identity_before_existing_creator(self):
        def create(items, *, original_identity):
            state = json.loads(self.journal.path.read_text())
            self.assertEqual(state['identity'], original_identity)
            self.assertEqual(state['operations'][0]['arguments']['material_items'], items)
            self.assertEqual(state['operations'][0]['state'], 'intent')
            return original_identity.copy()
        with patch.object(entry, 'select_items', return_value=[{'id': 'owned-material', 'current_version': 'original'}]), \
                patch.object(entry, 'create_case', side_effect=create) as called:
            self.assertIs(entry.create_seed_case(self.case), self.case)
        called.assert_called_once(); self.assertFalse(self.journal.blocked)

    def test_create_commit_unknown_preserves_exact_ids_and_never_cleans(self):
        failure = ConnectionError('controlled commit reply lost')
        with patch.object(entry, 'select_items', return_value=[]), \
                patch.object(entry, 'create_case', side_effect=failure), \
                patch.object(entry, '_cleanup_seed_case') as cleanup:
            with self.assertRaises(ConnectionError) as caught:
                try: entry.create_seed_case(self.case)
                finally: self.assertFalse(entry.cleanup_seed_case(self.case))
        self.assertIs(caught.exception, failure); cleanup.assert_not_called()
        stored = json.loads(self.journal.path.read_text())
        self.assertEqual(stored['identity']['cid'], self.case['cid'])
        self.assertEqual(stored['operations'][0]['state'], 'unknown')

    def test_enqueue_intent_precedes_transaction_and_commit_loss_prevents_new_operation(self):
        failure = ConnectionError('controlled enqueue commit loss')
        @contextmanager
        def tx():
            state = json.loads(self.journal.path.read_text())
            self.assertEqual(state['operations'][0]['state'], 'intent')
            yield Mock()
            raise failure
        with patch.object(entry.db, 'tx', tx), patch.object(entry.db, 'enqueue', return_value='a' * 32) as enqueue:
            with self.assertRaises(ConnectionError): entry.enqueue_seed_user(self.case, 'qc', 'controlled original input')
        arguments = self.journal.state['operations'][0]['arguments']
        self.assertEqual(enqueue.call_args.args[1:], (self.case['cid'], arguments['dedupe_key'], 'user', arguments['payload']))
        with patch.object(entry, 'finish_seed') as handoff:
            with self.assertRaises(RuntimeError): entry.recorded_handoff(self.case)
        handoff.assert_not_called()

    def test_video_submission_records_actual_fingerprint_and_unknown_stops_handoff(self):
        def submit(cid, lease, tid, kind, run, args):
            stored = json.loads(self.journal.path.read_text())['operations'][0]
            self.assertEqual(stored['state'], 'intent')
            self.assertEqual(stored['arguments']['dedupe_key'], entry.db.fingerprint([tid, kind, run, args]))
            self.assertEqual((cid, lease, tid), tuple(self.case[k] for k in ('cid', 'lease', 'tid')))
            raise TimeoutError('controlled media submit reply loss')
        with patch.object(entry.media, 'submit', side_effect=submit) as submitted:
            with self.assertRaises(TimeoutError): entry.submit_seed_video(self.case, 'run_original')
        submitted.assert_called_once()
        with patch.object(entry, 'finish_seed') as handoff:
            with self.assertRaises(RuntimeError): entry.recorded_handoff(self.case)
        handoff.assert_not_called()

    def test_wait_lists_reject_overflow_and_keep_original_order(self):
        cur = Mock()
        @contextmanager
        def tx(): yield cur
        jobs = [{'pk_id': 2, 'id': 'b' * 32, 'turn_id': 'a' * 32, 'status': 'completed', 'kind': 'extract_qc'},
                {'pk_id': 1, 'id': 'c' * 32, 'turn_id': 'a' * 32, 'status': 'completed', 'kind': 'extract_qc'}]
        cur.fetchall.side_effect = [jobs, [], jobs, []]
        with patch.object(entry.db, 'tx', tx), patch.object(entry.time, 'sleep'):
            _, actual = entry.wait_conversation(self.case)
        self.assertEqual([r['id'] for r in actual], ['c' * 32, 'b' * 32])
        cur.fetchall.side_effect = [[jobs[0]] * 5, []]
        with patch.object(entry.db, 'tx', tx), self.assertRaisesRegex(RuntimeError, 'bounded'):
            entry.wait_conversation(self.case)
        cur.fetchall.side_effect = [[], [{}] * 65]
        with patch.object(entry.db, 'tx', tx), self.assertRaisesRegex(RuntimeError, 'bounded'):
            entry.wait_conversation(self.case)

    def test_callback_original_job_turn_and_event_identity_not_final_text(self):
        record = self.journal.begin('enqueue_user', {})
        self.journal.received(record, {'turn_id': 'a' * 32})
        job = {'id': 'b' * 32, 'turn_id': 'a' * 32}
        callback = {'id': 'c' * 32, 'source': 'media', 'status': 'completed', 'owner_id': self.case['uid'],
                    'origin_turn_id': 'a' * 32, 'job_id': job['id']}
        for variant in ('valid', 'foreign_owner', 'foreign_origin', 'foreign_job', 'duplicate_complete', 'foreign_event', 'asset_overflow'):
            with self.subTest(variant=variant):
                current = dict(callback)
                if variant == 'foreign_owner': current['owner_id'] = 'f' * 32
                if variant == 'foreign_origin': current['origin_turn_id'] = 'f' * 32
                if variant == 'foreign_job': current['job_id'] = 'f' * 32
                cur = Mock(); cur.fetchone.side_effect = [current, {'seq': 11}, {'checkpoint_bytes': 2, 'checkpoint': {'owned': True}}]
                events = [{'seq': 10, 'turn_id': 'f' * 32 if variant == 'foreign_event' else job['turn_id']}]
                if variant == 'duplicate_complete': events *= 2
                assets = [{'id': 'e' * 32, 'media_type': 'image/png'}] * (65 if variant == 'asset_overflow' else 1)
                cur.fetchall.side_effect = [events, assets]
                @contextmanager
                def tx(): yield cur
                with patch.object(entry.db, 'tx', tx):
                    if variant == 'valid':
                        summary, checkpoint, images = entry.callback_receipt(self.case, job, images=True)
                        self.assertEqual((summary['seq'], checkpoint, images), (11, {'owned': True}, 1))
                        self.assertEqual(cur.execute.call_args_list[0].args[1], (self.case['cid'], 'media:' + job['id']))
                        self.assertEqual(cur.execute.call_args_list[2].args[1], (self.case['cid'], callback['id'], 10))
                    else:
                        with self.assertRaises(RuntimeError): entry.callback_receipt(self.case, job, images=True)

    def test_video_result_is_exact_job_scoped_and_bounded(self):
        base = {'id': 'b' * 32, 'conversation_id': self.case['cid'], 'turn_id': self.case['tid'],
                'kind': 'video_read', 'status': 'completed', 'result_bytes': 2, 'result': {}}
        for changes in ({}, {'conversation_id': 'f' * 32}, {'turn_id': 'f' * 32}, {'result_bytes': 262145}):
            cur = Mock(); cur.fetchone.return_value = {**base, **changes}
            @contextmanager
            def tx(): yield cur
            with patch.object(entry.db, 'tx', tx):
                if changes:
                    with self.assertRaises(RuntimeError): entry.wait_seed_job(self.case, base['id'])
                else: self.assertEqual(entry.wait_seed_job(self.case, base['id'])['status'], 'completed')

    def test_progress_overflow_rejects_instead_of_truncating_assertion(self):
        for rows in ([{'stage': 'video_reviewing', 'stage_bytes': 15}] * 129,
                     [{'stage': 'x' * 128, 'stage_bytes': 129}]):
            cur = Mock(); cur.fetchall.return_value = rows
            @contextmanager
            def tx(): yield cur
            with patch.object(entry.db, 'tx', tx), self.assertRaisesRegex(RuntimeError, 'bounded'):
                entry.review_stages(self.case, 'b' * 32)

    def test_main_all_selectors_have_real_enclosing_deadline(self):
        import signal
        import sys
        import os
        for name in entry.CASES:
            def observe(): self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            with patch.dict(entry.CASES, {name: observe}), \
                    patch.dict(os.environ, {'XIAOBAI_RUN_REAL_USER_CHAOS': '1'}), \
                    patch.object(sys, 'argv', ['entry', '--case', name]):
                entry.main()
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
