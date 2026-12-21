"""Independent SQL sessions, disposable MySQL only."""
import unittest
from shared import admission, db, maintenance, quota_buckets as buckets
from scripts import migrate_quota_buckets as migration
import check_v4_discovery_queue as fixtures


class BucketSQL(unittest.TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def test_competing_transactions_skip_same_home_and_rollback(self):
        for category in ('dialogue', None, 'image_generation'):
            with db.connect() as a, a.cursor() as first, db.connect() as b, b.cursor() as second:
                first.execute('SET innodb_lock_wait_timeout=1')
                second.execute('SET innodb_lock_wait_timeout=1')
                home = buckets.choose(first, category, 'same', 2)
                other = buckets.choose(second, category, 'same', 2)
                self.assertIsNotNone(home)
                self.assertIsNotNone(other)
                self.assertNotEqual(home, other)
                with db.tx() as third:
                    self.assertIsNone(buckets.choose(third, category, 'same', 2))
                a.rollback()
                self.assertEqual(buckets.choose(second, category, 'same', 2), home)

    def test_limit_and_spill_with_original_release(self):
        with db.tx() as cur:
            for limit in (1, 7, 16, 17, 90):
                cur.execute("UPDATE director_queue_usage SET running_count=0")
                for _ in range(limit):
                    key = buckets.choose(cur, None, 'hot-owner', limit)
                    self.assertIsNotNone(key)
                    cur.execute("UPDATE director_queue_usage SET running_count=running_count+1 WHERE scope_key=%s",(key,))
                self.assertIsNone(buckets.choose(cur, None, 'hot-owner', limit))
                cur.execute("UPDATE director_queue_usage SET running_count=running_count-1 WHERE scope_key=%s",(key,))
                self.assertEqual(buckets.choose(cur, None, 'other', limit), key)

    def test_migrate_active_reenter_and_release(self):
        ids = [self.job('image_search') for _ in range(3)]
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as conn, conn.cursor() as cur:
                definitions = migration.v4_schema.trigger_definitions()
                for name in definitions:
                    cur.execute('DROP TRIGGER ' + name)
                for table, column, _ in migration.COLUMNS:
                    cur.execute(f'ALTER TABLE {table} DROP COLUMN {column}')
                for sql in definitions.values():
                    cur.execute(sql.replace('OLD.admission_bucket', "''").replace('NEW.admission_bucket', "''")
                                .replace('ORDER BY category,owner_id DESC', 'ORDER BY category,owner_id'))
                cur.execute("DELETE FROM queue_admission_usage WHERE owner_id LIKE '#%'")
                cur.execute("DELETE FROM director_queue_usage")
                cur.execute("INSERT INTO director_queue_usage(scope_key) VALUES('global')")
            migration.apply()
            migration.apply()
        with db.tx() as cur:
            cur.execute("SELECT admission_bucket FROM media_jobs WHERE id IN (%s,%s,%s)",ids)
            self.assertEqual({r['admission_bucket'] for r in cur.fetchall()},set(buckets.ADMISSION[:3]))
            cur.execute("UPDATE media_jobs SET status='cancelled' WHERE id IN (%s,%s,%s)",ids)
            cur.execute("UPDATE media_jobs SET status='cancelled' WHERE id IN (%s,%s,%s)",ids)
        self.assertTrue(admission.audit())
