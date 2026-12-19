"""Failure paths must retain capacity, free references, and preserve event cursors."""
import gc
from contextlib import contextmanager
from pathlib import Path
import queue
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from notification_spool import NotificationSpool, SpoolOverflow, install
from shared_runtime import Pool, Turn
from deepseek_harness.client import HarnessClient
from api.event_reads import page, select_prefix
from fastapi import HTTPException
from shared import material_indexer


class NotificationBounds(unittest.TestCase):
    def test_ring_wrap_preserves_order_and_reclaims_consumed_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            spool=NotificationSpool(directory,1024,300)
            try:
                for number in range(1000):
                    spool.put(('event',number,'x'*200))
                    self.assertEqual(spool.get(),('event',number,'x'*200))
                for number in range(3):spool.put(number)
                for number in range(500):
                    self.assertEqual(spool.get(),number)
                    spool.put(number+3)
                self.assertLessEqual(spool.file.seek(0,2),1024)
                self.assertEqual([spool.get() for _ in range(3)],[500,501,502])
                self.assertEqual(spool.qsize(),0)
                self.assertEqual(spool.file.seek(0,2),0)
            finally:spool.close()

    def test_overflow_does_not_block_reader_and_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            spool=NotificationSpool(directory,1024,512)
            try:
                for _ in range(10000):spool.put('x'*300)
                self.assertIsInstance(spool.get(),SpoolOverflow)
                self.assertLessEqual(spool.used,1024)
                self.assertLessEqual(spool.qsize(),3)
                with self.assertRaises(queue.Empty):spool.get_nowait()
            finally:spool.close()

    def test_sdk_sessions_independent_after_overflow_and_cancel_response(self):
        with tempfile.TemporaryDirectory() as directory:
            client=HarnessClient()
            with patch('notification_spool.value',side_effect=lambda k:1024 if k.endswith('SPOOL_BYTES') else 512):
                install(client,directory)
                slow=client.subscribe_session_notifications('slow')
                fast=client.subscribe_session_notifications('fast')
                for _ in range(100):
                    client._handle_message({'method':'session.status','params':{'sessionId':'slow','status':'x'*300}})
                with self.assertRaises(SpoolOverflow):slow.next()
                client._handle_message({'method':'session.status','params':{'sessionId':'fast','status':'idle'}})
                self.assertEqual(fast.next().payload['status'],'idle')
                waiter=queue.Queue(maxsize=1);client._responses['cancel']=waiter
                client._handle_message({'id':'cancel','result':{'status':'closed'}})
                self.assertEqual(waiter.get_nowait(),{'status':'closed'})
                slow.close();fast.close();client.close()
                self.assertTrue(slow._notifications.file.closed)
                self.assertTrue(client._notifications.file.closed)

    def test_disk_failure_wakes_consumer(self):
        with tempfile.TemporaryDirectory() as directory:
            spool=NotificationSpool(directory,1024,512)
            try:
                with patch.object(spool,'_write',side_effect=OSError('full')):spool.put('event')
                self.assertIsInstance(spool.get(),SpoolOverflow)
            finally:spool.close()


class SessionCleanup(unittest.TestCase):
    def fixture(self,directory):
        pool=Pool.__new__(Pool)
        pool.directory=pool.home=pool.cwd=Path(directory);pool.lock=threading.RLock()
        pool.session_locks=weakref.WeakValueDictionary();pool.owners={};pool.handoffs={};pool.quarantined={}
        pool.blocked=threading.Event();pool.generation=1;pool.memories={}
        pool.harness=SimpleNamespace(client=SimpleNamespace(_proc=Mock(poll=Mock(return_value=None)),_request_raw=Mock()))
        turn=Turn(pool,'owned-session','original-lease');turn.harness=pool.harness;turn.generation=1
        turn.on_close=Mock();callback=turn.on_close
        pool.owners[turn.sid]=turn.route_token
        return pool,turn,callback

    def test_timeout_frees_heavy_callback_but_holds_slot_until_original_close(self):
        with tempfile.TemporaryDirectory() as directory:
            pool,turn,callback=self.fixture(directory)
            class Heavy:
                def check(self):return False
            heavy=Heavy();reference=weakref.ref(heavy)
            pool.handoffs[turn.sid,turn.route_token]=heavy.check
            pool.memories[turn.sid,turn.route_token]=heavy.check
            del heavy
            pool.harness.client._request_raw.side_effect=[TimeoutError(),{'status':'closed'}]
            with self.assertRaises(TimeoutError):turn.close()
            gc.collect()
            self.assertIsNone(reference());self.assertFalse(pool.handoffs);self.assertFalse(pool.memories);self.assertFalse(pool.owners)
            self.assertTrue(pool.blocked.is_set());callback.assert_not_called()
            turn.close();callback.assert_not_called()
            pool.reap_sessions()
            callback.assert_called_once();self.assertFalse(pool.blocked.is_set());self.assertFalse(pool.quarantined)
            self.assertEqual(pool.harness.client._request_raw.call_args.args[1]['lease'],'original-lease')

    def test_process_exit_releases_quarantine_without_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            pool,turn,callback=self.fixture(directory)
            pool.harness.client._request_raw.side_effect=TimeoutError()
            with self.assertRaises(TimeoutError):turn.close()
            pool.harness.client._proc.poll.return_value=1
            pool.reap_sessions()
            callback.assert_called_once();self.assertEqual(pool.harness.client._request_raw.call_count,1)

    def test_late_stale_reply_does_not_remove_new_owner_files(self):
        with tempfile.TemporaryDirectory() as directory:
            pool,turn,callback=self.fixture(directory)
            pool.harness.client._request_raw.side_effect=[TimeoutError(),{'status':'stale'}]
            with self.assertRaises(TimeoutError):turn.close()
            pool.owners[turn.sid]='new-lease'
            native=(pool.home/pool.session_path(turn.sid,'session.v4.jsonl')).parent
            native.mkdir(parents=True);marker=native/'keep';marker.write_text('new owner')
            pool.reap_sessions()
            self.assertTrue(marker.exists());self.assertEqual(pool.owners[turn.sid],'new-lease')
            callback.assert_called_once()


class DescriptorBounds(unittest.TestCase):
    def test_oversized_descriptor_rejected_before_fetching_body(self):
        cursor=Mock();cursor.fetchall.return_value=[{'item_id':1,'item_version':1,'size':16777217}]
        @contextmanager
        def tx():yield cursor
        with patch.object(material_indexer.db,'tx',tx):
            with self.assertRaisesRegex(RuntimeError,'memory budget'):
                list(material_indexer.Indexer().documents_for_projection([{'item_id':1,'item_version':1,'doc_key':'character:a','doc_hash':'a'*64}]))
        self.assertEqual(cursor.execute.call_count,1)
        self.assertIn('OCTET_LENGTH',cursor.execute.call_args.args[0])


class EventBounds(unittest.TestCase):
    def test_byte_boundary_keeps_cursor_and_reports_more(self):
        values={'EVENT_PAGE_BYTES':10,'EVENT_PAYLOAD_BYTES':20}
        with patch('api.event_reads.value',side_effect=values.__getitem__):
            ids,more,size=select_prefix([{'seq':i,'payload_bytes':6} for i in range(1,4)],200)
            self.assertEqual((ids,more,size),([1],True,6))
            ids,more,size=select_prefix([{'seq':3,'payload_bytes':15}],200)
            self.assertEqual((ids,more,size),([3],False,15))
            with self.assertRaises(HTTPException):select_prefix([{'seq':4,'payload_bytes':21}],200)

    def test_descending_page_fetches_only_selected_payloads(self):
        cur=Mock();cur.fetchall.side_effect=[
            [{'seq':3,'payload_bytes':6},{'seq':2,'payload_bytes':6}],
            [{'seq':3,'kind':'message','payload':'abc','turn_id':None}]]
        with patch('api.event_reads.value',side_effect={'EVENT_PAGE_BYTES':10,'EVENT_PAYLOAD_BYTES':20}.__getitem__):
            rows=page(cur,'owned','FROM conversation_events e WHERE e.conversation_id=%s ORDER BY e.seq DESC LIMIT %s',('owned',3),2)
        self.assertTrue(rows.more);self.assertEqual(rows[0]['seq'],3)
        self.assertEqual(cur.execute.call_args.args[1],('owned',3,1))

    def test_context_overflow_prevents_payload_fetch(self):
        cur=Mock();cur.fetchall.return_value=[{'seq':1,'payload_bytes':100}]
        with self.assertRaises(HTTPException):page(cur,'owned','FROM conversation_events e LIMIT 1',(),1,context_budget=[10])
        self.assertEqual(cur.execute.call_count,1)


if __name__=='__main__':unittest.main(verbosity=2)
