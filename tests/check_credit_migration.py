"""MySQL migration checks. Only private, newly created schemas and synthetic data."""
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from check_credit_ledger import ROOT, connect
from shared import credit_ledger, db, maintenance, v4_schema
from scripts import migrate_credit_ledger as migration
from visibility_evidence import RestoreCapture, VisibilityEvidence


class CreditMigration(VisibilityEvidence, unittest.TestCase):
    def database_name(self):
        return 'xiaobai_claim_check_cm_' + db.ident()[:16]

    def setUp(self):
        name = self.ledger_database
        self.enterContext(patch.object(migration, 'subprocess', RestoreCapture(self)))
        self.assertRegex(name, r'^xiaobai_claim_check_cm_[0-9a-f]{16}$')
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_DB_HOST': '127.0.0.1', 'XIAOBAI_DB_NAME': name, 'XIAOBAI_DB_USER': 'root',
            'XIAOBAI_DB_PASSWORD': os.environ['MYSQL_ROOT_PASSWORD'], 'XIAOBAI_REDIS_URL': '',
        }))
        self.admin = self.enterContext(connect(admin=True))
        with self.admin.cursor() as cur:
            cur.execute('CREATE DATABASE `' + name + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.addCleanup(self.drop, name)
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=ROOT/'.data')))
        self.owner = db.ident()
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for file in ('schema.sql', 'material_schema.sql'):
                for sql in (ROOT/'shared'/file).read_text().split(';'):
                    if sql.strip():
                        cur.execute(sql)
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",
                        (self.owner, self.owner))
            cur.execute("""INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state,receipt,is_deleted)
                           VALUES(%s,'unknown','video','scene','unknown',JSON_OBJECT('result','待核查'),1)""", (db.ident(),))
            cur.execute("""INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload)
                           VALUES(%s,%s,%s,'first','user','{}')""", (db.ident(), db.ident(), self.owner))

    def drop(self, name):
        if not re.fullmatch(r'xiaobai_claim_check_cm_[0-9a-f]{16}', name):
            raise RuntimeError('Invalid disposable schema')
        with self.admin.cursor() as cur:
            cur.execute('DROP DATABASE `' + name + '`')

    def check_cleanup(self, directory):
        target = (directory/'rehearsal-target.txt').read_text().strip()
        self.assertRegex(target, '^' + migration.SHADOW + '$')
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s LIMIT 1', (target,))
            self.assertIsNone(cur.fetchone())

    def test_preflight_missing_tables(self):
        initial = migration.preflight()
        self.assertEqual(initial['missing'], list(migration.TABLES))
        self.assertTrue(initial['outstanding']['turns'])
        self.assertTrue(initial['outstanding']['provider'])
        with self.assertRaisesRegex(RuntimeError, 'Missing credit tables'):
            migration.preflight(verify=True)

    def test_no_offline_maintenance(self):
        with self.assertRaisesRegex(RuntimeError, '^Offline maintenance exclusion required$'):
            migration.apply(self.temp/'unlocked')
        self.assertFalse((self.temp/'unlocked').exists())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES))

    def test_existing_backup_is_preserved(self):
        directory = self.temp/'first'
        with maintenance.offline(test_database=True):
            manifest = maintenance.snapshot(directory)
            with self.assertRaises(FileExistsError):
                migration.apply(directory)
        self.assertEqual(manifest, json.loads((directory/'manifest.json').read_text()))
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES))

    def test_restore_then_install_repeat_and_preserve_grant(self):
        with maintenance.offline(test_database=True):
            with db.tx() as cur:
                v4_schema.install_trigger_reader(cur)
            first = self.temp/'first'
            report = migration.apply(first)
            self.assertEqual(report['created'], list(migration.TABLES))
            self.assertEqual(report['before_sha256'], report['after_sha256'])
            self.assertEqual(report, json.loads((first/'credit-migration.json').read_text()))
            self.assertEqual(first.stat().st_mode & 0o077, 0)
            self.check_cleanup(first)
        with db.tx() as cur:
            credit_ledger.grant(cur, self.owner, 'synthetic', units=13, actor='admin', evidence='test')
        with maintenance.offline(test_database=True):
            self.assertEqual(migration.apply(self.temp/'repeat')['created'], [])
            self.check_cleanup(self.temp/'repeat')
        self.assertEqual(migration.preflight(verify=True)['missing'], [])
        with db.tx() as cur:
            self.assertEqual(credit_ledger.balance(cur, self.owner)['available_units'], 13)

    def test_video_policy_empty_upgrade_and_verify(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as conn, conn.cursor() as cur:
                for sql in migration.definitions().values():
                    cur.execute(sql)
                cur.execute("ALTER TABLE direct_execution_bindings DROP INDEX ix_direct_policy_refusal,"
                            " DROP COLUMN policy_refusal")
            self.assertTrue(migration.preflight()['upgrade_policy'])
            with self.assertRaisesRegex(RuntimeError, 'schema drift'):
                migration.preflight(verify=True)
            result = migration.apply(self.temp/'upgrade')
            self.assertTrue(result['upgraded_policy'])
            self.assertEqual(result['before_sha256'], result['after_sha256'])
            self.check_cleanup(self.temp/'upgrade')
            self.assertFalse(migration.preflight(verify=True)['upgrade_policy'])

    def test_partial_ddl_lease_loss_and_resume(self):
        real = migration._authority

        def revoke_after_first(cur):
            cur.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                        "AND TABLE_NAME='credit_accounts' LIMIT 1")
            if cur.fetchone():
                cur.execute("UPDATE database_maintenance SET expires_at=NOW(6) WHERE scope_key='global'")
            real(cur)

        with self.assertRaisesRegex(RuntimeError, 'barrier lost'):
            with maintenance.offline(test_database=True), patch.object(migration, '_authority', revoke_after_first):
                migration.apply(self.temp/'partial')
        self.check_cleanup(self.temp/'partial')
        self.assertFalse((self.temp/'partial'/'credit-migration.json').exists())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES[1:]))
        with maintenance.offline(test_database=True):
            report = migration.apply(self.temp/'resumed')
            self.check_cleanup(self.temp/'resumed')
            self.assertEqual(report['created'], list(migration.TABLES[1:]))

    def schema_rejected(self, sql, reason):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute(sql)
            with self.assertRaisesRegex(RuntimeError, '^' + re.escape(reason) + '$'):
                migration.preflight()
            cur.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                        "AND TABLE_NAME='credit_orders' LIMIT 1")
            self.assertIsNone(cur.fetchone())

    def test_unique_key_drift(self):
        sql = migration.definitions()['credit_accounts']
        self.schema_rejected(sql.replace('UNIQUE KEY', 'KEY'), 'Credit schema drift: credit_accounts')

    def test_amount_constraint_drift(self):
        sql = migration.definitions()['credit_accounts']
        self.schema_rejected(sql.replace('999999999999999999', '100'), 'Credit schema drift: credit_accounts')

    def test_unexpected_trigger(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute(migration.definitions()['credit_accounts'])
        self.schema_rejected('CREATE TRIGGER bad_credit BEFORE INSERT ON credit_accounts '
                             'FOR EACH ROW SET NEW.available_units=1', 'Unexpected trigger set')

    def test_snapshot_unsupported_view(self):
        self.schema_rejected('CREATE VIEW synthetic_view AS SELECT 1 AS n', 'Snapshot does not support views')

    def test_missing_maintenance_scope(self):
        self.schema_rejected("UPDATE database_maintenance SET is_deleted=1 WHERE scope_key='global'",
                             'Missing maintenance scope')

    def test_incomplete_host_schema(self):
        self.schema_rejected('DROP TABLE provider_attempts', 'Incomplete host schema')

    def test_populated_subset_fails_before_unrelated_create(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute(migration.definitions()['credit_accounts'])
            cur.execute('INSERT INTO credit_accounts(owner_id,is_deleted) VALUES(%s,1)', (self.owner,))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError, 'Partial credit schema'):
                migration.apply(self.temp/'invalid')
        self.assertFalse((self.temp/'invalid').exists())
        with db.tx() as cur:
            cur.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                        "AND TABLE_NAME='credit_orders' LIMIT 1")
            self.assertIsNone(cur.fetchone())

    def backup_rejected(self, field, replacement, reason):
        snapshot = maintenance.snapshot

        def damaged(path):
            manifest = snapshot(path)
            manifest[field] = replacement
            if field != 'file_sha256':
                (path/'manifest.json').write_text(json.dumps(manifest))
            return manifest

        directory = self.temp/'damaged'
        with maintenance.offline(test_database=True), patch.object(maintenance, 'snapshot', damaged):
            with self.assertRaisesRegex(RuntimeError, '^' + re.escape(reason) + '$'):
                migration.apply(directory)
        self.assertFalse((directory/'rehearsal-target.txt').exists())
        self.assertTrue((directory/'database.jsonl.gz').is_file())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES))

    def test_manifest_changed(self):
        self.backup_rejected('file_sha256', '0' * 64, 'Backup manifest changed')

    def test_logical_checksum_changed(self):
        self.backup_rejected('logical_sha256', '0' * 64, 'Backup logical digest mismatch')

    def test_backup_row_count_changed(self):
        self.backup_rejected('counts', {}, 'Backup row counts changed')

    def test_restore_mismatch_does_not_create_source_tables(self):
        snapshot = maintenance.snapshot

        def damaged(directory):
            manifest = snapshot(directory)
            manifest['file_sha256'] = '0' * 64
            (directory/'manifest.json').write_text(json.dumps(manifest))
            return manifest

        directory = self.temp/'corrupt'
        with maintenance.offline(test_database=True), patch.object(maintenance, 'snapshot', damaged):
            with self.assertRaisesRegex(RuntimeError, r'^Isolated restore failed\. Preserve backup and inspect maintenance state\.$'):
                migration.apply(directory)
        self.check_cleanup(directory)
        self.assertTrue((directory/'database.jsonl.gz').is_file())
        self.assertFalse((directory/'credit-migration.json').exists())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES))

    def test_active_writer_excludes_maintenance(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            with self.assertRaisesRegex(RuntimeError, 'connection still active'):
                with maintenance.offline(test_database=True):
                    self.fail('Concurrent writer was ignored')
            cur.execute("SELECT 1 AS available")
            self.assertEqual(cur.fetchone()['available'], 1)

    def test_advisory_lock_exclusion(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute("SELECT GET_LOCK(CONCAT('updream-offline:',DATABASE()),0) AS acquired")
            self.assertTrue(cur.fetchone()['acquired'])
            with db.connect(autocommit=True) as second, second.cursor() as admin:
                admin.execute("SELECT GET_LOCK(CONCAT('updream-offline:',%s),0) AS acquired",
                              (os.environ['XIAOBAI_DB_NAME'],))
                self.assertFalse(admin.fetchone()['acquired'])

    def test_indexed_probes(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute("""INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state)
                           WITH RECURSIVE digits(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM digits WHERE n<99)
                           SELECT %s,CONCAT(a.n,'-',b.n),'image','asset','completed' FROM digits a CROSS JOIN digits b""",
                        (db.ident(),))
            cur.execute('ANALYZE TABLE provider_attempts')
            for name, sql in migration.PROBES.items():
                cur.execute('EXPLAIN ' + sql)
                plan = cur.fetchone()
                self.assertIn(plan['type'], ('range', 'ref', 'index'), name)
                self.assertIn('Using index', plan['Extra'], name)
                if name == 'provider':
                    self.assertEqual(plan['type'], 'range')
                    self.assertLessEqual(plan['rows'], 5)
                    cur.execute('EXPLAIN ANALYZE ' + sql)
                    self.assertIn('rows=1 loops=1', cur.fetchone()['EXPLAIN'])


if __name__ == '__main__':
    unittest.main()
