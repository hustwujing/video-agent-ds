"""Sandbox preparation deadlines recover without duplicate model execution."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edit-worker"))
sys.path.insert(0, str(ROOT / "experiments" / "video-agent"))

import aliyun
from shared import db
from shared.lease import heartbeat


class Cursor:
    def __init__(self, execution_id=None):
        self.execution_id = execution_id
        self.queries = []

    def execute(self, sql, args=None):
        self.queries.append((sql, args))
        if sql.startswith("SELECT execution_id"):
            return 1
        if sql.startswith("UPDATE media_jobs SET phase='queued'"):
            return 1
        return 1

    def fetchone(self):
        return {"execution_id": self.execution_id}


class SandboxRecovery(unittest.TestCase):
    def job(self):
        return {
            "id": "j" * 32, "conversation_id": "c" * 32, "turn_id": "t" * 32,
            "kind": "agent_edit", "phase": "allocating", "sandbox_id": "sandbox-old",
            "allocation_deadline": int(time.time()) - 1, "execution_deadline": None,
            "sandbox_retries": 0, "cancel_requested": None, "lease": "l" * 32,
        }

    def test_expired_preparation_retires_then_requeues_atomically(self):
        job = self.job()
        cursor = Cursor()

        @contextmanager
        def transaction():
            yield cursor

        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", side_effect=[dict(job), dict(job)]), \
             patch.object(aliyun, "retire", return_value=True) as retire, \
             patch.object(aliyun, "configured", side_effect=lambda key: {
                 "SANDBOX_PREPARATION_RETRIES": 1, "MEDIA_RETRY_SECONDS": 6,
             }[key]), \
             patch.object(aliyun.db, "event") as event, \
             patch.object(aliyun.db, "wake_media_after_commit") as wake, \
             patch("shared.sandbox_authority.revoke") as revoke:
            self.assertTrue(aliyun.recover_expired_preparation(job))
        retire.assert_called_once()
        revoke.assert_called_once()
        event.assert_called_once()
        wake.assert_called_once_with(cursor, job["id"])
        update = next(sql for sql, _ in cursor.queries if sql.startswith("UPDATE media_jobs SET phase='queued'"))
        self.assertIn("sandbox_id=NULL", update)
        self.assertIn("sandbox_retries=sandbox_retries+1", update)

    def test_started_execution_is_never_retried(self):
        job = self.job()
        cursor = Cursor(execution_id="e" * 32)

        @contextmanager
        def transaction():
            yield cursor

        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", return_value=dict(job)), \
             patch.object(aliyun, "configured", return_value=1), \
             patch.object(aliyun, "retire") as retire:
            self.assertFalse(aliyun.recover_expired_preparation(job))
        retire.assert_not_called()

    def test_media_heartbeat_expires_lease_at_wall_clock_deadline(self):
        cursor = Mock()
        cursor.execute.side_effect = [1,0,1,1]
        cursor.fetchone.return_value={'until_at':'future'}

        @contextmanager
        def transaction():
            yield cursor

        with patch("shared.lease.tx", transaction), patch("shared.lease.lease_settings", return_value=(45, .01)):
            with heartbeat("media_jobs", "j" * 32, "l" * 32) as check:
                time.sleep(.04)
                with self.assertRaises(db.LeaseLost):
                    check()
        queries = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("allocation_deadline<=UNIX_TIMESTAMP()" in sql for sql in queries))
        self.assertTrue(any("SET lease_until=NOW(6)" in sql for sql in queries))
        self.assertTrue(any("UPDATE media_job_queue SET lease_until=NOW(6)" in sql for sql in queries))


if __name__ == "__main__":
    unittest.main()
