"""Actual isolated MySQL: bounded approval events, rollback and commit wakeups."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from check_v6_sql_budget import measured
from shared import db, generation_scope, telemetry


class ApprovalEvents(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture

    def conversation(self):return self.fixture(state='completed')[0]['conversation_id']

    def state(self,cid):
        with db.tx() as cur:
            cur.execute('SELECT next_seq,latest_media_seq FROM conversations WHERE id=%s',(cid,))
            return cur.fetchone()

    def test_maximum_batch_is_three_sql_with_original_event_shape(self):
        cid=self.conversation();before=self.state(cid);ids=[db.ident() for _ in range(1000)]
        token=telemetry.context.set({'root_turn_id':'a'*32,'root_queued_at':12345,'private':'must not copy'})
        try:
            with patch.dict(os.environ,{'XIAOBAI_APPROVAL_ACTIVE_LIMIT':'1000'}),measured() as statements:
                with db.tx() as cur:
                    sequences=db.approval_invalidated_events(cur,cid,ids)
                    self.assertEqual(cur.priority_users,{})
                    self.assertEqual(cur.priority_activity,{})
                    self.assertEqual(cur.changed_conversations,{cid})
            self.assertEqual(len(statements),3,'executemany must remain one bounded multi-row INSERT')
            self.assertEqual(sequences,list(range(before['next_seq'],before['next_seq']+1000)))
            with db.tx() as cur:
                cur.execute('SELECT seq,turn_id,kind,ref_type,ref_id,payload FROM conversation_events '
                            'WHERE conversation_id=%s ORDER BY seq LIMIT 1001',(cid,))
                rows=cur.fetchall()
            self.assertEqual(len(rows),1000)
            for identifier,row in zip(ids,rows):
                payload=db.decode(row['payload'])
                self.assertEqual((row['kind'],row['ref_type'],row['ref_id'],row['turn_id']),
                                 ('approval.invalidated','approval',identifier,None))
                self.assertEqual({key:payload[key] for key in ('id','status','root_turn_id','root_queued_at')},
                                 {'id':identifier,'status':'invalidated','root_turn_id':'a'*32,'root_queued_at':12345})
                self.assertIsInstance(payload['at'],int)
                self.assertNotIn('private',payload)
            after=self.state(cid)
            self.assertEqual(after['next_seq'],before['next_seq']+1000)
            self.assertEqual(after['latest_media_seq'],before['latest_media_seq'])
        finally:telemetry.context.reset(token)

    def test_rollback_suppresses_wakeup_and_success_wakes_after_commit(self):
        cid=self.conversation();before=self.state(cid);ids=[db.ident() for _ in range(64)]
        with patch.object(db.event_wakeup,'publish') as wake,patch('shared.priority_cache.stage_event') as priority:
            with self.assertRaisesRegex(RuntimeError,'rollback'),db.tx() as cur:
                db.approval_invalidated_events(cur,cid,ids)
                raise RuntimeError('rollback')
            wake.assert_not_called();priority.assert_not_called()
        self.assertEqual(self.state(cid),before)
        def committed(conversations):
            self.assertEqual(conversations,{cid})
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('SELECT seq FROM conversation_events WHERE conversation_id=%s ORDER BY seq LIMIT 65',(cid,))
                self.assertEqual(len(cur.fetchall()),64)
        with patch.object(db.event_wakeup,'publish',side_effect=committed) as wake, \
             patch('shared.priority_cache.stage_event') as priority, \
             patch('shared.priority_cache.publish') as publish_priority:
            with db.tx() as cur:db.approval_invalidated_events(cur,cid,ids)
            wake.assert_called_once_with({cid});priority.assert_not_called()
            publish_priority.assert_called_once_with({},{})

    def test_normal_and_batch_writers_keep_contiguous_unique_sequences(self):
        cid=self.conversation();before=self.state(cid);barrier=Barrier(8)
        def write(index):
            barrier.wait(timeout=10)
            with db.tx() as cur:
                if index%2:
                    return [db.event(cur,cid,'turn.progress',{'message':'ordinary'})]
                return db.approval_invalidated_events(cur,cid,[db.ident() for _ in range(16)])
        with ThreadPoolExecutor(max_workers=8) as pool:groups=list(pool.map(write,range(8)))
        self.assertEqual(sorted(value for group in groups for value in group),
                         list(range(before['next_seq'],before['next_seq']+68)))
        for group in groups:self.assertEqual(group,list(range(group[0],group[0]+len(group))))
        self.assertEqual(self.state(cid)['next_seq'],before['next_seq']+68)

    def test_invalid_or_empty_batch_issues_no_sql(self):
        cid=self.conversation();identity=db.ident()
        with db.tx() as cur:
            with patch.object(cur,'execute',side_effect=AssertionError('must reject before SQL')):
                self.assertEqual(db.approval_invalidated_events(cur,cid,[]),[])
                for ids in ([identity]*2,[db.ident() for _ in range(65)],['invalid'],None):
                    with self.assertRaises(ValueError):db.approval_invalidated_events(cur,cid,ids)

    def test_scope_replacement_is_constant_sql_and_consumed_stays_intact(self):
        cid=self.conversation();ids=[db.ident() for _ in range(64)];consumed=db.ident()
        prepared={'run_id':'scope','plan_version':1,'targets':{},'design_reviews':{},'creative_hash':'1'*64}
        with db.tx() as cur:
            cur.executemany("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                            "VALUES(%s,%s,'scope','design',%s,'fixture','{}','approved')",[(i,cid,i) for i in ids])
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                        "VALUES(%s,%s,'scope','design',%s,'fixture','{}','consumed')",(consumed,cid,consumed))
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}),measured() as statements:
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                generation_scope.sync(cur,cid,prepared,invalidate_all=True)
        self.assertEqual(sum('FROM design_review_states' in str(sql) for sql,_,_ in statements),1)
        self.assertEqual(len(statements),8,'parent fence + design review + sync3 + batched events3')
        with db.tx() as cur:
            cur.execute('SELECT id,status FROM approvals WHERE conversation_id=%s ORDER BY id LIMIT 66',(cid,))
            actual={row['id']:row['status'] for row in cur.fetchall()}
        self.assertEqual(actual,{**{i:'invalidated' for i in ids},consumed:'consumed'})


if __name__=='__main__':unittest.main(verbosity=2)
