"""Owned MySQL offline projection, drift refusal and exact backup restoration."""
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch
import os
import subprocess
import sys
import json
import tempfile
import unittest

import check_remaining_db_risks as fixtures
from scripts import migrate_research_selection as migration, research_migration_guard as guard
from shared import db, maintenance
from shared.settings import DATA
from v6_research_hooks import research_evidence


class ResearchMigration(unittest.TestCase):
    setUp=fixtures.FinalProtocol.setUp
    tearDown=fixtures.FinalProtocol.tearDown
    create_database=fixtures.FinalProtocol.create_database
    use=fixtures.FinalProtocol.use
    load_final=fixtures.FinalProtocol.load_final
    fixture=fixtures.FinalProtocol.fixture

    def history(self):
        uid,cid,tid=self.fixture();job=db.ident();answered=db.ident();pending=db.ident()
        content={'schema':'ask_user/v1','gate_type':'reference_select','media_modality':'image','selection_mode':'single',
                 'options':[{'id':'a','label':'原角色','ref_token':'research_img:111111111111'}]}
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,result) "
                        "VALUES(%s,%s,%s,%s,'','image_search',%s,%s,'completed',%s)",
                        (job,cid,uid,tid,job,db.encode({'task_type':'character_art'}),db.encode({'images':[{'ref_token':'research_img:111111111111'}]})))
            for gate,state,response in ((answered,'answered',{'action':'select','selected_ids':['a']}),(pending,'pending',None)):
                cur.execute('INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,state,content,response,workspace_version,expires_at) '
                            'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL 1 DAY)',
                            (gate,cid,tid,gate,state,db.encode(content),db.encode(response) if response else None,'0'*64))
            cur.execute('DELETE FROM runtime_protocol_state WHERE protocol=%s',(migration.PROTOCOL,))
        return cid,job,answered,pending

    @research_evidence({'migration.apply': 2})
    def test_exact_backfill_expiry_and_repeat_preserve_old_results_and_answer(self):
        cid,job,answered,pending=self.history()
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            result=migration.apply()
            self.assertEqual(result['groups_created'],1);self.assertEqual(result['decisions_restored'],1)
            self.assertEqual(result['active_cards_expired'],1)
            self.assertEqual(migration.apply(),{'already_ready':True})
            after=maintenance.data_fingerprints(columns={table:row['columns'] for table,row in before.items()},order_by={table:row['order'] for table,row in before.items()})
            for table in ('media_jobs','turns','interaction_receipts','assets'):
                self.assertEqual(before[table],after[table])
            with db.tx() as cur:
                cur.execute('SELECT state,content,response FROM interaction_gates WHERE gate_id=%s',(answered,));old=cur.fetchone()
                self.assertEqual(old['state'],'answered');self.assertNotIn('research_group_id',db.decode(old['content']))
                self.assertEqual(db.decode(old['response']),{'action':'select','selected_ids':['a']})
                cur.execute('SELECT state FROM interaction_gates WHERE gate_id=%s',(pending,));self.assertEqual(cur.fetchone()['state'],'expired')
                cur.execute('SELECT discovery_job_id,confirmation_gate_id,state FROM research_selection_groups WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'discovery_job_id':job,'confirmation_gate_id':answered,'state':'selected'})

    @research_evidence({'migration.apply': 1})
    def test_drift_rejected_before_missing_table_creation(self):
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('DROP TABLE research_selection_groups')
                cur.execute('ALTER TABLE research_selection_candidates DROP INDEX uk_research_candidate')
            with self.assertRaisesRegex(RuntimeError,'schema drift'):migration.apply()
            with db.connect() as connection,connection.cursor() as cur:
                cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='research_selection_groups'")
                self.assertIsNone(cur.fetchone())

    @research_evidence({'maintenance.snapshot': 1, 'maintenance.restore_into_empty': 1, 'migration.apply': 2})
    def test_original_snapshot_restores_into_empty_database_after_projection(self):
        self.history()
        with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='research-restore-') as folder:
            backup=Path(folder)/'backup'
            with maintenance.offline(test_database=True):
                maintenance.snapshot(backup);before=maintenance.data_fingerprints();migration.apply()
            self.use(self.create_database())
            with maintenance.offline(test_database=True):
                maintenance.restore_into_empty(backup)
                self.assertEqual(maintenance.data_fingerprints(),before)
                self.assertEqual(migration.apply()['groups_created'],1)


    @research_evidence({'migration.apply': 1})
    def test_later_explicit_decline_revokes_earlier_exact_selection(self):
        cid,job,answered,pending=self.history()
        with db.tx() as cur:
            cur.execute("UPDATE interaction_gates SET state='declined',response=%s WHERE gate_id=%s",
                        (db.encode({'action':'decline','selected_ids':[]}),pending))
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();result=migration.apply()
            self.assertEqual(result['decisions_restored'],2)
            after=maintenance.data_fingerprints(columns={t:r['columns'] for t,r in before.items()},order_by={t:r['order'] for t,r in before.items()})
            for table in before:
                if table not in {*migration.TABLES,'runtime_protocol_state','database_maintenance'}:self.assertEqual(before[table],after[table])
            with db.tx() as cur:
                cur.execute('SELECT state,confirmation_gate_id FROM research_selection_groups WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'state':'skipped','confirmation_gate_id':pending})
                cur.execute('SELECT selected,usable FROM research_selection_candidates WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'selected':0,'usable':0})

    @research_evidence({'migration.apply': 1})
    def test_ambiguous_old_identity_is_pending_and_never_guesses_consent(self):
        cid,job,answered,pending=self.history();other=db.ident()
        with db.tx() as cur:
            cur.execute('SELECT owner_id,turn_id,payload,result FROM media_jobs WHERE id=%s',(job,));old=cur.fetchone()
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,result) "
                        "VALUES(%s,%s,%s,%s,'','image_search',%s,%s,'completed',%s)",
                        (other,cid,old['owner_id'],old['turn_id'],other,old['payload'],old['result']))
        with maintenance.offline(test_database=True):
            result=migration.apply()
            self.assertEqual(result['decisions_restored'],0);self.assertEqual(result['decisions_need_review'],1)
            with db.tx() as cur:
                cur.execute('SELECT state FROM research_selection_groups WHERE conversation_id=%s',(cid,))
                self.assertEqual([row['state'] for row in cur.fetchall()],['pending','pending'])
                cur.execute('SELECT selected FROM research_selection_candidates WHERE conversation_id=%s',(cid,))
                self.assertFalse(any(row['selected'] for row in cur.fetchall()))


    def usage_fixture(self, cid, pending):
        # No business material row is needed for these exact existing SQL refs.
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED']='1'
        with db.tx() as cur:
            for item,active in ((900001,2),(900002,0)):
                cur.execute('INSERT INTO material_version_usage(item_id,item_version,active_count,retained_count) VALUES(%s,1,%s,7)',(item,active))
            for task in (pending,db.ident()):
                cur.execute("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version) VALUES('interaction',%s,%s,900001,1)",(task,cid))

    @research_evidence({'migration.apply': 1})
    def test_exact_reference_release_changes_only_actual_usage_version(self):
        cid,_,_,pending=self.history();self.usage_fixture(cid,pending)
        with maintenance.offline(test_database=True):
            result=migration.apply()
            self.assertEqual(result['preservation'],{'original_columns_verified':True,'expired_cards':1,'released_references':1,'changed_usage_rows':1})
        with db.tx() as cur:
            cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=900001 AND item_version=1')
            self.assertEqual(cur.fetchone(),{'active_count':1,'retained_count':7})
            cur.execute("SELECT active FROM material_task_refs WHERE task_id=%s",(pending,));self.assertEqual(cur.fetchone()['active'],0)

    @research_evidence({'migration.apply': 5})
    def test_unrelated_gate_control_fields_are_never_exempt_from_preservation(self):
        _,_,answered,_=self.history();original=migration.project_history
        changes=(('state','superseded'),('revision',9),('response',db.encode({'action':'decline'})),
                 ('refresh_turn_id',db.ident()),('mtime','2000-01-01 00:00:00'))
        with maintenance.offline(test_database=True):
            for field,value in changes:
                with self.subTest(field=field):
                    with db.tx() as cur:
                        cur.execute('SELECT '+field+',mtime FROM interaction_gates WHERE gate_id=%s',(answered,));before=cur.fetchone()
                    def corrupt():
                        result=original()
                        with db.tx() as cur:cur.execute('UPDATE interaction_gates SET '+field+'=%s WHERE gate_id=%s',(value,answered))
                        return result
                    with patch.object(migration,'project_history',corrupt),self.assertRaisesRegex(RuntimeError,'preservation failed'):
                        migration.apply()
                    with db.tx() as cur:
                        cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s',(migration.PROTOCOL,));self.assertIsNone(cur.fetchone())
                        cur.execute('UPDATE interaction_gates SET '+field+'=%s,mtime=%s WHERE gate_id=%s',(before[field],before['mtime'],answered))

    @research_evidence({'migration.apply': 1})
    def test_target_card_revision_change_is_not_hidden_by_allowed_expiry(self):
        _,_,_,pending=self.history();original=migration.project_history
        def corrupt():
            result=original()
            with db.tx() as cur:cur.execute('UPDATE interaction_gates SET revision=revision+1 WHERE gate_id=%s',(pending,))
            return result
        with maintenance.offline(test_database=True),patch.object(migration,'project_history',corrupt):
            with self.assertRaisesRegex(RuntimeError,'preservation failed') as failure:migration.apply()
            diagnostic=str(failure.exception)
            self.assertIn('"table":"interaction_gates"',diagnostic)
            self.assertIn('"row_id":',diagnostic)
            self.assertIn('"expected_hash":',diagnostic)
            self.assertIn('"actual_hash":',diagnostic)
            self.assertNotIn('原角色',diagnostic)

    @research_evidence({'migration.apply': 2})
    def test_control_json_row_and_batch_limits_fail_before_projection(self):
        self.history()
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            for setting in ('MAX_ROW_BYTES','MAX_BATCH_BYTES'):
                with self.subTest(setting=setting),patch.object(guard,setting,1):
                    with self.assertRaisesRegex(RuntimeError,'verification resource bound exceeded') as failure:migration.apply()
                    self.assertIn('"table":"interaction_gates"',str(failure.exception))
                    self.assertIn('"batch_bytes":',str(failure.exception))
                    self.assertNotIn('原角色',str(failure.exception))
            after=maintenance.data_fingerprints(columns={t:r['columns'] for t,r in before.items()},order_by={t:r['order'] for t,r in before.items()})
            for table in before:
                if table!='database_maintenance':self.assertEqual(before[table],after[table])

    @research_evidence({'migration.apply': 1})
    def test_control_keyset_pages_release_mysql_before_local_digest_work(self):
        cid,job,_,_=self.history()
        with db.tx() as cur:
            cur.execute('SELECT turn_id FROM media_jobs WHERE id=%s',(job,));tid=cur.fetchone()['turn_id']
            values=[(identity,cid,tid,identity) for identity in [db.ident() for _ in range(205)]]
            cur.executemany("INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,state,content,workspace_version,expires_at) "
                            "VALUES(%s,%s,%s,%s,'answered',JSON_OBJECT('options',JSON_ARRAY()),REPEAT('0',64),NOW(6))",values)
        actual_tx=db.tx;actual_digest=guard.digest;depth=0;digested=0
        @contextmanager
        def observed_tx():
            nonlocal depth
            with actual_tx() as cur:
                depth+=1
                try:yield cur
                finally:depth-=1
        def observe_digest(*args,**kwargs):
            nonlocal digested
            self.assertEqual(depth,0);digested+=1
            return actual_digest(*args,**kwargs)
        with maintenance.offline(test_database=True),patch.object(db,'tx',observed_tx),patch.object(guard,'digest',observe_digest):
            result=migration.apply()
        self.assertTrue(result['preservation']['original_columns_verified'])
        self.assertEqual(result['active_cards_expired'],1)
        self.assertGreaterEqual(digested,207*3)

    @research_evidence({'migration.apply': 1})
    def test_wrong_usage_decrement_is_rejected_before_ready(self):
        cid,_,_,pending=self.history();self.usage_fixture(cid,pending);original=migration.project_history
        def corrupt():
            result=original()
            with db.tx() as cur:cur.execute('UPDATE material_version_usage SET active_count=0 WHERE item_id=900001 AND item_version=1')
            return result
        with maintenance.offline(test_database=True),patch.object(migration,'project_history',corrupt):
            with self.assertRaisesRegex(RuntimeError,'preservation failed'):migration.apply()

    @research_evidence({'migration.apply': 1})
    def test_zero_release_usage_mtime_cannot_change(self):
        cid,_,_,pending=self.history();self.usage_fixture(cid,pending);original=migration.project_history
        def corrupt():
            result=original()
            with db.tx() as cur:cur.execute("UPDATE material_version_usage SET mtime='2000-01-01' WHERE item_id=900002 AND item_version=1")
            return result
        with maintenance.offline(test_database=True),patch.object(migration,'project_history',corrupt):
            with self.assertRaisesRegex(RuntimeError,'preservation failed'):migration.apply()

    @research_evidence({'migration.apply': 1})
    def test_unrelated_reference_release_is_rejected(self):
        cid,_,_,pending=self.history();self.usage_fixture(cid,pending);original=migration.project_history
        def corrupt():
            result=original()
            with db.tx() as cur:cur.execute("UPDATE material_task_refs SET active=0,released_at=NOW(6) WHERE task_id<>%s",(pending,))
            return result
        with maintenance.offline(test_database=True),patch.object(migration,'project_history',corrupt):
            with self.assertRaisesRegex(RuntimeError,'preservation failed'):migration.apply()

    @research_evidence({'migration.apply': 1})
    def test_verification_index_capacity_exhaustion_never_marks_ready(self):
        self.history()
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            with patch.object(guard,'MAX_PAGES',1),self.assertRaisesRegex(RuntimeError,'verification storage failed'):
                migration.apply()
            after=maintenance.data_fingerprints(columns={t:r['columns'] for t,r in before.items()},order_by={t:r['order'] for t,r in before.items()})
            for table in before:
                if table!='database_maintenance':self.assertEqual(before[table],after[table])

    @research_evidence({'migration.apply': 1})
    def test_verification_disk_failure_never_marks_ready(self):
        self.history()
        with maintenance.offline(test_database=True):
            with patch.object(guard.os,'open',side_effect=OSError('owned verification disk failure')):
                with self.assertRaisesRegex(RuntimeError,'verification storage failed'):migration.apply()
            with db.tx() as cur:
                cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s',(migration.PROTOCOL,));self.assertIsNone(cur.fetchone())

    @research_evidence({'process.run': 1, 'migration.apply': 1})
    def test_interrupted_projection_keeps_backup_and_restarts_without_ready(self):
        self.history();original=migration.project_history
        with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='research-interrupt-') as folder:
            backup=Path(folder)/'backup'
            with maintenance.offline(test_database=True):snapshot=maintenance.snapshot(backup)
            code="""import os
from pathlib import Path
from shared import maintenance
from scripts import migrate_research_selection as migration, research_migration_guard as guard
guard.DATA=Path(os.environ['OWNED_VERIFICATION_DATA'])
original=migration.project_history
def crash():
    original()
    os._exit(73)
migration.project_history=crash
with maintenance.offline(test_database=True):migration.apply()
"""
            env={**os.environ,'OWNED_VERIFICATION_DATA':str(Path(folder)/'child-verification')}
            result=subprocess.run([sys.executable,'-c',code],env=env,capture_output=True,timeout=30)
            if result.stdout:print(result.stdout.decode('utf-8','replace'))
            if result.stderr:print(result.stderr.decode('utf-8','replace'),file=sys.stderr)
            self.assertEqual(result.returncode,73)
            with maintenance.offline(test_database=True):
                with db.tx() as cur:
                    cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s',(migration.PROTOCOL,));self.assertIsNone(cur.fetchone())
                self.assertTrue(backup.exists());self.assertTrue(snapshot['file_sha256'])
                result=migration.apply();self.assertTrue(result['preservation']['original_columns_verified'])


if __name__=='__main__':unittest.main(verbosity=2)
