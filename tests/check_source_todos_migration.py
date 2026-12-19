"""Real owned-DB migration checks: no production DDL or row changes."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from todos_migration_evidence import migration_case

import check_agent_settings as fixtures
from shared import db, maintenance
from scripts import migrate_source_todos as migration


class TodosMigration(unittest.TestCase):
    setUp = fixtures.AgentSettings.setUp
    close_database = fixtures.AgentSettings.close_database

    @migration_case('apply', 'apply')
    def test_exact_url_group_state_description_upgrade_preserves_original_rows_and_repeats(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE research_selection_groups MODIFY COLUMN '+migration.RESEARCH_STATE_OLD)
                cur.execute('INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality) '
                            "VALUES(%s,%s,%s,%s,'video')",(db.ident(),self.cid,db.ident(),db.ident()))
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            migration.apply();migration.apply()
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                order_by={name:row['order'] for name,row in before.items()})
            self.assertEqual(before,after)

    @migration_case('apply', missing='catalog_character_selections')
    def test_url_group_state_change_rejects_other_drift_before_any_persistent_ddl(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE research_selection_groups MODIFY COLUMN '+migration.RESEARCH_STATE_OLD)
                cur.execute('ALTER TABLE research_selection_groups DROP INDEX idx_research_group_pending')
                cur.execute('DROP TABLE catalog_character_selections')
            with self.assertRaisesRegex(RuntimeError,'no persistent DDL applied'):migration.apply()
            with db.tx() as cur:
                cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                            "AND TABLE_NAME='catalog_character_selections'")
                self.assertIsNone(cur.fetchone())

    @migration_case('apply', 'apply')
    def test_exact_legacy_approval_index_upgrade_preserves_rows_and_repeats(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE approvals DROP INDEX ix_approval_run_status')
                aid=db.ident()
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) "
                    "VALUES(%s,%s,'original','smoke',%s,'consumed','unchanged','{}')",(aid,db.ident(),aid))
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            migration.apply();migration.apply()
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                order_by={name:row['order'] for name,row in before.items()})
            self.assertEqual(before,after)

    @migration_case('apply', missing='catalog_character_selections')
    def test_approval_index_upgrade_rejects_other_drift_before_new_tables(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE approvals DROP INDEX ix_approval_run_status')
                cur.execute('ALTER TABLE approvals DROP INDEX ix_approval_status')
                cur.execute('DROP TABLE catalog_character_selections')
            with self.assertRaisesRegex(RuntimeError,'no persistent DDL applied'):migration.apply()
            with db.tx() as cur:
                cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                    "AND TABLE_NAME='catalog_character_selections'")
                self.assertIsNone(cur.fetchone())

    @migration_case('apply', 'apply', 'apply')
    def test_all_tables_first_install_and_idempotent_rerun_preserve_original_columns(self):
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance exclusion required'):
            migration.apply()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                for table in migration.TABLES:
                    cur.execute('DROP TABLE ' + table)
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance', None)
            migration.apply()
            migration.apply()
            after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)
            with db.tx() as cur:
                cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() '
                            'AND TABLE_NAME IN (' + ','.join(['%s'] * len(migration.TABLES)) + ')', migration.TABLES)
                self.assertEqual(len(cur.fetchall()), len(migration.TABLES))

    @migration_case('apply', missing='agent_prompt_profiles')
    def test_writer_drift_preflight_precedes_missing_settings_ddl(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('DROP TABLE agent_prompt_profiles')
                cur.execute('ALTER TABLE scriptwriter_operations DROP INDEX uk_scriptwriter_artifact')
            with self.assertRaisesRegex(RuntimeError, 'no persistent DDL applied'):
                migration.apply()
            with db.tx() as cur:
                cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES '
                            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='agent_prompt_profiles'")
                self.assertIsNone(cur.fetchone())

    @migration_case('apply')
    def test_rerun_keeps_original_writer_receipts_and_settings(self):
        task, turn = db.ident(), db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,revision,artifact_version,effective_settings,session_ref) '
                        "VALUES(%s,%s,'completed',1,1,%s,%s)",
                        (task, self.cid, db.encode({'model': 'original-model'}), db.encode({'sha256': 'a' * 64, 'size': 7})))
            cur.execute('INSERT INTO scriptwriter_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,action,state,artifact_version,input_ref,result_ref) '
                        "VALUES(%s,1,%s,%s,%s,%s,'create','completed',1,%s,%s)",
                        (task, self.cid, turn, db.ident(), 'b' * 64, db.encode({'sha256': 'b' * 64, 'size': 8}),
                         db.encode({'sha256': 'a' * 64, 'size': 7})))
        with maintenance.offline(test_database=True):
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance', None)
            migration.apply()
            after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)

    @migration_case('apply', 'apply')
    def test_exact_old_storyboard_schema_accepts_only_the_known_added_column(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE storyboard_tasks DROP COLUMN effective_settings')
                cur.execute("INSERT INTO storyboard_tasks(task_id,conversation_id,status) VALUES(%s,%s,'failed')",
                            (db.ident(), self.cid))
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance', None)
            migration.apply()
            after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)
            migration.apply()

    @migration_case('apply', missing='agent_prompt_profiles')
    def test_old_storyboard_unknown_drift_blocks_all_persistent_changes(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE storyboard_tasks DROP COLUMN effective_settings')
                cur.execute('ALTER TABLE storyboard_tasks DROP INDEX idx_storyboard_conversation')
                cur.execute('DROP TABLE agent_prompt_profiles')
            with self.assertRaisesRegex(RuntimeError, 'no persistent DDL applied'):
                migration.apply()
            with db.tx() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='agent_prompt_profiles'")
                self.assertEqual(cur.fetchone()['n'], 0)

    @migration_case('apply', 'apply')
    def test_old_material_build_receipts_and_shared_cursors_survive_encoder_column(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE material_search_index_builds DROP COLUMN encoder_ref')
                cur.execute("INSERT INTO material_search_index_builds(collection_name,state,base_revision,schema_version,analyzer_version) "
                            "VALUES('owned_old_collection','ready',17,2,'legacy')")
                cur.execute("UPDATE material_search_index_state SET active_collection='owned_old_collection',"
                            "base_change_id=12,applied_change_id=34 WHERE scope_key='global'")
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance', None)
            migration.apply()
            migration.apply()
            after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
                order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)
            with db.tx() as cur:
                cur.execute("SELECT encoder_ref FROM material_search_index_builds WHERE collection_name='owned_old_collection'")
                self.assertIsNone(cur.fetchone()['encoder_ref'])

    @migration_case('apply', missing='agent_prompt_profiles')
    def test_old_index_build_drift_blocks_all_ddl(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE material_search_index_builds DROP COLUMN encoder_ref')
                cur.execute('ALTER TABLE material_search_index_builds DROP INDEX idx_material_build_retired')
                cur.execute('DROP TABLE agent_prompt_profiles')
            with self.assertRaisesRegex(RuntimeError, 'no persistent DDL applied'):
                migration.apply()
            with db.tx() as cur:
                cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                            "AND TABLE_NAME='agent_prompt_profiles'")
                self.assertIsNone(cur.fetchone())


    @migration_case('snapshot', 'apply', 'restore_into_empty', 'snapshot', 'apply')
    def test_full_offline_migration_backup_replay_and_rerun_keep_original_requests(self):
        self.restore_database = 'xiaobai_claim_check_restore_' + db.ident()[:12]
        with self.admin.cursor() as cur:
            cur.execute('CREATE DATABASE `' + self.restore_database + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        def cleanup():
            with self.admin.cursor() as cur:
                cur.execute('DROP DATABASE `' + self.restore_database + '`')
        self.addCleanup(cleanup)

        approval, job, request = db.ident(), db.ident(), db.ident()
        gates = ('reference_dispatch_v1', 'catalog_selection_v1', 'design_review_v1')
        def migrate(folder):
            with patch.object(sys, 'argv', ['migrate_source_todos', '--backup-dir', str(folder)]):
                migration.main()
            manifest = json.loads((folder / 'manifest.json').read_text())
            report = json.loads((folder / 'source-todos-migration.json').read_text())
            self.assertEqual(manifest['database'], self.database)
            self.assertTrue(report['original_data_preserved'])
            self.assertEqual(report['backup_sha256'], manifest['file_sha256'])
            with db.tx() as cur:
                cur.execute('SELECT protocol,state FROM runtime_protocol_state WHERE protocol IN (%s,%s,%s) LIMIT 3', gates)
                self.assertEqual({row['protocol']: row['state'] for row in cur.fetchall()}, dict.fromkeys(gates,'ready'))
                cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s AND request_key=%s', (job,request))
                self.assertEqual(cur.fetchone(), {'task_id':'original-task','state':'accepted'})
                cur.execute('SELECT consumed_job_id,status FROM approvals WHERE id=%s', (approval,))
                self.assertEqual(cur.fetchone(), {'consumed_job_id':job, 'status':'consumed'})
                cur.execute('SELECT applied_change_id FROM material_search_index_state WHERE scope_key=%s', ('global',))
                self.assertEqual(cur.fetchone()['applied_change_id'], 34)
            return manifest

        def triggers():
            with db.tx() as cur:
                cur.execute('SHOW TRIGGERS')
                rows = cur.fetchall()
                self.assertEqual(len(rows), 12)
                return {row['Trigger']: (row['Event'], row['Table'], row['Statement'], row['Timing']) for row in rows}

        with tempfile.TemporaryDirectory(dir=fixtures.ROOT/'.data') as tmp, patch.dict(os.environ,
                XIAOBAI_S3_BUCKET='', XIAOBAI_BOS_BUCKET=''):
            backup = Path(tmp)/'before'
            with maintenance.offline(test_database=True):
                with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                    for table in migration.TABLES:
                        if table not in ('approvals','storyboard_tasks','research_selection_groups','material_search_index_builds'):
                            cur.execute('DROP TABLE ' + table)
                    # Match both historical ALTER sequences, not just fresh schema minus the additions.
                    cur.execute("ALTER TABLE approvals DROP INDEX ix_approval_run_status, "
                                "MODIFY pk_id BIGINT NOT NULL AUTO_INCREMENT, MODIFY dedupe_key CHAR(64) NOT NULL, "
                                "MODIFY consumed_job_id CHAR(32) COMMENT '一次消费绑定的原媒体任务' AFTER mtime")
                    cur.execute("ALTER TABLE material_search_index_builds DROP INDEX idx_material_build_retired")
                    cur.execute("ALTER TABLE material_search_index_builds ADD INDEX idx_material_build_retired "
                                "(state,is_deleted,retired_at,id)")
                    cur.execute('ALTER TABLE storyboard_tasks DROP COLUMN effective_settings')
                    cur.execute('ALTER TABLE material_search_index_builds DROP COLUMN encoder_ref')
                    cur.execute('ALTER TABLE research_selection_groups MODIFY COLUMN ' + migration.RESEARCH_STATE_OLD)
                    cur.execute('DELETE FROM runtime_protocol_state WHERE protocol IN (%s,%s,%s)', gates)
                    cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope) "
                                "VALUES(%s,%s,'original','smoke',%s,%s,'consumed','原许可','{}')",
                                (approval,self.cid,job,approval))
                    cur.execute("INSERT INTO provider_attempts(job_id,request_key,conversation_id,item_id,media_kind,state,task_id,receipt) "
                                "VALUES(%s,%s,%s,'shot-1','video','accepted','original-task',%s)",
                                (job,request,self.cid,db.encode({'node_id':'original-video','credits_charged':7})))
                    cur.execute("UPDATE material_search_index_state SET active_collection='owned_old_collection',"
                                "base_change_id=12,applied_change_id=34 WHERE scope_key='global'")
                original = maintenance.data_fingerprints()
                definitions = triggers()
                saved = migrate(backup)
                converted = maintenance.data_fingerprints()

            with patch.dict(os.environ, XIAOBAI_DB_NAME=self.restore_database):
                with maintenance.offline(test_database=True):
                    self.assertEqual(maintenance.restore_into_empty(backup), saved)
                    self.assertEqual(maintenance.data_fingerprints(), original)
                    self.assertEqual(triggers(), definitions)

            with maintenance.offline(test_database=True):
                migrate(Path(tmp)/'after')
                after = maintenance.data_fingerprints()
                for name in ('database_maintenance', 'runtime_protocol_state'):
                    after.pop(name)
                    converted.pop(name)
                self.assertEqual(after, converted)
                self.assertEqual(triggers(), definitions)


if __name__ == '__main__':
    unittest.main()
