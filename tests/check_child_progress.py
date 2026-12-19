"""Real owned SQL: progress budget, original fences, and observation failures."""
import os
import unittest
from todos_progress_evidence import observe_progress
from unittest.mock import patch

import check_v6_storyboard_lifecycle as fixtures
from shared import child_progress, db, storyboards
from shared.errors import Cancelled


class ChildProgress(unittest.TestCase):
    setUp = fixtures.StoryboardLifecycle.setUp
    close_database = fixtures.StoryboardLifecycle.close_database
    fixture = fixtures.StoryboardLifecycle.fixture
    scope = fixtures.StoryboardLifecycle.scope
    prepare = fixtures.StoryboardLifecycle.prepare
    reserve = fixtures.StoryboardLifecycle.reserve

    def progress(self, attempts, writes):
        scope = self.scope()
        operation = self.reserve(scope, {'action': 'create', 'brief': '原分镜'})
        request = db.ident()
        storyboards.started(operation, request)
        observe_progress(self, operation, attempts, writes, child=True)
        return scope, operation, child_progress.Progress(operation, request, role='storyboard')

    def events(self, cid):
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='turn.progress' ORDER BY seq LIMIT 100", (cid,))
            return [data for row in cur.fetchall() if (data := db.decode(row['payload'])).get('child_task_id')]

    def test_flood_is_coalesced_and_step_event_cap_is_enforced(self):
        scope, op, progress = self.progress(2, 2)
        progress.started = 100
        with patch.dict(os.environ, {'XIAOBAI_CHILD_PROGRESS_EVENT_LIMIT':'2'}):
            with patch.object(child_progress, 'monotonic', return_value=100):
                for count in range(1, 1000):progress(count)
            self.assertEqual(len(self.events(scope[0])), 1)
            with patch.object(child_progress, 'monotonic', return_value=103):progress(1000)
            with patch.object(child_progress, 'monotonic', return_value=106):progress(1001)
        events = self.events(scope[0])
        self.assertEqual([row['output_bytes'] for row in events], [1, 1000])
        self.assertEqual(events[0]['child_revision'], op['revision'])
        self.assertIsInstance(events[0]['phase_started_at'], int)
        self.assertEqual(events[0]['phase_started_at'], events[1]['phase_started_at'])
        self.assertEqual(progress.phase_started_at, events[0]['phase_started_at'])
        self.assertGreater(events[0]['phase_started_at'], 1_000_000_000_000)
        self.assertNotIn('content', events[0])

    def test_cancel_and_replaced_request_do_not_emit_late_progress(self):
        scope, op, progress = self.progress(2, 0)
        with db.tx() as cur:
            cur.execute('UPDATE storyboard_operations SET model_request_id=%s WHERE task_id=%s', (db.ident(), op['task_id']))
        with self.assertRaises(db.LeaseLost):progress(1)
        self.assertEqual(self.events(scope[0]), [])
        with db.tx() as cur:
            cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (scope[2],))
        with self.assertRaises(Cancelled):progress(2)
        self.assertEqual(self.events(scope[0]), [])

    def test_progress_write_failure_is_not_retried_or_a_model_retry_signal(self):
        scope, _, progress = self.progress(1, 0)
        with patch.object(child_progress.db, 'event', side_effect=RuntimeError('injected progress failure')) as event:
            progress(1);progress(2)
            self.assertEqual(event.call_count, 1)
        self.assertTrue(progress.disabled)
        self.assertIsNone(progress.phase_started_at)
        self.assertEqual(self.events(scope[0]), [])


if __name__ == '__main__':unittest.main()
