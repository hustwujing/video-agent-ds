"""Owned MySQL failure cases for messages appended to a leased DS session."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import time
from threading import Barrier
from unittest.mock import patch
import unittest

import check_real_machine_expansion as lab
from shared import db, turns
from shared.errors import Cancelled


class InboxSQL(lab.RealMySQL):
    def setUp(self):
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'
        os.environ['XIAOBAI_QUEUE_OWNER_LIMIT'] = '4'

    def fixture(self):
        _, cid, _, _ = self.conversation()
        with db.tx() as cur:
            tid = db.enqueue(cur, cid, 'user:initial', 'user', {'text': 'initial'})
        conversation, turn = turns.claim()
        self.assertEqual(turn['id'], tid)
        return conversation, turn

    def enqueue(self, cid, key='append', text='additional instruction'):
        with db.tx() as cur:
            return db.enqueue(cur, cid, 'user:' + key, 'user', {'text': text})

    def states(self, cid):
        with db.tx() as cur:
            cur.execute('SELECT id,status,native_message_id,origin_turn_id FROM turns '
                        'WHERE conversation_id=%s ORDER BY sequence_id LIMIT 10', (cid,))
            return {r['id']: r for r in cur.fetchall()}

    def test_competing_reservations_and_duplicate_request_preserve_one_input(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); cid = conversation['id']
        tid = self.enqueue(cid); barrier = Barrier(2)
        def reserve():
            barrier.wait(timeout=5)
            return inbox.reserve(conversation, turn)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve) for _ in range(2)]
            rows = [f.result(timeout=10) for f in futures]
        self.assertEqual(sum(row is not None for row in rows), 1)
        child = next(row for row in rows if row)
        self.assertEqual(child['id'], tid)
        self.assertEqual(self.enqueue(cid), tid)
        inbox.acknowledge(conversation, turn, child)
        inbox.acknowledge(conversation, turn, child)
        self.assertEqual(self.states(cid)[tid]['native_message_id'], tid)
        with db.tx() as cur:
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND turn_id=%s "
                        "AND kind='turn.started' LIMIT 3", (cid, tid))
            self.assertEqual(len(cur.fetchall()), 1)
        self.assertEqual(turns.finish(conversation, turn, checkpoint={}), 'completed')
        self.assertTrue(all(row['status'] == 'completed' for row in self.states(cid).values()))

    def test_unacknowledged_delivery_cannot_be_completed_or_requeued(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn)
        self.assertEqual(child['id'], tid)
        turns.finish(conversation, turn, checkpoint={})
        self.assertEqual(self.states(conversation['id'])[tid]['status'], 'interrupted')
        self.assertIsNone(turns.claim())

    def test_lost_lease_rejects_late_ack_and_recovers_all_attached_inputs(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',
                        (conversation['id'],))
            cur.execute('UPDATE director_conversation_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND '
                        'WHERE conversation_id=%s', (conversation['id'],))
        with self.assertRaises(db.LeaseLost): inbox.acknowledge(conversation, turn, child)
        self.assertIsNone(turns.claim())
        self.assertEqual(self.states(conversation['id'])[tid]['status'], 'interrupted')
        self.assertIsNone(turns.claim())

    def test_attached_cancel_reaches_original_lease_and_wins_checkpoint(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn); inbox.acknowledge(conversation, turn, child)
        with db.tx() as cur:
            self.assertEqual(turns.cancel(cur, conversation['id'], tid), 'cancelling')
            self.assertTrue(turns.control_state(cur, conversation['id'], turn['id'])['cancel_requested'])
        self.assertEqual(turns.finish(conversation, turn, checkpoint={'not': 'committed'}), 'cancelled')
        self.assertTrue(all(row['status'] == 'cancelled' for row in self.states(conversation['id']).values()))
        with db.tx() as cur:
            cur.execute('SELECT checkpoint FROM conversations WHERE id=%s', (conversation['id'],))
            self.assertIsNone(cur.fetchone()['checkpoint'])

    def test_sealed_session_rejection_restores_only_definitely_unaccepted_message(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn); inbox.reject_closed(conversation, turn, child)
        self.assertEqual(self.states(conversation['id'])[tid]['status'], 'queued')
        turns.finish(conversation, turn)
        next_conversation, next_turn = turns.claim()
        self.assertEqual(next_turn['id'], tid)
        turns.finish(next_conversation, next_turn)

    def test_failed_terminal_transaction_rolls_back_parent_and_children(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn); inbox.acknowledge(conversation, turn, child)
        before = self.states(conversation['id'])
        with patch('shared.director_queue.advance', side_effect=RuntimeError('owned rollback')):
            with self.assertRaisesRegex(RuntimeError, 'owned rollback'):
                turns.finish(conversation, turn)
        self.assertEqual(self.states(conversation['id']), before)
        turns.finish(conversation, turn)

    def test_parent_cancel_blocks_appended_tool_before_control_thread_observes_it(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); tid = self.enqueue(conversation['id'])
        child = inbox.reserve(conversation, turn); inbox.acknowledge(conversation, turn, child)
        with db.tx() as cur: turns.cancel(cur, conversation['id'], turn['id'])
        with self.assertRaises(Cancelled):
            with db.tx() as cur: turns.assert_running(cur, conversation['id'], tid, conversation['lease'])
        turns.finish(conversation, turn)

    def test_group_reply_appends_once_and_closed_restores_card_origin(self):
        from shared import director_inbox as inbox
        conversation, parent = self.fixture()
        cid = conversation['id']
        original = db.ident()
        with db.tx() as cur:
            refresh = db.enqueue(cur, cid, 'interaction:refresh', 'interaction',
                dict(origin_turn_id=parent['id'], question_group=original, action='refresh'))
            reply = db.enqueue(cur, cid, 'interaction:reply', 'interaction',
                dict(origin_turn_id=parent['id'], question_group=original, action='select', group_complete=False))
        child = inbox.reserve(conversation, parent)
        self.assertEqual(child['id'], reply)
        self.assertIn('整组尚未收齐', turns.input_text(child))
        inbox.reject_closed(conversation, parent, child)
        self.assertEqual(self.states(cid)[reply]['origin_turn_id'], parent['id'])
        child = inbox.reserve(conversation, parent)
        inbox.acknowledge(conversation, parent, child)
        with db.tx() as cur:
            turns.assert_running(cur, cid, reply, conversation['lease'])
        self.assertIsNone(inbox.reserve(conversation, parent))
        turns.finish(conversation, parent)
        self.assertEqual(self.states(cid)[reply]['status'], 'completed')
        self.assertEqual(self.states(cid)[refresh]['status'], 'queued')
        with db.tx() as cur:
            self.assertEqual(turns.cancel(cur, cid, refresh), 'cancelled')

    def test_media_callback_waits_while_user_messages_append_in_arrival_order(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); cid = conversation['id']
        with db.tx() as cur:
            callback = db.enqueue(cur, cid, 'media:owned', 'media', {'origin_turn_id': turn['id']})
        first = self.enqueue(cid, 'one', 'arbitrary text one')
        second = self.enqueue(cid, 'two', 'arbitrary text two')
        children = [inbox.reserve(conversation, turn), inbox.reserve(conversation, turn)]
        self.assertEqual([row['id'] for row in children], [first, second])
        for child in children: inbox.acknowledge(conversation, turn, child)
        self.assertEqual(self.states(cid)[callback]['status'], 'queued')
        turns.finish(conversation, turn)
        following, receipt = turns.claim(); self.assertEqual(receipt['id'], callback)
        turns.finish(following, receipt)

    def test_append_keeps_admission_quota_and_does_not_claim_another_executor(self):
        from shared import director_inbox as inbox
        from shared.admission import Overloaded
        conversation, turn = self.fixture(); cid = conversation['id']
        with patch.dict(os.environ, {'XIAOBAI_QUEUE_OWNER_LIMIT': '2'}):
            self.enqueue(cid)
            child = inbox.reserve(conversation, turn); inbox.acknowledge(conversation, turn, child)
            from sql_case_capture import admission_fault
            with admission_fault(self), self.assertRaises(Overloaded) as rejected:
                self.enqueue(cid, 'third')
            self.assertEqual(rejected.exception.status, 429)
            self.assertEqual(set(self.states(cid)), {turn['id'], child['id']})
            with db.tx() as cur:
                cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
                self.assertEqual(cur.fetchone()['running_count'], 1)
                cur.execute("SELECT active_count FROM queue_admission_usage WHERE category='dialogue' AND owner_id=%s",
                            (conversation['owner_id'],))
                self.assertEqual(cur.fetchone()['active_count'], 2)
            turns.finish(conversation, turn)

    def test_expired_user_is_failed_without_delivery_or_resetting_original_deadline(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); cid = conversation['id']
        with db.tx() as cur:
            tid = db.enqueue(cur, cid, 'user:expired', 'user', {'text': 'expired'}, queue_class=1)
            cur.execute('UPDATE turns SET created_at=NOW(6)-INTERVAL 2 DAY WHERE id=%s', (tid,))
        child = inbox.reserve(conversation, turn)
        self.assertTrue(child['expired'])
        self.assertEqual(self.states(cid)[tid]['status'], 'failed')
        self.assertIsNone(self.states(cid)[tid]['native_message_id'])
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND turn_id=%s "
                        "AND kind='turn.failed' LIMIT 2", (cid, tid))
            error = db.decode(cur.fetchone()['payload'])
            self.assertEqual(error['error']['code'], 'queue_wait_timeout')
            self.assertIsNone(error['processing_started_at'])
            cur.execute('SELECT is_priority FROM director_conversation_queue WHERE conversation_id=%s', (cid,))
            self.assertEqual(cur.fetchone()['is_priority'], 0)
        self.assertIsNone(inbox.reserve(conversation, turn))
        turns.finish(conversation, turn)

    def test_child_heartbeat_and_terminal_clock_use_original_message_identity(self):
        from shared import director_inbox as inbox
        conversation, turn = self.fixture(); cid = conversation['id']
        tid = self.enqueue(cid)
        child = inbox.reserve(conversation, turn)
        def staged():
            with db.tx() as cur:
                control = turns.control_state(cur, cid, turn['id']) or {'next_seq': 1}
                inbox.renew_activity(cur, cid, turn['id'], conversation['owner_id'], control['next_seq'] - 1)
                return dict(cur.priority_activity)
        self.assertEqual(staged(), {})
        inbox.acknowledge(conversation, turn, child)
        self.assertEqual(set(staged()), {(cid, conversation['owner_id'] + '|director:' + tid)})
        turns.finish(conversation, turn)
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND turn_id=%s "
                        "AND kind='turn.completed' LIMIT 2", (cid, tid))
            ended = db.decode(cur.fetchone()['payload'])
        self.assertEqual(ended['processing_started_at'], child['processing_started_at'])
        self.assertEqual(ended['queue_wait_ms'], child['queue_wait_ms'])
        self.assertGreaterEqual(ended['processing_elapsed_ms'], 0)
        self.assertEqual(staged(), {})

    def test_maximum_admitted_inbox_finishes_atomically_with_bounded_resources(self):
        from shared import director_inbox as inbox
        with patch.dict(os.environ, {'XIAOBAI_QUEUE_OWNER_LIMIT': '100', 'XIAOBAI_QUEUE_DIALOGUE_LIMIT': '100'}):
            conversation, turn = self.fixture(); cid = conversation['id']
            for number in range(99):
                self.enqueue(cid, str(number))
                child = inbox.reserve(conversation, turn)
                inbox.acknowledge(conversation, turn, child)
            started = time.monotonic()
            turns.finish(conversation, turn)
            elapsed = time.monotonic() - started
            with db.tx() as cur:
                cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status='completed' LIMIT 101", (cid,))
                self.assertEqual(len(cur.fetchall()), 100)
                cur.execute("SELECT active_count FROM queue_admission_usage WHERE owner_id=%s AND category='dialogue'",
                            (conversation['owner_id'],))
                self.assertEqual(cur.fetchone()['active_count'], 0)
            self.assertLess(elapsed, 3)
            print('inbox_max_100_terminal_seconds=' + str(round(elapsed, 4)))

    def test_attached_material_references_release_with_terminal_transaction(self):
        from shared import director_inbox as inbox, materials
        conversation, turn = self.fixture(); cid = conversation['id']
        tid = self.enqueue(cid); child = inbox.reserve(conversation, turn)
        inbox.acknowledge(conversation, turn, child)
        with patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '1'}):
            descriptor = lab.MaterialVersionCases.descriptor(self, 'owned-inbox-material')
            result = materials.publish_item(descriptor, conversation['owner_id'])
            with db.tx() as cur:
                cur.execute('SELECT id FROM material_items WHERE item_key=%s', (result['id'],))
                item = cur.fetchone()['id']
                materials.pin_current(cur, cid, 'turn', turn['id'], item)
                materials.pin_current(cur, cid, 'turn', tid, item)
            with patch('shared.director_queue.advance', side_effect=RuntimeError('owned rollback')):
                with self.assertRaisesRegex(RuntimeError, 'owned rollback'): turns.finish(conversation, turn)
            with db.tx() as cur:
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s AND item_version=1', (item,))
                self.assertEqual(cur.fetchone(), {'active_count': 2, 'retained_count': 1})
            turns.finish(conversation, turn)
            with db.tx() as cur:
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s AND item_version=1', (item,))
                self.assertEqual(cur.fetchone(), {'active_count': 0, 'retained_count': 1})

    def test_index_migration_preserves_messages_repeats_and_rejects_drift(self):
        from shared import maintenance
        from scripts import migrate_director_inbox
        uid, cid, _, _ = self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) "
                            "VALUES(%s,%s,%s,%s,'user',%s,'completed')",
                            [(db.ident(), cid, uid, 'history:' + str(i), db.encode({'text': str(i)})) for i in range(2000)])
        with maintenance.offline(test_database=True):
            before = maintenance.data_fingerprints(); before.pop('database_maintenance', None)
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE turns DROP INDEX ix_turn_inbox')
            migrate_director_inbox.apply(); migrate_director_inbox.apply()
            after = maintenance.data_fingerprints(); after.pop('database_maintenance', None)
            self.assertEqual(before, after)
            with db.tx() as cur:
                cur.execute("EXPLAIN SELECT id FROM turns FORCE INDEX(ix_turn_inbox) WHERE conversation_id=%s "
                            "AND source='user' AND status='queued' AND is_deleted=0 ORDER BY sequence_id LIMIT 1", (cid,))
                plan = cur.fetchone(); self.assertEqual(plan['key'], 'ix_turn_inbox')
                self.assertNotIn('filesort', plan['Extra'])
            try:
                with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                    cur.execute('ALTER TABLE turns DROP INDEX ix_turn_inbox, ADD KEY ix_turn_inbox (status,conversation_id)')
                with self.assertRaisesRegex(RuntimeError, 'index drift'): migrate_director_inbox.apply()
            finally:
                with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                    cur.execute('ALTER TABLE turns DROP INDEX ix_turn_inbox')
                migrate_director_inbox.apply()

    def test_migrated_backup_restores_all_business_columns_and_triggers_into_empty_database(self):
        from shared import maintenance
        from scripts import migrate_director_inbox
        target = self.restore_database = 'xiaobai_claim_check_inboxrestore_' + db.ident()[:8]
        conversation, turn = self.fixture()
        with tempfile.TemporaryDirectory(dir='.data', prefix='inbox-restore-') as folder:
            backup = Path(folder).resolve() / 'backup'
            with maintenance.offline(test_database=True):
                migrate_director_inbox.apply()
                maintenance.snapshot(backup)
                before = maintenance.data_fingerprints(); before.pop('database_maintenance', None)
            with self.admin.cursor() as cur:
                cur.execute('CREATE DATABASE `' + target + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
            try:
                with patch.dict(os.environ, {'XIAOBAI_DB_NAME': target}), maintenance.offline(test_database=True):
                    maintenance.restore_into_empty(backup)
                    after = maintenance.data_fingerprints(); after.pop('database_maintenance', None)
                    self.assertEqual(before, after)
                    migrate_director_inbox.apply()
                    with db.tx() as cur:
                        cur.execute('SHOW TRIGGERS'); self.assertEqual(len(cur.fetchall()), 12)
            finally:
                with self.admin.cursor() as cur: cur.execute('DROP DATABASE `' + target + '`')
                turns.finish(conversation, turn)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(InboxSQL)
    unittest.main(verbosity=2)
