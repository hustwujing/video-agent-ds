"""Isolated MySQL fault/concurrency tests. Never calls a model or creates a cloud sandbox."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import secrets
from threading import Barrier
import time
import unittest
from unittest.mock import patch

import pymysql
from shared import accounts,admission,db,maintenance,material_cache,materials

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'edit-worker'))
sys.path.insert(0,str(ROOT/'dsh-worker'))
sys.path.insert(0,str(ROOT/'experiments/video-agent'))
import aliyun
from scripts import migrate_director_projection,migrate_remaining_risks,migrate_materials_v2,backfill_conversation_material_refs,storage_inventory


class RemainingRisks(unittest.TestCase):
    def setUp(self):
        self.previous=dict(os.environ)
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
            user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        self.names=[];self.name=self.create_database()
        os.environ.update(XIAOBAI_DB_NAME=self.name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                          XIAOBAI_LIBRARY_SYNC_ENABLED='0',XIAOBAI_REDIS_URL='')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for sql in (ROOT/file).read_text().split(';'):
                    if sql.strip():cur.execute(sql)

    def create_database(self):
        name='xiaobai_claim_check_remaining_'+db.ident()[:10]
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.names.append(name);return name

    def tearDown(self):
        for name in self.names:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+name+'`')
        self.admin.close();os.environ.clear();os.environ.update(self.previous)

    def conversation(self):
        uid,cid,tid,lease=[db.ident() for _ in range(4)]
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'test-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,lease,lease_until) VALUES(%s,%s,'test',%s,'{}',%s,NOW(6)+INTERVAL 1 HOUR)",(cid,uid,cid,lease))
        return uid,cid,tid,lease

    def turn(self,uid,cid,tid,source='user'):
        with db.tx() as cur:cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload) VALUES(%s,%s,%s,%s,%s,'{}')",(tid,cid,uid,tid,source))

    def counts(self,category='dialogue'):
        with db.tx() as cur:
            cur.execute('SELECT owner_id,active_count FROM queue_admission_usage WHERE category=%s',(category,))
            return {r['owner_id']:r['active_count'] for r in cur.fetchall()}

    def test_every_application_table_has_surrogate_primary_and_audit_fields(self):
        with db.tx() as cur:
            cur.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'");tables=[next(iter(row.values())) for row in cur.fetchall()]
            for table in tables:
                cur.execute('SHOW COLUMNS FROM `'+table+'`');columns={row['Field']:row for row in cur.fetchall()}
                cur.execute("SHOW INDEX FROM `"+table+"` WHERE Key_name='PRIMARY'");primary=sorted(cur.fetchall(),key=lambda row:row['Seq_in_index'])
                self.assertEqual(len(primary),1,table)
                key=primary[0]['Column_name'];self.assertIn('auto_increment',columns[key]['Extra'],table)
                self.assertTrue({'is_deleted','ctime','mtime'}<=set(columns),table)

    def downgrade_core_schema(self,cur):
        for table in ('turns','media_jobs'):
            for event in ('insert','update','delete'):cur.execute('DROP TRIGGER queue_usage_'+table+'_'+event)
        for table,spec in migrate_remaining_risks.CORE_TABLES.items():
            legacy_pk,target_pk,unique_name,business_key,_=spec
            business=','.join('`'+field+'`' for field in business_key)
            if target_pk=='sequence_id':
                cur.execute('ALTER TABLE `turns` DROP PRIMARY KEY,DROP INDEX `'+unique_name+'`,DROP COLUMN is_deleted,DROP COLUMN ctime,DROP COLUMN mtime,ADD PRIMARY KEY(`id`),ADD UNIQUE KEY `sequence_id`(`sequence_id`)')
            else:
                extra=',DROP INDEX `idx_account_active`' if table=='accounts' else ''
                cur.execute('ALTER TABLE `'+table+'` DROP PRIMARY KEY,DROP INDEX `'+unique_name+'`'+extra+',DROP COLUMN pk_id,DROP COLUMN is_deleted,DROP COLUMN ctime,DROP COLUMN mtime,ADD PRIMARY KEY('+business+')')

    def test_counter_lifecycle_owner_change_internal_and_rollback(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        self.assertEqual(self.counts(),{'':1,uid:1})
        with db.tx() as cur:cur.execute("UPDATE turns SET status='running' WHERE id=%s",(tid,))
        self.assertEqual(self.counts()[''],1)
        with self.assertRaises(RuntimeError):
            with db.tx() as cur:
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(tid,));raise RuntimeError('rollback')
        self.assertEqual(self.counts()[''],1)
        other=db.ident()
        with db.tx() as cur:cur.execute('UPDATE turns SET owner_id=%s WHERE id=%s',(other,tid))
        self.assertEqual(self.counts(),{'':1,uid:0,other:1})
        with db.tx() as cur:cur.execute("UPDATE turns SET source='media' WHERE id=%s",(tid,))
        self.assertEqual(self.counts()[''],0)
        with db.tx() as cur:cur.execute('DELETE FROM turns WHERE id=%s',(tid,))
        self.assertEqual(self.counts()[''],0)

    def test_media_counter_category_change_and_delete(self):
        uid,cid,tid,_=self.conversation();jid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at) VALUES(%s,%s,%s,%s,'','agent_edit',%s,'{}',NOW(6))",(jid,cid,uid,tid,jid))
        self.assertEqual(self.counts('editing')[''],1)
        with db.tx() as cur:cur.execute("UPDATE media_jobs SET kind='run_generation' WHERE id=%s",(jid,))
        self.assertEqual(self.counts('editing')[''],0);self.assertEqual(self.counts('generation')[''],1)
        with db.tx() as cur:cur.execute('DELETE FROM media_jobs WHERE id=%s',(jid,))
        self.assertEqual(self.counts('generation')[''],0)

    def test_sixteen_admissions_obey_global_three(self):
        owners=[self.conversation() for _ in range(16)];barrier=Barrier(16)
        def submit(row):
            uid,cid,_,_=row;barrier.wait(timeout=15)
            try:
                with db.tx() as cur:return db.enqueue(cur,cid,'user:concurrent','user',{'text':'test'})
            except admission.Overloaded:return None
        with patch.dict(os.environ,{'XIAOBAI_QUEUE_DIALOGUE_LIMIT':'3','XIAOBAI_QUEUE_OWNER_LIMIT':'100'}),ThreadPoolExecutor(max_workers=16) as pool:
            accepted=list(pool.map(submit,owners))
        self.assertEqual(sum(x is not None for x in accepted),3);self.assertEqual(self.counts()[''],3)

    def test_maintenance_refuses_live_connections_and_blocks_new_process(self):
        connection=db.connect()
        try:
            with self.assertRaisesRegex(RuntimeError,'connection still active'):
                with maintenance.offline(test_database=True):pass
        finally:connection.close()
        with maintenance.offline(test_database=True):
            result=subprocess.run([sys.executable,'-c','from shared import db; db.connect()'],cwd=ROOT,capture_output=True,text=True,timeout=10)
            self.assertNotEqual(result.returncode,0);self.assertIn('offline maintenance',result.stderr)
            with tempfile.TemporaryDirectory() as other_host:
                env={**os.environ,'XIAOBAI_DATA':other_host}
                remote=subprocess.run([sys.executable,'-c','from shared import db; db.connect()'],cwd=ROOT,env=env,capture_output=True,text=True,timeout=10)
                self.assertNotEqual(remote.returncode,0);self.assertIn('cluster maintenance',remote.stderr)
        with db.tx() as cur:cur.execute('SELECT 1')

    def test_backup_restore_preserves_rows_json_binary_and_triggers(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET created_at='2020-01-02 03:04:05.123456' WHERE id=%s",(cid,))
            cur.execute('CREATE TABLE backup_probe(id INT PRIMARY KEY,payload JSON,blob_value BLOB,ctime DATETIME(6))')
            cur.execute('INSERT INTO backup_probe(id,payload,blob_value,ctime) VALUES(1,%s,%s,NOW(6))',(db.encode({'text':"中文 ' \\ \n",'nested':[None,True]}),b'\x00\xff\n\x27'))
            cur.execute('SELECT * FROM backup_probe');expected=cur.fetchone()
        with tempfile.TemporaryDirectory() as folder:
            backup=Path(folder)/'backup'
            with maintenance.offline(test_database=True):manifest=maintenance.snapshot(backup);before=maintenance.data_fingerprints()
            target=self.create_database();os.environ['XIAOBAI_DB_NAME']=target
            with maintenance.offline(test_database=True):
                maintenance.restore_into_empty(backup)
                self.assertEqual(maintenance.data_fingerprints(),before)
            with db.tx() as cur:
                cur.execute('SELECT * FROM backup_probe');self.assertEqual(cur.fetchone(),expected)
                cur.execute('SHOW TRIGGERS');self.assertEqual(len(cur.fetchall()),6)
                cur.execute("UPDATE turns SET status='cancelled' WHERE id=%s",(tid,))
            self.assertEqual(self.counts()[''],0)
            with maintenance.offline(test_database=True):
                with self.assertRaisesRegex(RuntimeError,'empty'):maintenance.restore_into_empty(backup)
            self.assertEqual(manifest['counts']['backup_probe'],1)

    def test_projection_rebuild_tombstone_partial_repeat_and_rollback(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        uid2,cid2,tid2,_=self.conversation();self.turn(uid2,cid2,tid2)
        with db.tx() as cur:
            cur.execute("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,is_deleted) VALUES(%s,%s,%s,1,1)",(cid,uid,tid))
        with maintenance.offline(test_database=True):
            migrate_director_projection.rebuild();migrate_director_projection.rebuild()
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM director_conversation_queue WHERE is_deleted=0');self.assertEqual(cur.fetchone()['n'],2)
            cur.execute('SELECT SUM(ready_count) AS n FROM director_owner_queue WHERE is_deleted=0');self.assertEqual(cur.fetchone()['n'],2)
            cur.execute('SELECT id,status FROM turns ORDER BY id');before=cur.fetchall()
            cur.execute('UPDATE turns SET owner_id=%s WHERE id=%s',(db.ident(),tid2))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'authority'):migrate_director_projection.rebuild()
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM director_conversation_queue WHERE is_deleted=0');self.assertEqual(cur.fetchone()['n'],2)
            cur.execute('SELECT id,status FROM turns ORDER BY id');self.assertEqual(cur.fetchall(),before)

    def test_cache_reservation_limits_and_abandoned_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/'process';root.mkdir()
            with patch.object(material_cache,'cache_root',return_value=root),patch('shared.storage_budget.require_space'),patch.dict(os.environ,{'XIAOBAI_LIBRARY_CACHE_MAX_BYTES':str(1024**2),'XIAOBAI_LIBRARY_TOTAL_CACHE_MAX_BYTES':str(1024**2)}):
                with material_cache.reserve_space(700000):
                    with self.assertRaises(materials.MaterialError):
                        with material_cache.reserve_space(700000):pass
                with material_cache.reserve_space(700000):pass
                script='from shared import material_cache; material_cache.reserve_space(700000).__enter__(); import os; os._exit(0)'
                # A real retained context keeps its flock until abrupt exit.
                script='from shared import material_cache; import os; held=material_cache.reserve_space(700000); held.__enter__(); os._exit(0)'
                with patch.dict(os.environ,{'XIAOBAI_LIBRARY_CACHE_ROOT':folder}):
                    subprocess.run([sys.executable,'-c',script],cwd=ROOT,check=True,timeout=10)
                with material_cache.reserve_space(700000):pass

    def test_expired_login_cleanup_bounded_and_explicit_insert_columns(self):
        with db.tx() as cur:
            cur.execute('ALTER TABLE accounts ADD COLUMN future_optional INT NULL')
            cur.execute('ALTER TABLE login_sessions ADD COLUMN future_optional INT NULL')
            cur.executemany("INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES(%s,'unused',NOW(6)-INTERVAL 1 DAY)",[(f'{i:064x}',) for i in range(501)])
        accounts.create('explicit-columns','long-enough-password',session_token='new-live-session')
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM login_sessions');self.assertEqual(cur.fetchone()['n'],502)
        self.assertEqual(accounts.cleanup_sessions(),500);self.assertEqual(accounts.cleanup_sessions(),1)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM login_sessions');self.assertEqual(cur.fetchone()['n'],1)

    def test_inventory_nested_refs_and_storage_namespaces(self):
        sha='a'*64;preview='b'*64
        refs=storage_inventory.reference_keys({'sha256':sha,'preview':{'sha256':preview,'storage':'bos','prefix':'test'}})
        self.assertEqual(refs,{('default',f'sha256/aa/{sha}'),('bos',f'test/objects/bb/{preview[2:]}')})
        refs=storage_inventory.reference_keys([{'sha256':sha},{'sha256':sha,'storage':'bos','prefix':'test'}])
        self.assertEqual(len(refs),2)

    def test_late_sandbox_create_and_cleanup_stay_in_original_attempt(self):
        uid,cid,tid,_=self.conversation();jid,lease=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,allocation_deadline,lease,lease_until) VALUES(%s,%s,%s,%s,'','agent_edit',%s,'{}','running','allocating',%s,%s,NOW(6)+INTERVAL 1 HOUR)",(jid,cid,uid,tid,jid,int(time.time())+120,lease))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(jid,));job=cur.fetchone()
        seen={};new_token=db.ident()
        def late_create(**kwargs):
            seen['old_token']=kwargs['metadata']['allocation_token']
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET sandbox_retries=1,lease=%s,sandbox_id=%s WHERE id=%s',(db.ident(),'new-sandbox',jid))
                cur.execute("INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,sandbox_id,expires_at) VALUES(%s,1,%s,'new-sandbox',%s)",(jid,new_token,int(time.time())+600))
            return type('SandboxReceipt',(),{'sandbox_id':'old-sandbox'})()
        with patch.object(aliyun.Sandbox,'create',side_effect=late_create):
            with self.assertRaises(db.LeaseLost):aliyun.create_sandbox(job,template='test',timeout=600)
        def list_old(**kwargs):
            query=kwargs['query'];metadata=query.metadata
            self.assertEqual(metadata['allocation_token'],seen['old_token']);self.assertNotEqual(metadata['allocation_token'],new_token)
            return type('Pager',(),{'has_next':False})()
        with patch.object(aliyun,'_configuration',return_value=('test',{})),patch.object(aliyun.Sandbox,'list',side_effect=list_old),patch.object(aliyun.Sandbox,'kill') as kill:
            self.assertTrue(aliyun.retire(job))
            self.assertEqual([c.args[0] for c in kill.call_args_list],['old-sandbox'])
        with db.tx() as cur:
            cur.execute('SELECT sandbox_id,state FROM sandbox_allocation_attempts WHERE job_id=%s AND attempt_no=1',(jid,));self.assertEqual(cur.fetchone(),{'sandbox_id':'new-sandbox','state':'active'})

    def test_unknown_allocation_keeps_capacity_until_confirmed_expired(self):
        from shared import media
        uid,cid,tid,_=self.conversation();old_id,jid=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at) VALUES(%s,%s,%s,%s,'','edit_script',%s,'{}',NOW(6))",(jid,cid,uid,tid,jid))
            cur.execute("INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,state,expires_at) VALUES(%s,0,%s,'retiring',%s)",(old_id,db.ident(),int(time.time())+600))
        job={'id':old_id,'sandbox_retries':0,'sandbox_id':None,'allocation_deadline':int(time.time())-1}
        with patch.dict(os.environ,{'XIAOBAI_SANDBOX_CAPACITY':'1'}),patch.object(aliyun,'_configuration',return_value=('test',{})),patch.object(aliyun.Sandbox,'list',return_value=type('Pager',(),{'has_next':False})()):
            self.assertFalse(aliyun.retire(job));self.assertIsNone(media.claim('editing',admission=True))
            with db.tx() as cur:cur.execute('UPDATE sandbox_allocation_attempts SET expires_at=UNIX_TIMESTAMP()-1 WHERE job_id=%s',(old_id,))
            self.assertTrue(aliyun.retire(job));self.assertEqual(media.claim('editing',admission=True)['id'],jid)

    def test_final_migration_preserves_authority_and_is_repeatable(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        provider_job,request_key=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("CREATE TABLE material_examples_archive_v1(kind VARCHAR(24) PRIMARY KEY,title VARCHAR(120) NOT NULL,updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6))")
            cur.execute("INSERT INTO material_examples_archive_v1(kind,title,updated_at) VALUES('character','legacy','2019-02-03 04:05:06.123456')")
            cur.execute("CREATE TABLE runtime_calls(token_hash CHAR(64) PRIMARY KEY,conversation_id CHAR(32) NOT NULL,turn_id CHAR(32) NOT NULL,lease CHAR(32) NOT NULL)")
            cur.execute("INSERT INTO runtime_calls(token_hash,conversation_id,turn_id,lease) VALUES(%s,%s,%s,%s)",('a'*64,cid,tid,'b'*32))
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state,updated_at,created_at) VALUES(%s,%s,'image','historical','completed','2020-02-03 04:05:06.123456','2020-01-02 03:04:05.654321')",(provider_job,request_key))
            cur.execute('SELECT created_at,updated_at FROM provider_attempts WHERE job_id=%s AND request_key=%s',(provider_job,request_key));provider_times=cur.fetchone()
            cur.execute('SELECT id,conversation_id,owner_id,dedupe_key,source,payload,sequence_id,status,native_message_id,trace_id,cancel_requested,created_at FROM turns');before=cur.fetchall()
            # Reconstruct the deployed previous schema, including its absence
            # of final indexes, generated category and admission triggers.
            self.downgrade_core_schema(cur)
            cur.execute('DROP TABLE queue_admission_usage')
            cur.execute('DROP TABLE sandbox_allocation_attempts')
            cur.execute('ALTER TABLE media_jobs DROP INDEX ix_media_admission_age,DROP INDEX ix_media_finished,DROP COLUMN admission_category')
            cur.execute('ALTER TABLE assets DROP INDEX ix_asset_conversation_id')
            cur.execute('ALTER TABLE material_release_changes DROP INDEX idx_material_change_snapshot')
        with self.assertRaisesRegex(RuntimeError,'Offline'):migrate_remaining_risks.apply()
        with maintenance.offline(test_database=True):migrate_remaining_risks.apply();migrate_remaining_risks.apply()
        self.assertEqual(self.counts()[''],1)
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,owner_id,dedupe_key,source,payload,sequence_id,status,native_message_id,trace_id,cancel_requested,created_at FROM turns');self.assertEqual(cur.fetchall(),before)
            cur.execute('SELECT created_at,updated_at,ctime,mtime FROM provider_attempts WHERE job_id=%s AND request_key=%s',(provider_job,request_key));preserved=cur.fetchone()
            self.assertEqual(preserved['created_at'],provider_times['created_at']);self.assertEqual(preserved['updated_at'],provider_times['updated_at'])
            self.assertEqual(preserved['ctime'],provider_times['created_at']);self.assertEqual(preserved['mtime'],provider_times['updated_at'])
            for table,spec in migrate_remaining_risks.CORE_TABLES.items():migrate_remaining_risks.verify_core_table(cur,table,spec)
            cur.execute("SELECT kind,title,updated_at,ctime,mtime,is_deleted FROM material_examples_archive_v1 WHERE kind='character'");archive=cur.fetchone()
            self.assertEqual(archive['title'],'legacy');self.assertEqual(archive['updated_at'],archive['ctime']);self.assertEqual(archive['updated_at'],archive['mtime']);self.assertEqual(archive['is_deleted'],0)
            for table,(legacy_pk,unique_name,business_key,_,_,_) in migrate_remaining_risks.LEGACY_EXTRA_TABLES.items():
                cur.execute('SHOW TABLES LIKE %s',(table,))
                if cur.fetchone():migrate_remaining_risks.verify_core_table(cur,table,(legacy_pk,'pk_id',unique_name,business_key,None))

    def test_schema_preflight_rejects_wrong_generated_index_trigger_and_partial_core(self):
        cases=[]
        with db.tx() as cur:
            cur.execute('ALTER TABLE media_jobs DROP INDEX ix_media_admission_age,ADD UNIQUE KEY ix_media_admission_age(admission_category,status,created_at)')
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'index differs'):migrate_remaining_risks.apply()
        cases.append('index')
        with db.tx() as cur:
            cur.execute('ALTER TABLE media_jobs DROP INDEX ix_media_admission_age,ADD KEY ix_media_admission_age(admission_category,status,created_at)')
            cur.execute("ALTER TABLE media_jobs MODIFY COLUMN admission_category VARCHAR(16) GENERATED ALWAYS AS ('editing') STORED")
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'generated admission'):migrate_remaining_risks.apply()
        cases.append('generated')
        with db.tx() as cur:
            cur.execute("ALTER TABLE media_jobs MODIFY COLUMN admission_category VARCHAR(16) GENERATED ALWAYS AS (CASE WHEN kind='run_generation' THEN 'generation' ELSE 'editing' END) STORED")
            cur.execute('DROP TRIGGER queue_usage_turns_insert')
            cur.execute("CREATE TRIGGER queue_usage_turns_insert AFTER INSERT ON turns FOR EACH ROW INSERT INTO media_admission(resource) VALUES('wrong')")
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'trigger differs'):migrate_remaining_risks.apply()
        cases.append('trigger')
        with db.tx() as cur:
            cur.execute('DROP TRIGGER queue_usage_turns_insert')
            statement=next(sql for sql in (ROOT/'shared/schema.sql').read_text().split(';') if sql.strip().startswith('CREATE TRIGGER IF NOT EXISTS queue_usage_turns_insert'))
            cur.execute(statement)
            cur.execute('ALTER TABLE accounts DROP COLUMN mtime')
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'Unexpected legacy primary key|Partially migrated|not in final shape'):migrate_remaining_risks.apply()
        cases.append('partial-core')
        self.assertEqual(cases,['index','generated','trigger','partial-core'])

    def test_schema_preflight_rejects_partial_auxiliary_table(self):
        with db.tx() as cur:cur.execute('ALTER TABLE queue_admission_usage DROP COLUMN mtime')
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'table differs'):migrate_remaining_risks.apply()

    def test_schema_preflight_rejects_partial_legacy_archive(self):
        with db.tx() as cur:cur.execute("CREATE TABLE runtime_calls(pk_id BIGINT PRIMARY KEY,token_hash CHAR(64) NOT NULL UNIQUE,conversation_id CHAR(32) NOT NULL,turn_id CHAR(32) NOT NULL,lease CHAR(32) NOT NULL)")
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'legacy primary key|Partially migrated'):migrate_remaining_risks.apply()

    def test_binlog_trigger_privilege_checked_before_ddl(self):
        with db.tx() as cur:
            cur.execute('SELECT @@GLOBAL.log_bin AS enabled,@@GLOBAL.log_bin_trust_function_creators AS trusted')
            settings=cur.fetchone()
        if not settings['enabled'] or settings['trusted']:self.skipTest('Server does not restrict binary-logged trigger creation')
        user='risk_check_'+db.ident()[:12];password=secrets.token_urlsafe(32);created=False
        try:
            with self.admin.cursor() as cur:
                cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s",(user,password));created=True
                cur.execute('GRANT ALL PRIVILEGES ON `'+self.name+"`.* TO %s@'%%'",(user,))
            with maintenance.offline(test_database=True),patch.dict(os.environ,{'XIAOBAI_DB_USER':user,'XIAOBAI_DB_PASSWORD':password}):
                with self.assertRaisesRegex(RuntimeError,'privileged migration account'):migrate_remaining_risks.apply()
            with db.tx() as cur:
                cur.execute('SHOW TRIGGERS');self.assertEqual(len(cur.fetchall()),6)
        finally:
            if created:
                with self.admin.cursor() as cur:cur.execute("DROP USER %s@'%%'",(user,))

    def test_full_offline_entrypoint_verifies_business_rows_after_partial_ddl(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(tid,))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s',(cid,))
            self.downgrade_core_schema(cur)
        with tempfile.TemporaryDirectory() as folder:
            backup=Path(folder)/'backup'
            with maintenance.offline(test_database=True),patch.object(sys,'argv',['migration','--backup-dir',str(backup)]):
                migrate_remaining_risks.main()
            verified=json.loads((backup/'migration-verified.json').read_text())
            self.assertTrue(verified['business_data_fingerprints_preserved'])
            self.assertTrue(verified['business_row_counts_preserved'])

    def test_background_counter_audit_fails_closed_until_offline_repair(self):
        uid,cid,tid,_=self.conversation();self.turn(uid,cid,tid)
        self.assertTrue(admission.audit())
        with db.tx() as cur:cur.execute("UPDATE queue_admission_usage SET active_count=99 WHERE owner_id='' AND category='dialogue'")
        self.assertFalse(admission.audit())
        with db.tx() as cur:
            with self.assertRaisesRegex(RuntimeError,'offline repair'):admission.check(cur,'dialogue',uid)
        with maintenance.offline(test_database=True):
            with db.tx() as cur:migrate_remaining_risks.reconcile_admission(cur)
        self.assertTrue(admission.audit())

    def test_backfill_refuses_changed_workspace_and_rolls_back(self):
        uid,cid,_,_=self.conversation();key=db.ident();state_path='runs/test-run/run_state.json'
        descriptor={'kind':'character','slug':'char_backfill','entity_id':'char_backfill','title':'X','description':'test','tags':[],
                    'readiness':'ready','metadata':{'pack_id':'char_backfill','canonical_name':'X','entry_type':'单角色','retrieval':{}},
                    'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
        materials.publish_item(descriptor,uid)
        with db.tx() as cur:cur.execute('UPDATE conversations SET active_run=%s,library_revision=1,workspace=%s WHERE id=%s',('test-run',db.encode({state_path:{'sha256':'0'*64,'size':1}}),cid))
        def get(ref,target):
            target.write_text(json.dumps({'character_id':'char_backfill'}))
            with db.tx() as cur:cur.execute("UPDATE conversations SET workspace='{}' WHERE id=%s",(cid,))
        with maintenance.offline(test_database=True),patch.object(backfill_conversation_material_refs,'ObjectStore') as store:
            store.return_value.get.side_effect=get
            with self.assertRaisesRegex(RuntimeError,'changed after backfill'):backfill_conversation_material_refs.backfill(True)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM conversation_material_refs');self.assertEqual(cur.fetchone()['n'],0)
            cur.execute('SELECT SUM(retained_count) AS n FROM material_version_usage');self.assertEqual(cur.fetchone()['n'],0)

    def test_tool_asset_pages_have_no_gaps_or_duplicates(self):
        from tools import Tools
        uid,cid,tid,lease=self.conversation();self.turn(uid,cid,tid)
        ids=sorted(db.ident() for _ in range(205))
        with db.tx() as cur:
            cur.executemany("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,'image/png','{}')",[(i,cid,i+'.png') for i in ids])
        with tempfile.TemporaryDirectory() as folder:
            tool=Tools({'id':cid,'lease':lease},{'id':tid},Path(folder));got=[];after=''
            while True:
                page=tool.call('asset_list',{'limit':100,'after':after});got.extend(row['id'] for row in page['assets'])
                if page['next_cursor'] is None:break
                after=page['next_cursor']
            self.assertEqual(got,ids)

    def test_upload_remote_check_holds_no_rows_and_rechecks_ticket(self):
        from api.main import complete_asset_upload
        from fastapi import HTTPException
        uid,cid,_,_=self.conversation();aid=db.ident()
        ref={'storage':'bos','prefix':'test','object_id':aid,'size':1}
        with db.tx() as cur:cur.execute("INSERT INTO asset_uploads(id,conversation_id,name,media_type,object_ref,expires_at) VALUES(%s,%s,'old.png','image/png',%s,NOW(6)+INTERVAL 1 HOUR)",(aid,cid,db.encode(ref)))
        def verify(*args):
            with db.tx() as other:
                other.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE NOWAIT',(cid,))
                other.execute('SELECT id FROM asset_uploads WHERE id=%s FOR UPDATE NOWAIT',(aid,))
                other.execute("UPDATE asset_uploads SET name='changed.png' WHERE id=%s",(aid,))
            return {**ref,'etag':'test'}
        with patch('api.main.ObjectStore') as store:
            store.return_value.verify_upload.side_effect=verify
            with self.assertRaises(HTTPException) as caught:complete_asset_upload(cid,aid,uid)
        self.assertEqual(caught.exception.status_code,409)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM assets WHERE id=%s',(aid,));self.assertEqual(cur.fetchone()['n'],0)

    def test_material_history_returns_exact_versions_without_all_history(self):
        uid,_,_,_=self.conversation()
        descriptor={'kind':'character','slug':'char_history','entity_id':'char_history','title':'X','description':'test','tags':[],
                    'readiness':'ready','metadata':{'pack_id':'char_history','canonical_name':'X','entry_type':'单角色','retrieval':{}},
                    'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
        materials.publish_item(descriptor,uid)
        materials.publish_item({**descriptor,'title':'Y'},uid)
        self.assertEqual(materials.snapshot(1)[1][0]['title'],'X')
        self.assertEqual(materials.snapshot(2)[1][0]['title'],'Y')
        self.assertEqual(materials.snapshot(0)[1],[])

    def test_v1_migration_rollback_retains_source_and_rerun_completes(self):
        uid,_,_,_=self.conversation();key=db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL')
            cur.execute('DROP TABLE material_items')
            cur.execute('CREATE TABLE material_items(id CHAR(32) PRIMARY KEY,kind VARCHAR(16),slug VARCHAR(100),entity_id VARCHAR(100),title VARCHAR(200),description TEXT,tags JSON,readiness VARCHAR(32),metadata JSON,package_ref JSON,preview_ref JSON,file_index JSON,file_count INT,size_bytes BIGINT,owner_id CHAR(32),revision BIGINT,deleted_at DATETIME(6),created_at DATETIME(6),updated_at DATETIME(6))')
            cur.execute("INSERT INTO material_items(id,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,owner_id,revision,created_at,updated_at) VALUES(%s,'character','char_legacy','char_legacy','legacy','test','[]','ready',%s,%s,'[]',0,0,%s,1,NOW(6),NOW(6))",
                        (key,db.encode({'pack_id':'char_legacy','canonical_name':'legacy','entry_type':'单角色','retrieval':{}}),db.encode({'sha256':'0'*64,'size':1}),uid))
            cur.execute('CREATE TABLE material_state(id INT PRIMARY KEY,revision BIGINT)')
            cur.execute('INSERT INTO material_state(id,revision) VALUES(1,1)')
        with maintenance.offline(test_database=True):
            with patch.object(migrate_materials_v2,'verify',side_effect=RuntimeError('injected verification failure')):
                with self.assertRaisesRegex(RuntimeError,'injected'):migrate_materials_v2.migrate()
            with db.tx() as cur:
                cur.execute('SELECT id,title FROM material_items_archive_v1');self.assertEqual(cur.fetchall(),[{'id':key,'title':'legacy'}])
                cur.execute('SELECT COUNT(*) AS n FROM material_item_versions');self.assertEqual(cur.fetchone()['n'],0)
            migrate_materials_v2.migrate();migrate_materials_v2.migrate()
        with db.tx() as cur:
            cur.execute('SELECT item_key,title FROM material_items');self.assertEqual(cur.fetchall(),[{'item_key':key,'title':'legacy'}])
            cur.execute('SELECT COUNT(*) AS n FROM material_items_archive_v1');self.assertEqual(cur.fetchone()['n'],1)

    @unittest.skipUnless(os.getenv('XIAOBAI_RUN_MILVUS_TEST')=='1','Enable explicit isolated Milvus collections')
    def test_actual_milvus_late_old_write_cannot_touch_published_collection(self):
        from shared import material_indexer,material_search
        uid,_,_,_=self.conversation()
        descriptor={'kind':'character','slug':'char_epoch','entity_id':'char_epoch','title':'X','description':'test','tags':[],
                    'readiness':'ready','metadata':{'pack_id':'char_epoch','canonical_name':'X','entry_type':'单角色','retrieval':{}},
                    'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
        materials.publish_item(descriptor,uid)
        old=material_indexer.Indexer();new=material_indexer.Indexer();created=[];injected=False
        insert=material_search.insert;create=material_search.create_collection;late=[]
        def created_collection(name):created.append(name);return create(name)
        def delayed_insert(name,documents):
            nonlocal injected
            if not injected:
                injected=True;late.append((name,documents))
                materials.publish_item({**descriptor,'title':'Y','metadata':{**descriptor['metadata'],'canonical_name':'Y'}},uid)
                with db.tx() as cur:cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
                self.assertTrue(new.acquire());new.full_rebuild()
            return insert(name,documents)
        with patch.dict(os.environ,{'XIAOBAI_MILVUS_ALIAS':'audit_'+db.ident()}):
            try:
                self.assertTrue(old.acquire())
                with patch.object(material_search,'create_collection',side_effect=created_collection),patch.object(material_search,'insert',side_effect=delayed_insert):
                    with self.assertRaises(material_indexer.LeaseLost):old.full_rebuild()
                state=new.index_state();self.assertEqual(state['applied_revision'],2)
                self.assertNotEqual(late[0][0],state['active_collection'])
                before=material_search.collection_checksum(state['active_collection'])
                insert(*late[0])
                self.assertEqual(material_search.collection_checksum(state['active_collection']),before)
                self.assertEqual(before,(state['document_count'],state['checksum']))
                self.assertEqual(len(created),2)
            finally:
                try:material_search.client().drop_alias(alias=material_search.alias_name(),timeout=5)
                except Exception:pass
                for name in created:
                    if material_search.has_collection(name):material_search.drop_collection(name)
                old.close();new.close()


if __name__=='__main__':unittest.main(verbosity=2)
