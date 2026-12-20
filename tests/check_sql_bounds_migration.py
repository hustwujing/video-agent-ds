"""Offline migration interruption, idempotence and lossless backup evidence."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import check_real_machine_expansion as lab
from scripts import migrate_sql_bounds as migration
from shared import db,maintenance,sql_bounds_schema
from shared.settings import DATA


class BoundsDDL(lab.RealMySQL):
    def setUp(self):
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for table,indexes in sql_bounds_schema.INDEXES.items():
                cur.execute('SHOW INDEX FROM '+table);found={row['Key_name'] for row in cur.fetchall()}
                for name in indexes:
                    if name in found:cur.execute('ALTER TABLE '+table+' DROP INDEX '+name)
            cur.execute("SHOW COLUMNS FROM conversation_events LIKE 'progress_item_hash'")
            if cur.fetchone():cur.execute('ALTER TABLE conversation_events DROP COLUMN progress_item_hash')
        self.uid,self.cid,_,_=self.conversation()
        with db.tx() as cur:db.event(cur,self.cid,'job.progress',{'job_id':db.ident(),'item_id':'原始素材','percent':25})

    def original(self):
        with db.tx() as cur:
            cur.execute('SELECT pk_id,conversation_id,seq,turn_id,kind,ref_type,ref_id,payload,is_deleted,ctime,mtime FROM conversation_events ORDER BY pk_id')
            return cur.fetchall()

    def test_migration_requires_live_maintenance_authority(self):
        with self.assertRaisesRegex(RuntimeError,'Offline maintenance'):migration.apply()

    def test_partial_migration_is_reentrant_and_preserves_original_events(self):
        before=self.original()
        with maintenance.offline(test_database=True):
            # Simulate process exit after the generated column committed.
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE conversation_events ADD COLUMN progress_item_hash BINARY(32) GENERATED ALWAYS AS ('+sql_bounds_schema.PROGRESS_EXPRESSION+') STORED')
            migration.apply();migration.apply();sql_bounds_schema.require_ready()
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE sse_connections DROP INDEX ix_sse_active_scope, ADD INDEX ix_sse_active_scope(namespace)')
            with self.assertRaisesRegex(RuntimeError,'ix_sse_active_scope'):migration.apply()
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE sse_connections DROP INDEX ix_sse_active_scope')
            migration.apply();sql_bounds_schema.require_ready()
        self.assertEqual(self.original(),before)

    def test_existing_drift_is_rejected_before_any_new_ddl(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE sse_connections ADD INDEX ix_sse_active_scope(namespace)')
            with self.assertRaisesRegex(RuntimeError,'ix_sse_active_scope'):migration.apply()
            with db.tx() as cur:
                cur.execute("SHOW COLUMNS FROM conversation_events LIKE 'progress_item_hash'")
                self.assertIsNone(cur.fetchone())

    def test_maintenance_loss_stops_before_ddl(self):
        before=self.original()
        with patch.object(maintenance,'require_offline',side_effect=RuntimeError('maintenance lease lost')):
            with self.assertRaisesRegex(RuntimeError,'lease lost'):migration.apply()
        self.assertEqual(self.original(),before)

    def test_backup_and_new_writes_survive_compatible_code_rollback(self):
        before=self.original()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='sql-migration-backup-') as folder:
            with maintenance.offline(test_database=True):
                backup=maintenance.snapshot(Path(folder)/'before');migration.apply()
                self.assertTrue(backup['file_sha256'])
        with db.tx() as cur:db.event(cur,self.cid,'job.progress',{'job_id':db.ident(),'item_id':'after','percent':50})
        after=self.original();self.assertEqual(after[:-1],before)
        # Old INSERTs omit the new generated field; retain additive schema on
        # rollback, so post-release business events are never restored away.
        self.assertEqual(len(after),len(before)+1)
        sql_bounds_schema.require_ready()


if __name__ == '__main__':
    from background_case_capture import install
    install(BoundsDDL)
    unittest.main(verbosity=2)
