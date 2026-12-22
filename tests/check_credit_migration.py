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


class CreditMigration(unittest.TestCase):
    def setUp(self):
        name = 'xiaobai_claim_check_cm_' + db.ident()[:16]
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
        with self.admin.cursor() as cur:
            cur.execute('SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s LIMIT 1', (target,))
            self.assertIsNone(cur.fetchone())

    def test_restore_then_install_repeat_and_preserve_grant(self):
        initial = migration.preflight()
        self.assertEqual(initial['missing'], list(migration.TABLES))
        self.assertTrue(initial['outstanding']['turns'])
        self.assertTrue(initial['outstanding']['provider'])
        with self.assertRaisesRegex(RuntimeError, 'Missing credit tables'):
            migration.preflight(verify=True)
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance'):
            migration.apply(self.temp/'unlocked')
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
            with self.assertRaises(FileExistsError):
                migration.apply(first)
        with db.tx() as cur:
            credit_ledger.grant(cur, self.owner, 'synthetic', units=13, actor='admin', evidence='test')
        with maintenance.offline(test_database=True):
            self.assertEqual(migration.apply(self.temp/'repeat')['created'], [])
        self.assertEqual(migration.preflight(verify=True)['missing'], [])
        with db.tx() as cur:
            self.assertEqual(credit_ledger.balance(cur, self.owner)['available_units'], 13)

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
        self.assertFalse((self.temp/'partial'/'credit-migration.json').exists())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES[1:]))
        with maintenance.offline(test_database=True):
            report = migration.apply(self.temp/'resumed')
            self.assertEqual(report['created'], list(migration.TABLES[1:]))

    def test_drift_and_populated_subset_fail_before_unrelated_create(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            sql = migration.definitions()['credit_accounts']
            cur.execute(sql.replace('UNIQUE KEY', 'KEY'))
            with self.assertRaisesRegex(RuntimeError, 'schema drift'):
                migration.preflight()
            cur.execute('DROP TABLE credit_accounts')
            cur.execute(sql.replace('999999999999999999', '100'))
            with self.assertRaisesRegex(RuntimeError, 'schema drift'):
                migration.preflight()
            cur.execute('DROP TABLE credit_accounts')
            cur.execute(sql)
            cur.execute('CREATE TRIGGER bad_credit BEFORE INSERT ON credit_accounts '
                        'FOR EACH ROW SET NEW.available_units=1')
            with self.assertRaisesRegex(RuntimeError, 'Unexpected trigger'):
                migration.preflight()
            cur.execute('DROP TRIGGER bad_credit')
            cur.execute('INSERT INTO credit_accounts(owner_id,is_deleted) VALUES(%s,1)', (self.owner,))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError, 'Partial credit schema'):
                migration.apply(self.temp/'invalid')
        self.assertFalse((self.temp/'invalid').exists())
        with db.tx() as cur:
            cur.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                        "AND TABLE_NAME='credit_orders' LIMIT 1")
            self.assertIsNone(cur.fetchone())

    def test_restore_mismatch_does_not_create_source_tables(self):
        snapshot = maintenance.snapshot

        def damaged(directory):
            manifest = snapshot(directory)
            manifest['file_sha256'] = '0' * 64
            (directory/'manifest.json').write_text(json.dumps(manifest))
            return manifest

        directory = self.temp/'corrupt'
        with maintenance.offline(test_database=True), patch.object(maintenance, 'snapshot', damaged):
            with self.assertRaisesRegex(RuntimeError, 'Isolated restore failed'):
                migration.apply(directory)
        self.check_cleanup(directory)
        self.assertTrue((directory/'database.jsonl.gz').is_file())
        self.assertFalse((directory/'credit-migration.json').exists())
        self.assertEqual(migration.preflight()['missing'], list(migration.TABLES))

    def test_exclusion_and_indexed_probes(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            with self.assertRaisesRegex(RuntimeError, 'connection still active'):
                with maintenance.offline(test_database=True):
                    self.fail('Concurrent writer was ignored')
            cur.execute("SELECT GET_LOCK(CONCAT('updream-offline:',DATABASE()),0) AS acquired")
            self.assertTrue(cur.fetchone()['acquired'])
            with self.admin.cursor() as admin:
                admin.execute("SELECT GET_LOCK(CONCAT('updream-offline:',%s),0) AS acquired",
                              (os.environ['XIAOBAI_DB_NAME'],))
                self.assertFalse(admin.fetchone()['acquired'])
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
