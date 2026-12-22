"""Actual MySQL V3→V4 migration, failure gates and empty-database restore."""
import os
import json
import sys
from pathlib import Path
import tempfile
import unittest

import check_v4_discovery_queue as queue_cases
from scripts import migrate_v4
from scripts.migrate_final_protocol import authority_fingerprints
from shared import admission, db, maintenance, v4_schema
from shared.objects import ObjectStore


ROOT = Path(__file__).resolve().parents[1]


class V4Migration(unittest.TestCase):
    setUp = queue_cases.DiscoveryQueue.setUp
    cleanup = queue_cases.DiscoveryQueue.cleanup
    job = queue_cases.DiscoveryQueue.job

    def test_v4_domain_migration_preserves_originals_and_recovers_partial_ddl(self):
        jid=self.job('run_generation')
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET payload=JSON_OBJECT('phase','design') WHERE id=%s",(jid,))
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('ALTER TABLE media_jobs MODIFY COLUMN admission_category VARCHAR(16) '
                        'GENERATED ALWAYS AS ('+migrate_v4.V4_CATEGORY_EXPRESSION+') STORED')
            cur.execute('ALTER TABLE media_jobs DROP COLUMN generation_domain')
            cur.execute('ALTER TABLE provider_attempts DROP INDEX ix_provider_domain_state, DROP INDEX ix_provider_domain_created')
            cur.execute("DELETE FROM media_queue_usage WHERE category='image_generation'")
        before=self.fingerprints()
        with self.assertRaisesRegex(RuntimeError,'category migration'):
            v4_schema.require_ready()
        # Explicit DDL interruption after the additive column, before backfill.
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute("ALTER TABLE media_jobs ADD COLUMN generation_domain VARCHAR(5) NOT NULL DEFAULT 'video'")
        with maintenance.offline(test_database=True):
            migrate_v4.apply()
            migrate_v4.apply()
        self.assertEqual(self.fingerprints(before),before)
        with db.tx() as cur:
            cur.execute('SELECT generation_domain,admission_category FROM media_jobs WHERE id=%s',(jid,))
            self.assertEqual(cur.fetchone(),{'generation_domain':'image','admission_category':'image_generation'})
            cur.execute('SELECT category FROM media_job_queue WHERE job_id=%s',(jid,))
            self.assertEqual(cur.fetchone()['category'],'image_generation')
        self.assertTrue(admission.audit())
        v4_schema.require_ready()

    def test_runtime_dml_account_reads_actual_triggers_without_ddl_privileges(self):
        import pymysql
        username = 'v4_reader_' + db.ident()[:10]
        password = db.ident()
        with self.admin.cursor() as cur:
            cur.execute('CREATE USER %s@\'%%\' IDENTIFIED BY %s', (username, password))
            cur.execute('GRANT SELECT,INSERT,UPDATE,DELETE ON `' + self.name + '`.* TO %s@\'%%\'', (username,))
        try:
            os.environ.update(XIAOBAI_DB_USER=username, XIAOBAI_DB_PASSWORD=password)
            with self.assertRaisesRegex(RuntimeError, 'trigger migration'):
                v4_schema.require_ready()
            os.environ.update(XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'])
            with maintenance.offline(test_database=True):
                migrate_v4.apply(runtime_account=(username, '%'))
            os.environ.update(XIAOBAI_DB_USER=username, XIAOBAI_DB_PASSWORD=password)
            v4_schema.require_ready()
            with db.tx() as cur:
                cur.execute('SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE() LIMIT 7')
                self.assertFalse(cur.fetchall())
                self.assertEqual(set(v4_schema.read_media_triggers(cur)), set(v4_schema.ALL_TRIGGERS))
                with self.assertRaises(pymysql.err.OperationalError):
                    cur.execute('DROP TRIGGER queue_usage_turns_insert')
            with self.admin.cursor() as cur:
                cur.execute('DROP TRIGGER `' + self.name + '`.queue_usage_turns_insert')
            with self.assertRaisesRegex(RuntimeError, 'trigger migration'):
                v4_schema.require_ready()
        finally:
            os.environ.update(XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'])
            with self.admin.cursor() as cur:
                cur.execute('DROP USER IF EXISTS %s@\'%%\'', (username,))

    def test_restored_protocol_reader_is_bound_to_empty_target_not_source_database(self):
        with maintenance.offline(test_database=True):
            migrate_v4.apply()
        target = 'xiaobai_claim_check_v4_reader_' + db.ident()[:10]
        with tempfile.TemporaryDirectory(dir=ROOT / '.data/v4', prefix='reader-restore-') as folder:
            backup = Path(folder) / 'backup'
            with maintenance.offline(test_database=True):
                maintenance.snapshot(backup)
            with self.admin.cursor() as cur:
                cur.execute('CREATE DATABASE `' + target + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
                cur.execute('DROP TRIGGER `' + self.name + '`.queue_usage_turns_insert')
            try:
                os.environ['XIAOBAI_DB_NAME'] = target
                with maintenance.offline(test_database=True):
                    maintenance.restore_into_empty(backup)
                with db.tx() as cur:
                    cur.execute('CALL runtime_protocol_triggers()')
                    self.assertEqual({row['TRIGGER_NAME'] for row in cur.fetchall()}, set(v4_schema.ALL_TRIGGERS))
                    cur.nextset()
                    cur.execute("SELECT SECURITY_TYPE FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE() "
                                "AND ROUTINE_NAME='runtime_protocol_triggers' LIMIT 1")
                    self.assertEqual(cur.fetchone()['SECURITY_TYPE'], 'DEFINER')
                v4_schema.require_ready()
            finally:
                os.environ['XIAOBAI_DB_NAME'] = self.name
                with self.admin.cursor() as cur:
                    cur.execute('DROP DATABASE `' + target + '`')

    def historical_plan(self, title='历史剧本', *, archived=False, run_id='legacy_run'):
        from shared.settings import BUSINESS
        if str(BUSINESS) not in sys.path: sys.path.insert(0, str(BUSINESS))
        SHOOTING_RULESET = "ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3"
        parent = ROOT / '.data/v4'; parent.mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(prefix='plan-migration-', dir=parent); self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        source = root / 'run_state.json'
        source.write_text(json.dumps({'schema_version': 'video_agent.run_state/v2', 'shooting_ruleset': SHOOTING_RULESET,
            'run_id': run_id, 'plan_version': 3, 'topic': title, 'video_shots': [], 'bound_characters': [],
            'script_confirmed': True, 'historical_task_id': 'original-paid-task', 'post_outputs': [{'output_video':'original.mp4'}]}))
        # This fixture injects missing local objects and verifies original bytes.
        # Do not inherit the runner's BOSS configuration for these filesystem checks.
        store = ObjectStore()
        store.bucket = None
        store.local = root / 'objects'
        ref = store.put(source); jid = self.job('video_read')
        manifest = {'runs/' + run_id + '/run_state.json': ref}
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s', (jid,)); cid = cur.fetchone()['conversation_id']
            cur.execute('UPDATE conversations SET workspace=%s,is_deleted=%s WHERE id=%s', (db.encode(manifest), int(archived), cid))
        return store, cid, ref, source, manifest

    def test_historical_plan_conversion_keeps_original_objects_without_consent(self):
        self.legacy()
        store, cid, ref, source, manifest = self.historical_plan()
        original = source.read_bytes(); before = self.fingerprints()
        with maintenance.offline(test_database=True):
            first = migrate_v4.apply(store=store)
            second = migrate_v4.apply(store=store)
        self.assertEqual(first['inserted'], 1); self.assertEqual(second['inserted'], 0)
        self.assertEqual(second['existing'], 1)
        self.assertEqual(self.fingerprints(before), before)
        self.assertEqual((store.local / store.key(ref)).read_bytes(), original)
        with db.tx() as cur:
            cur.execute('SELECT confirmed_hash,script_doc FROM creative_plans WHERE conversation_id=%s', (cid,))
            row = cur.fetchone()
            self.assertIsNone(row['confirmed_hash'], 'source flag is not actual consent')
            self.assertIn('历史剧本', db.decode(row['script_doc'])['title'])
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (cid,)); self.assertIsNone(cur.fetchone())

    def test_prior_confirmed_sql_consent_is_preserved(self):
        self.check_prior_consent_conversion(True)

    def test_prior_unconfirmed_sql_plan_is_not_authorized(self):
        self.check_prior_consent_conversion(False)

    def check_prior_consent_conversion(self,confirmed):
        from scripts.backfill_v4_scripts import prepare_file
        store,cid,ref,source,manifest=self.historical_plan(run_id='legacy_confirmed' if confirmed else 'legacy_unconfirmed')
        original=source.read_bytes()
        prepared,_=prepare_file(store,ref,'legacy_confirmed' if confirmed else 'legacy_unconfirmed',
                                source.parent/'loaded.json',manifest)
        legacy_hash=db.fingerprint([prepared['run_id'],prepared['plan_version'],prepared['script_doc']])
        with db.tx() as cur:
            cur.execute('INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc,confirmed_hash) '
                        'VALUES(%s,%s,%s,%s,%s,%s)',(cid,prepared['run_id'],prepared['plan_version'],legacy_hash,
                                                 db.encode(prepared['script_doc']),legacy_hash if confirmed else None))
            cur.execute('SELECT ctime,mtime FROM creative_plans WHERE conversation_id=%s',(cid,))
            timestamps=cur.fetchone()
        with maintenance.offline(test_database=True):
            migrate_v4.apply(store=store)
            migrate_v4.apply(store=store)
        with db.tx() as cur:
            cur.execute('SELECT content_hash,confirmed_hash,ctime,mtime FROM creative_plans WHERE conversation_id=%s',(cid,))
            row=cur.fetchone()
            self.assertEqual(row['content_hash'],prepared['content_hash'])
            self.assertEqual(row['confirmed_hash'],prepared['content_hash'] if confirmed else None)
            self.assertEqual({key:row[key] for key in timestamps},timestamps)
        self.assertEqual((store.local/store.key(ref)).read_bytes(),original)


    def test_archived_plan_metadata_and_identity_remain_archived(self):
        self.legacy()
        store, cid, _, _, _ = self.historical_plan(archived=True)
        before = self.fingerprints()
        with maintenance.offline(test_database=True): migrate_v4.apply(store=store)
        self.assertEqual(self.fingerprints(before), before)
        with db.tx() as cur:
            cur.execute('SELECT run_id,is_deleted,confirmed_hash FROM creative_plans WHERE conversation_id=%s', (cid,))
            self.assertEqual(cur.fetchone(), {'run_id':'legacy_run','is_deleted':1,'confirmed_hash':None})

    def test_missing_historical_object_leaves_migration_closed(self):
        self.legacy()
        store, _, ref, _, _ = self.historical_plan()
        (store.local / store.key(ref)).unlink()  # Owned object fault injection only.
        before = self.fingerprints()
        with maintenance.offline(test_database=True), self.assertRaises(Exception): migrate_v4.apply(store=store)
        self.assertEqual(self.fingerprints(before), before)
        with maintenance.offline(test_database=True), db.tx() as cur:
            with self.assertRaisesRegex(RuntimeError, 'migration is incomplete'):
                v4_schema.verify_offline_v4_stage(cur, v4_schema.trigger_definitions(), completed=True)
        with self.assertRaisesRegex(RuntimeError, 'migration required'): v4_schema.require_ready()

    def test_partial_metadata_conversion_resumes_without_overwriting_existing(self):
        self.legacy()
        first_store, first_cid, first_ref, _, _ = self.historical_plan('第一份')
        second_store, _, second_ref, _, _ = self.historical_plan('第二份')
        class InterruptedStore:
            stopped = True
            def get(self, ref, destination):
                if ref == second_ref and self.stopped: raise RuntimeError('owned interruption')
                return (first_store if ref == first_ref else second_store).get(ref, destination)
        store = InterruptedStore(); before = self.fingerprints()
        with maintenance.offline(test_database=True), self.assertRaisesRegex(RuntimeError, 'owned interruption'):
            migrate_v4.apply(store=store)
        with db.tx() as cur:
            cur.execute('SELECT id,ctime,mtime FROM creative_plans WHERE conversation_id=%s', (first_cid,)); original = cur.fetchone()
        store.stopped = False
        with maintenance.offline(test_database=True): result = migrate_v4.apply(store=store)
        self.assertEqual(result['existing'], 1); self.assertEqual(result['inserted'], 1)
        self.assertEqual(self.fingerprints(before), before)
        with db.tx() as cur:
            cur.execute('SELECT id,ctime,mtime FROM creative_plans WHERE conversation_id=%s', (first_cid,))
            self.assertEqual(cur.fetchone(), original)

    def test_unsupported_plan_stops_without_overwriting_original(self):
        self.legacy()
        store, cid, _, source, manifest = self.historical_plan()
        state = json.loads(source.read_text()); state['shooting_ruleset'] = 'unknown-future-protocol'
        source.write_text(json.dumps(state)); manifest['runs/legacy_run/run_state.json'] = store.put(source)
        with db.tx() as cur: cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest), cid))
        before = self.fingerprints()
        with maintenance.offline(test_database=True), self.assertRaisesRegex(ValueError, 'unsupported shooting protocol'):
            migrate_v4.apply(store=store)
        self.assertEqual(self.fingerprints(before), before)

    def test_pre_v3_archive_keeps_bytes_and_tasks_without_fabricated_version(self):
        self.legacy()
        store, cid, _, source, manifest = self.historical_plan('Old protocol')
        state = json.loads(source.read_text())
        state['schema_version'] = 'video_agent.run_state/v1'
        state.pop('shooting_ruleset'); state.pop('plan_version')
        source.write_text(json.dumps(state)); original = source.read_bytes()
        ref = store.put(source); manifest['runs/legacy_run/run_state.json'] = ref
        for archived in (False, True):
            with self.subTest(archived=archived):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET workspace=%s,is_deleted=%s WHERE id=%s',
                                (db.encode(manifest), int(archived), cid))
                before = self.fingerprints()
                with maintenance.offline(test_database=True):
                    result = migrate_v4.apply(store=store)
                self.assertEqual(result['legacy_preserved'], 1)
                self.assertEqual(result['inserted'], 0)
                self.assertEqual(self.fingerprints(before), before)
                self.assertEqual((store.local/store.key(ref)).read_bytes(), original)
                with db.tx() as cur:
                    cur.execute('SELECT id FROM creative_plans WHERE conversation_id=%s LIMIT 1', (cid,))
                    self.assertIsNone(cur.fetchone())
                with maintenance.offline(test_database=True), db.tx() as cur:
                    v4_schema.verify_offline_v4_stage(cur, v4_schema.trigger_definitions(), completed=True)
                with self.assertRaisesRegex(RuntimeError, 'migration required'): v4_schema.require_ready()

    def fingerprints(self, original=None):
        with maintenance.offline(test_database=True):
            return authority_fingerprints(
                columns={table: row['columns'] for table, row in original.items()} if original is not None else None,
                order_by={table: row['order'] for table, row in original.items()} if original is not None else None)

    def legacy(self):
        definitions = v4_schema.trigger_definitions()
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('DROP TABLE runtime_protocol_state')
            for table in v4_schema.V6_TABLES:cur.execute('DROP TABLE '+table)
            cur.execute('DROP TABLE discovery_model_attempts')
            cur.execute('DROP TABLE interaction_gates')
            cur.execute('DROP TABLE interaction_receipts')
            cur.execute('DROP TABLE creative_plans')
            cur.execute('DROP TABLE generation_plans')
            cur.execute('ALTER TABLE queue_admission_usage DROP INDEX idx_queue_admission_nonzero')
            for name in definitions:
                cur.execute('DROP TRIGGER `' + name + '`')
            cur.execute('ALTER TABLE media_jobs MODIFY COLUMN admission_category VARCHAR(16) '
                        'GENERATED ALWAYS AS (' + migrate_v4.V3_CATEGORY_EXPRESSION + ') STORED')
            for definition in definitions.values():
                definition = definition.replace(",'interaction'", "")
                for scope in ('NEW', 'OLD'):
                    definition = definition.replace(scope + '.admission_category',
                        "IF(" + scope + ".kind='run_generation','generation','editing')")
                cur.execute(definition)

    def test_old_schema_cannot_start_new_workers(self):
        self.legacy()
        with self.assertRaisesRegex(RuntimeError, 'category migration required'):
            v4_schema.require_ready()

    def test_migrate_preserves_history_and_reclassifies_pending_jobs(self):
        self.legacy()
        jid = self.job('reference_discover')
        archived = self.job('video_read')
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET is_deleted=1,payload=%s WHERE id=%s",
                        (db.encode({'historical': '原模板与产物', 'files': ['original.mp4']}), archived))
        before = self.fingerprints()
        with maintenance.offline(test_database=True):
            migrate_v4.apply()
        self.assertEqual(self.fingerprints(before), before)
        self.assertTrue(admission.audit())
        with db.tx() as cur:
            cur.execute('SELECT category FROM media_job_queue WHERE job_id=%s AND is_deleted=0', (jid,))
            self.assertEqual(cur.fetchone()['category'], 'discovery')
            cur.execute('SELECT status,is_deleted FROM media_jobs WHERE id=%s', (archived,))
            self.assertEqual(cur.fetchone(), {'status': 'queued', 'is_deleted': 1})

    def test_rerun_after_partial_ddl_preserves_original_identity(self):
        self.legacy()
        self.job('reference_discover')
        before = self.fingerprints()
        with maintenance.offline(test_database=True):
            migrate_v4.install_discovery_structure()
        # Explicit crash boundary: schema installed, old projections retained.
        with maintenance.offline(test_database=True):
            with db.tx() as cur, self.assertRaisesRegex(RuntimeError, 'migration is incomplete'):
                v4_schema.verify_offline_v4_stage(cur,v4_schema.trigger_definitions(),completed=True)
        with self.assertRaisesRegex(RuntimeError,'table migration required'):
            v4_schema.require_ready()
        with maintenance.offline(test_database=True):
            migrate_v4.apply()
            migrate_v4.apply()
        self.assertEqual(self.fingerprints(before), before)
        self.assertTrue(admission.audit())

    def test_missing_trigger_fails_startup(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('DROP TRIGGER queue_usage_media_jobs_update')
        with self.assertRaisesRegex(RuntimeError, 'trigger migration required'):
            v4_schema.require_ready()

    def test_no_maintenance_authority_cannot_migrate(self):
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance exclusion required'):
            migrate_v4.apply()

    def test_unknown_trigger_is_rejected_without_overwriting(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('DROP TRIGGER queue_usage_media_jobs_update')
            cur.execute('CREATE TRIGGER queue_usage_media_jobs_update AFTER UPDATE ON media_jobs '
                        'FOR EACH ROW SET @v4_unknown_trigger=1')
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError, 'Unknown or missing media trigger'):
                migrate_v4.apply()
        with db.tx() as cur:
            self.assertIn('@v4_unknown_trigger', v4_schema.read_media_triggers(cur)['queue_usage_media_jobs_update']['ACTION_STATEMENT'])

    def test_backup_restores_exact_v3_business_data_and_triggers(self):
        self.legacy()
        self.job('reference_discover')
        store, cid, ref, source, manifest = self.historical_plan('恢复前的原剧本')
        original = source.read_bytes()
        before = self.fingerprints()
        target = 'xiaobai_claim_check_v4_restore_' + db.ident()[:10]
        parent = ROOT / '.data/v4'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='restore-case-', dir=parent) as folder:
            backup = Path(folder) / 'backup'
            with maintenance.offline(test_database=True):
                maintenance.snapshot(backup)
                migrate_v4.apply(store=store)
            with self.admin.cursor() as cur:
                cur.execute('CREATE DATABASE `' + target + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
            try:
                os.environ['XIAOBAI_DB_NAME'] = target
                with maintenance.offline(test_database=True):
                    maintenance.restore_into_empty(backup)
                self.assertEqual(self.fingerprints(), before)
                self.assertEqual((store.local / store.key(ref)).read_bytes(), original)
                with self.assertRaisesRegex(RuntimeError, 'category migration required'):
                    v4_schema.require_ready()
                with db.tx() as cur:
                    cur.execute('SELECT workspace FROM conversations WHERE id=%s', (cid,))
                    self.assertEqual(db.decode(cur.fetchone()['workspace']), manifest)
                    cur.execute("SELECT ACTION_STATEMENT FROM information_schema.TRIGGERS "
                                "WHERE TRIGGER_SCHEMA=DATABASE() AND TRIGGER_NAME='queue_usage_media_jobs_insert' LIMIT 1")
                    self.assertIn("IF(NEW.kind=", cur.fetchone()['ACTION_STATEMENT'])
            finally:
                os.environ['XIAOBAI_DB_NAME'] = self.name
                with self.admin.cursor() as cur:
                    cur.execute('DROP DATABASE `' + target + '`')


if __name__ == '__main__':
    from background_case_capture import install
    install(V4Migration)
    unittest.main(verbosity=2)
