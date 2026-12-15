"""V6 maintenance migration and backup restore on owned disposable MySQL databases."""
from pathlib import Path
import tempfile
import unittest

import check_remaining_db_risks as fixtures
from scripts import migrate_storyboards
from shared import db, maintenance
from shared.settings import DATA
from v6_migration_hooks import migration_evidence


class StoryboardMigration(unittest.TestCase):
    setUp = fixtures.FinalProtocol.setUp
    tearDown = fixtures.FinalProtocol.tearDown
    create_database = fixtures.FinalProtocol.create_database
    use = fixtures.FinalProtocol.use
    load_final = fixtures.FinalProtocol.load_final
    fixture = fixtures.FinalProtocol.fixture

    @migration_evidence(calls=['migrate_storyboards.apply', 'migrate_storyboards.apply'], table_count=2)
    def test_additive_migration_and_repeat_preserve_original_business_data(self):
        uid, cid, tid = self.fixture()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                for table in migrate_storyboards.TABLES:
                    cur.execute('DROP TABLE ' + table)
                cur.execute("ALTER TABLE discovery_model_attempts "
                            "MODIFY job_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原素材发现任务', "
                            "MODIFY kind VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'responses/image_filter'")
            before = maintenance.data_fingerprints()
            migrate_storyboards.apply()
            migrate_storyboards.apply()
            after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                                                 order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)
            with db.connect() as connection, connection.cursor() as cur:
                cur.execute('SHOW CREATE TABLE discovery_model_attempts')
                definition=cur.fetchone()['Create Table']
                for _, comment in migrate_storyboards.COMMENTS:
                    self.assertIn("COMMENT '" + comment + "'", definition)

    @migration_evidence(calls=['migrate_storyboards.apply'], table_count=1)
    def test_schema_drift_rejects_before_creating_missing_table(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('DROP TABLE storyboard_tasks')
                cur.execute('ALTER TABLE storyboard_operations DROP INDEX uk_storyboard_operation')
            with self.assertRaisesRegex(RuntimeError, 'schema drift'):
                migrate_storyboards.apply()
            with db.connect() as connection, connection.cursor() as cur:
                cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                            "AND TABLE_NAME='storyboard_tasks'")
                self.assertIsNone(cur.fetchone())

    @migration_evidence(calls=['maintenance.snapshot', 'maintenance.restore_into_empty', 'migrate_storyboards.apply'], table_count=2)
    def test_backup_restore_preserves_child_refs_audit_times_and_original_records(self):
        uid, cid, tid = self.fixture()
        task = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO storyboard_tasks(task_id,conversation_id,status,revision,session_ref) "
                        "VALUES(%s,%s,'completed',1,%s)", (task, cid, db.encode({'sha256': '1' * 64, 'size': 1024})))
            cur.execute("INSERT INTO storyboard_operations(task_id,revision,conversation_id,input_id,lease_token,"
                        "call_key,action,state,input_ref,response_ref,result_ref) VALUES(%s,1,%s,%s,%s,%s,'create','completed',%s,%s,%s)",
                        (task, cid, tid, db.ident(), '2' * 64, '{}', '{"sha256":"raw-kept"}', '{"sha256":"kept"}'))
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='v6-restore-') as folder:
            backup = Path(folder) / 'backup'
            with maintenance.offline(test_database=True):
                maintenance.snapshot(backup)
                before = maintenance.data_fingerprints()
            self.use(self.create_database())
            with maintenance.offline(test_database=True):
                maintenance.restore_into_empty(backup)
                self.assertEqual(maintenance.data_fingerprints(), before)
                migrate_storyboards.apply()


if __name__ == '__main__':
    unittest.main()
