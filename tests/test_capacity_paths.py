"""Disposable SQL only. No outbound model, provider or sandbox requests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from threading import Event
from unittest.mock import patch
from unittest import TestCase

import check_gateway_lifecycle as gateway
import check_v4_discovery_queue as fixtures
from shared import db, maintenance, media, media_queue, quota_buckets, sse_limit
from shared.material_indexer import Indexer, LeaseLost
from scripts import migrate_media_buckets as migration


class Gateway(TestCase):
    setUp = gateway.GatewayLifecycle.setUp
    close_database = gateway.GatewayLifecycle.close_database
    fixture = gateway.GatewayLifecycle.fixture
    scope = gateway.GatewayLifecycle.scope
    reserve = gateway.GatewayLifecycle.reserve

    def test_blocked_job_does_not_hold_cluster_mutex(self):
        a, b = self.scope(), self.scope()
        waiting = Event()
        original = db.tx

        @contextmanager
        def observe():
            with original() as cur:
                execute = cur.execute

                def run(sql, args=None):
                    if 'FROM sandbox_agent_jobs' in sql and args[0] == a[0]:
                        waiting.set()
                    return execute(sql, args)
                cur.execute = run
                yield cur

        with patch.object(db, 'tx', observe), ThreadPoolExecutor(2) as pool:
            with original() as cur:
                cur.execute('SELECT pk_id FROM sandbox_agent_jobs WHERE job_id=%s FOR UPDATE', (a[0],))
                first = pool.submit(self.reserve, a)
                self.assertTrue(waiting.wait(3))
                self.assertTrue(pool.submit(self.reserve, b).result(3)['request_id'])
                self.assertFalse(first.done())
            self.assertTrue(first.result(3)['request_id'])


class Capacity(TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def test_old_schema_running_and_cleanup_rebuild(self):
        ids = [self.job('agent_edit') for _ in range(3)]
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as conn, conn.cursor() as cur:
                cur.execute("UPDATE media_jobs SET status='running' WHERE id IN (%s,%s)", ids[:2])
                cur.execute("UPDATE media_jobs SET status='failed',phase='cleanup' WHERE id=%s", (ids[2],))
                cur.execute('ALTER TABLE media_jobs DROP COLUMN execution_bucket,DROP COLUMN sandbox_bucket')
                for table, key, _ in migration.LAYOUTS:
                    cur.execute(f'DELETE FROM {table} WHERE bucket<>0')
                    cur.execute(f'ALTER TABLE {table} DROP INDEX uk_{table}, DROP COLUMN bucket, '
                                f'ADD UNIQUE INDEX uk_{table}({key})')
            for _ in range(2):
                migration.apply()
                with db.tx() as cur:
                    counts = quota_buckets.media_counts(cur)
                    self.assertEqual(sum(counts['editing'].values()), 2)
                    self.assertEqual(sum(counts['sandbox'].values()), 3)
                    self.assertEqual(max(counts['sandbox'].values()), 1)

    def test_continuation_does_not_lock_usage_or_recharge(self):
        self.job('agent_edit')
        first = media.claim('editing', admission=True)
        with db.tx() as cur:
            cur.execute('SELECT NOW(6) AS due')
            self.assertTrue(media_queue.pause(cur, first, cur.fetchone()['due'], 'waiting'))
            cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL WHERE id=%s', (first['id'],))
        with patch.object(media_queue, 'poll', return_value={'ready'}), patch.object(
                media_queue, 'candidate', return_value=[first['id']]):
            self.assertIsNone(media.claim('editing', admission=True))
        with db.tx() as holder:
            holder.execute("SELECT id FROM media_queue_usage WHERE category='editing' FOR UPDATE")
            holder.execute("SELECT id FROM media_resource_usage WHERE resource='sandbox' FOR UPDATE")
            with db.tx() as cur:
                cur.execute('SET SESSION innodb_lock_wait_timeout=1')
                cur.execute('SELECT * FROM media_jobs WHERE id=%s FOR UPDATE', (first['id'],))
                job = cur.fetchone()
                cur.execute('SELECT NOW(6)+INTERVAL 1 MINUTE AS expiry')
                self.assertTrue(media_queue.start(cur, job, db.ident(), cur.fetchone()['expiry']))
        with db.tx() as cur:
            media_queue.finish(cur, job, cleanup=True)
            counts = quota_buckets.media_counts(cur)
            self.assertEqual(sum(counts['editing'].values()), 0)
            self.assertEqual(counts['sandbox'][job['sandbox_bucket']], 1)
            media_queue.cleanup_done(cur, job)
            self.assertEqual(sum(quota_buckets.media_counts(cur)['sandbox'].values()), 0)

    def test_sse_full_single_transaction_then_expiry(self):
        with patch.dict(os.environ, XIAOBAI_SSE_QUOTA_SHARDS='8'):
            limiter = sse_limit.Limiter(cluster=8, local=10)
        held = [limiter.acquire(db.ident(), db.ident()) for _ in range(8)]
        with patch.object(db, 'tx', wraps=db.tx) as tx:
            with self.assertRaises(sse_limit.Rejected) as failure:
                limiter.acquire(db.ident(), db.ident())
            self.assertEqual(failure.exception.reason, 'cluster')
            self.assertEqual(tx.call_count, 1)
        with db.tx() as cur:
            cur.execute('UPDATE sse_connections SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE token=%s',
                        (held[-1].token,))
        replacement = limiter.acquire(db.ident(), db.ident())
        self.assertTrue(replacement.valid())

    def test_fresh_index_lease_does_not_write_and_fences_stale_owner(self):
        leader = Indexer()
        self.assertTrue(leader.acquire())
        state = leader.renew()
        self.assertEqual(leader.renew()['mtime'], state['mtime'])
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)+INTERVAL 1 SECOND "
                        "WHERE scope_key='global'")
        self.assertGreaterEqual(leader.renew()['lease_until'], state['lease_until'])
        with self.assertRaises(LeaseLost):
            Indexer().renew()
