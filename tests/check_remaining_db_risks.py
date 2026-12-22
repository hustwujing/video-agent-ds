"""Final-schema, migration and bounded-maintenance regressions on disposable MySQL databases."""

import os
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import pymysql

from shared import conversation_deletion,db,director_queue,maintenance,material_indexer,sse_limit,workspace_projection
from scripts import migrate_final_protocol


ROOT=Path(__file__).resolve().parents[1]


def execute_schema(cur,source):
    for statement in source.split(';'):
        if statement.strip():cur.execute(statement)


from final_protocol_evidence import FinalProtocolEvidence


class FinalProtocol(FinalProtocolEvidence,unittest.TestCase):
    def setUp(self):
        self.previous=dict(os.environ)
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                                   user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        self.names=[];self.name=self.create_database();self.use(self.name);self.load_final()

    def tearDown(self):
        for name in self.names:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE IF EXISTS `'+name+'`')
        self.admin.close();os.environ.clear();os.environ.update(self.previous)

    def create_database(self):
        name='xiaobai_claim_check_final_'+db.ident()[:10]
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.names.append(name);return name

    def use(self,name):
        os.environ.update(XIAOBAI_DB_NAME=name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                          XIAOBAI_REDIS_URL='',XIAOBAI_LIBRARY_SYNC_ENABLED='1',XIAOBAI_SSE_QUOTA_SHARDS='1')

    def load_final(self):
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):execute_schema(cur,(ROOT/file).read_text())

    def load_deployed(self):
        # HEAD now contains the final schema. Recreate the pre-migration
        # fixture from declared additions; otherwise the test compares rebuilt
        # projections and newly backfilled metadata as if they were old data.
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                execute_schema(cur,(ROOT/file).read_text())
            # Remove later additive structures before backdating columns;
            # DROP COLUMN would otherwise leave a shortened future index.
            from shared.sql_bounds_schema import INDEXES
            for table,indexes in INDEXES.items():
                for name in indexes:cur.execute('ALTER TABLE '+table+' DROP INDEX '+name)
            cur.execute('ALTER TABLE conversation_events DROP COLUMN progress_item_hash')
            cur.execute('SHOW TRIGGERS')
            for row in cur.fetchall():
                if row['Trigger'].startswith('conversation_activity_'):
                    cur.execute('DROP TRIGGER `'+row['Trigger']+'`')
            for table in ('conversation_activity_state','conversation_workspace_files',
                          'director_owner_queue','director_conversation_queue','director_queue_usage',
                          'media_job_queue','media_owner_queue','media_owner_usage','media_queue_usage',
                          'media_resource_usage','sse_quota_usage'):
                cur.execute('DROP TABLE `'+table+'`')
            for table,definitions in migrate_final_protocol.ALTERATIONS.items():
                cur.execute('SHOW COLUMNS FROM `'+table+'`')
                present={row['Field'] for row in cur.fetchall()}
                for definition in definitions:
                    column=definition.split()[2]
                    if column in present:
                        cur.execute('ALTER TABLE `'+table+'` DROP COLUMN `'+column+'`')

    def fixture(self,*,workspace=None):
        uid,cid,tid=(db.ident() for _ in range(3))
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'final-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'final',%s,%s)",
                        (cid,uid,cid,db.encode(workspace or {})))
        return uid,cid,tid

    def test_every_application_table_has_surrogate_primary_and_audit_fields(self):
        count=self.observed('mysql.inspect_schema',self.inspect_schema)
        self.effect_check=("SELECT COUNT(*) n FROM information_schema.TABLES "
                           "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'",(),count)

    def inspect_schema(self):
        with db.tx() as cur:
            cur.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'");tables=[next(iter(row.values())) for row in cur.fetchall()]
            for table in tables:
                cur.execute('SHOW COLUMNS FROM `'+table+'`');columns={row['Field']:row for row in cur.fetchall()}
                cur.execute("SHOW INDEX FROM `"+table+"` WHERE Key_name='PRIMARY'");primary=cur.fetchall()
                self.assertEqual(len(primary),1,table);self.assertIn('auto_increment',columns[primary[0]['Column_name']]['Extra'],table)
                self.assertTrue({'is_deleted','ctime','mtime'}<=set(columns),table)
            cur.execute('SHOW TRIGGERS');self.assertEqual(len(cur.fetchall()),12)

        return len(tables)

    def test_final_migration_preserves_deployed_rows_and_rebuilds_projections(self):
        local=patch.dict(os.environ,{'XIAOBAI_BOS_BUCKET':''});local.start();self.addCleanup(local.stop)
        old=self.create_database();self.use(old);self.load_deployed()
        uid,cid,tid=(db.ident() for _ in range(3));approval,job,token=(db.ident() for _ in range(3))
        from shared.objects import ObjectStore
        from shared.settings import BUSINESS
        sys.path.insert(0,str(BUSINESS))
        SHOOTING_RULESET = "ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3"
        folder=tempfile.TemporaryDirectory(prefix='final-migration-',dir=ROOT/'.data');self.addCleanup(folder.cleanup)
        store=ObjectStore();store.local=Path(folder.name)/'objects'
        source=Path(folder.name)/'run_state.json'
        source.write_text(json.dumps({'schema_version':'video_agent.run_state/v2','shooting_ruleset':SHOOTING_RULESET,
            'run_id':'a','plan_version':1,'video_shots':[],'bound_characters':[],
            'script_doc':{'title':'Historical fixture','shots_outline':[]}}))
        workspace={'runs/a/run_state.json':store.put(source),'renders/a.mp4':{'sha256':'b'*64,'size':22}}
        queued_at=1700000000123
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'old-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'old',%s,%s)",(cid,uid,cid,db.encode(workspace)))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','queued')",(tid,cid,uid,tid))
            cur.execute("INSERT INTO conversation_events(conversation_id,seq,turn_id,kind,payload) VALUES(%s,1,%s,'turn.queued',%s)",
                        (cid,tid,db.encode({'root_turn_id':tid,'root_queued_at':queued_at})))
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,status,summary,scope) VALUES(%s,%s,'r','design','pending','ok','{}')",(approval,cid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,created_at) "
                        "VALUES(%s,%s,%s,%s,'r','video_read',%s,'{}','queued','queued',NOW(6))",(job,cid,uid,tid,job))
            cur.execute("INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,expires_at) VALUES(%s,'test:',%s,%s,NOW(6)+INTERVAL 1 HOUR)",(token,uid,cid))
        with maintenance.offline(test_database=True),patch('scripts.backfill_v4_scripts.ObjectStore',return_value=store):
            before=migrate_final_protocol.authority_fingerprints();before.pop('creative_plans',None)
            before.pop('generation_plans',None)  # New derived projection is backfilled below.
            for _ in range(2):
                self.observed('migrate_final_protocol.apply',migrate_final_protocol.apply)
            self.effect_check=('SELECT COUNT(*) n FROM media_job_queue WHERE job_id=%s AND is_deleted=0',(job,),1)
            after=migrate_final_protocol.authority_fingerprints(columns={table:row['columns'] for table,row in before.items()},
                                                               order_by={table:row['order'] for table,row in before.items()})
        changed={table:{'before':before[table],'after':after.get(table)} for table in before if after.get(table)!=before[table]}
        self.assertEqual(list(changed),[],changed)
        with db.tx() as cur:
            cur.execute('SELECT run_id,plan_version,targets FROM generation_plans WHERE conversation_id=%s LIMIT 2',(cid,))
            generated=cur.fetchall()
            self.assertEqual(len(generated),1)
            self.assertEqual((generated[0]['run_id'],generated[0]['plan_version']),('a',1))
            self.assertEqual(db.decode(generated[0]['targets'])['image'],{})
            cur.execute('SHOW TRIGGERS');self.assertEqual(len(cur.fetchall()),12)
            cur.execute('SELECT origin_turn_id,root_turn_id,root_queued_at FROM turns WHERE id=%s',(tid,))
            self.assertEqual(cur.fetchone(),{'origin_turn_id':None,'root_turn_id':tid,'root_queued_at':queued_at})
            cur.execute('SELECT dedupe_key FROM approvals WHERE id=%s',(approval,));self.assertEqual(len(cur.fetchone()['dedupe_key']),64)
            cur.execute('SELECT job_id,state,phase_class FROM media_job_queue WHERE job_id=%s AND is_deleted=0',(job,))
            self.assertEqual(cur.fetchone(),{'job_id':job,'state':'ready','phase_class':'admission'})
            cur.execute("SELECT admission_head_job_id,eligible_admission FROM media_owner_queue WHERE owner_id=%s AND category='editing' AND is_deleted=0",(uid,))
            self.assertEqual(cur.fetchone(),{'admission_head_job_id':job,'eligible_admission':1})
            cur.execute('SELECT COUNT(*) AS n FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,));self.assertEqual(cur.fetchone()['n'],2)
            cur.execute("SELECT active_count FROM sse_quota_usage WHERE namespace='test:' AND scope_type='owner' AND scope_key=%s AND is_deleted=0",(uid,));self.assertEqual(cur.fetchone()['active_count'],1)

    def test_backup_restore_preserves_final_schema_rows_and_triggers(self):
        uid,cid,tid=self.fixture(workspace={'a.txt':{'sha256':'c'*64,'size':3}})
        with db.tx() as cur:cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload) VALUES(%s,%s,%s,%s,'user','{}')",(tid,cid,uid,tid))
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            backup=Path(folder)/'backup'
            with maintenance.offline(test_database=True):
                manifest=self.observed('maintenance.snapshot',lambda:maintenance.snapshot(backup))
                before=maintenance.data_fingerprints()
            target=self.create_database();self.use(target)
            with maintenance.offline(test_database=True):
                self.observed('maintenance.restore_into_empty',lambda:maintenance.restore_into_empty(backup))
                self.assertEqual(maintenance.data_fingerprints(),before)
                self.effect_check=('SELECT COUNT(*) n FROM turns WHERE id=%s',(tid,),1)
            with db.tx() as cur:cur.execute('SHOW TRIGGERS');self.assertEqual(len(cur.fetchall()),12)
            self.assertEqual(manifest['counts']['turns'],1)

    def test_conversation_deletion_is_bounded_and_resumable(self):
        uid,cid,tid=self.fixture()
        with db.tx() as cur:
            cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload) VALUES(%s,%s,'progress','{}')",[(cid,index) for index in range(1,251)])
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload) VALUES(%s,%s,%s,%s,'user','{}')",(tid,cid,uid,tid))
            cur.execute('SELECT id,sequence_id,source,created_at FROM turns WHERE id=%s',(tid,));director_queue.enqueue(cur,cid,uid,cur.fetchone())
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(cid,));conversation_deletion.enqueue(cur,cid)
        with patch.dict(os.environ,{'XIAOBAI_CONVERSATION_DELETE_BATCH_SIZE':'100'}):
            def process_pages():
                calls=0
                while conversation_deletion.process_one():
                    calls+=1
                    self.assertLess(calls,40)
                return calls
            calls=self.observed('conversation_deletion.process_pages',process_pages)
            self.effect_check=("SELECT COUNT(*) n FROM conversation_deletion_jobs "
                               "WHERE conversation_id=%s AND state='done'",(cid,),1)
        self.assertGreaterEqual(calls,3)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM conversation_events WHERE conversation_id=%s AND is_deleted=0',(cid,));self.assertEqual(cur.fetchone()['n'],0)
            cur.execute('SELECT deletion_state FROM conversations WHERE id=%s',(cid,));self.assertEqual(cur.fetchone()['deletion_state'],'deleted')
            cur.execute('SELECT is_deleted FROM director_conversation_queue WHERE conversation_id=%s',(cid,));self.assertEqual(cur.fetchone()['is_deleted'],1)
            cur.execute('SELECT ready_count,running_count,eligible FROM director_owner_queue WHERE owner_id=%s',(uid,))
            self.assertEqual(cur.fetchone(),{'ready_count':0,'running_count':0,'eligible':0})

        # Resume an empty old table whose cursor exceeds every PK in the next table.
        _,other,_=self.fixture()
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(other,))
            cur.execute("INSERT INTO director_context_state(conversation_id) VALUES(%s)",(other,))
            expected=cur.lastrowid
            cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,state,table_name,last_pk) "
                        "VALUES(%s,'running','scriptwriter_operations',%s)",(other,expected+100))
        self.assertTrue(self.observed('conversation_deletion.process_one',conversation_deletion.process_one))
        with db.tx() as cur:
            cur.execute("SELECT table_name,last_pk FROM conversation_deletion_jobs WHERE conversation_id=%s",(other,))
            self.assertEqual(cur.fetchone(),dict(table_name='director_context_state',last_pk=expected))
            cur.execute('SELECT is_deleted FROM director_context_state WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone()['is_deleted'],1)

    def test_usage_reconciliation_keeps_a_persistent_bounded_cursor(self):
        with db.tx() as cur:
            cur.executemany('INSERT INTO material_version_usage(item_id,item_version,active_count,retained_count) VALUES(%s,1,1,1)',[(index,) for index in range(1,206)])
        indexer=material_indexer.Indexer();self.assertTrue(indexer.acquire())
        try:
            with patch.dict(os.environ,{'XIAOBAI_LIBRARY_USAGE_REPAIR_BATCH_SIZE':'100'}):
                self.observed('material_indexer.reconcile_usage',indexer.reconcile_usage)
                self.effect_check=('SELECT SUM(active_count+retained_count) n FROM material_version_usage',(),410)
                with db.tx() as cur:
                    cur.execute("SELECT usage_reconcile_cursor,last_usage_reconcile_at FROM material_search_index_state WHERE scope_key='global'");first=cur.fetchone()
                self.assertGreater(first['usage_reconcile_cursor'],0);self.assertIsNone(first['last_usage_reconcile_at'])
                for _ in range(2):
                    self.observed('material_indexer.reconcile_usage',indexer.reconcile_usage)
                with db.tx() as cur:
                    cur.execute("SELECT usage_reconcile_cursor,last_usage_reconcile_at FROM material_search_index_state WHERE scope_key='global'");done=cur.fetchone()
                    cur.execute('SELECT SUM(active_count+retained_count) AS n FROM material_version_usage');self.assertEqual(cur.fetchone()['n'],410)  # Online audit reports drift; never overwrites concurrent authority.
                self.assertEqual(done['usage_reconcile_cursor'],0);self.assertIsNotNone(done['last_usage_reconcile_at'])
        finally:indexer.close()

    def test_sse_shards_are_internal_and_cross_limiter_quota_is_global(self):
        first=sse_limit.Limiter(cluster=2,owner=1,conversation=1,local=2,ttl=30)
        second=sse_limit.Limiter(cluster=2,owner=1,conversation=1,local=2,ttl=30)
        uid,cid,_=self.fixture()
        reservation=self.observed('sse_limit.acquire',lambda:first.acquire(uid,cid))
        self.effect_check=('SELECT COUNT(*) n FROM sse_connections WHERE namespace=%s AND is_deleted=0',
                           (first.namespace,),0)
        try:
            # Initializing an already live key must preserve its reservation.
            first.ensure_scope('owner',uid)
            def reject():
                with self.assertRaises(sse_limit.Rejected) as caught:second.acquire(uid,db.ident())
                self.assertEqual(caught.exception.reason,'owner')
                return 0
            self.observed('sse_limit.reject_duplicate',reject)
            with db.tx() as cur:
                cur.execute('SELECT quota_shard FROM sse_connections WHERE token=%s',(reservation.token,));shard=cur.fetchone()['quota_shard']
            self.assertEqual(shard,0)
        finally:reservation.close()

        # Reproduce a real offline rebuild after the connection has closed.
        # All three retained business keys are tombstoned and must be usable
        # again without changing the existing owner's global limit.
        with maintenance.offline(test_database=True):
            self.observed('migrate_final_protocol.rebuild_projections',migrate_final_protocol.rebuild_projections)
        with db.tx() as cur:
            cur.execute('SELECT is_deleted,active_count FROM sse_quota_usage WHERE namespace=%s '
                        "AND ((scope_type='shard' AND scope_key='0') OR (scope_type='owner' AND scope_key=%s) "
                        "OR (scope_type='conversation' AND scope_key=%s))",(first.namespace,uid,cid))
            rows=cur.fetchall();self.assertEqual(len(rows),3)
            self.assertTrue(all(row['is_deleted']==1 for row in rows))

        # Old archived counts are not authority. Include both a clean zero and
        # a retained pre-rebuild value, and race two independent SQL callers.
        for archived_count in (0,7):
            with self.subTest(archived_count=archived_count):
                with db.tx() as cur:
                    cur.execute('UPDATE sse_quota_usage SET is_deleted=1,active_count=%s WHERE namespace=%s',
                                (archived_count,first.namespace))
                barrier=Barrier(2)
                def acquire(limiter):
                    barrier.wait(timeout=10)
                    try:return limiter.acquire(uid,cid)
                    except sse_limit.Rejected as error:return error
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results=self.observed('sse_limit.race',lambda:list(pool.map(acquire,(first,second),timeout=30)))
                leases=[r for r in results if isinstance(r,sse_limit.Reservation)]
                rejected=[r for r in results if isinstance(r,sse_limit.Rejected)]
                try:
                    self.assertEqual(len(leases),1)
                    self.assertEqual([r.reason for r in rejected],['owner'])
                    with db.tx() as cur:
                        cur.execute('SELECT is_deleted,active_count FROM sse_quota_usage WHERE namespace=%s '
                                    "AND ((scope_type='shard' AND scope_key='0') OR (scope_type='owner' AND scope_key=%s) "
                                    "OR (scope_type='conversation' AND scope_key=%s))",(first.namespace,uid,cid))
                        self.assertEqual(cur.fetchall(),[{'is_deleted':0,'active_count':1}]*3)
                finally:
                    for lease in leases:lease.close();lease.close()
                with db.tx() as cur:
                    cur.execute('SELECT COUNT(*) n FROM sse_connections WHERE namespace=%s AND is_deleted=0',
                                (first.namespace,));self.assertEqual(cur.fetchone()['n'],0)
                    cur.execute('SELECT SUM(active_count) n FROM sse_quota_usage WHERE namespace=%s AND is_deleted=0',
                                (first.namespace,));self.assertEqual(cur.fetchone()['n'],0)
                self.assertFalse(first.active);self.assertFalse(second.active)

    def test_workspace_projection_replacement_is_atomic_and_bounded(self):
        _,cid,_=self.fixture()
        def replace():
            with db.tx() as cur:workspace_projection.replace(cur,cid,{'a.txt':{'size':1},'b.txt':{'size':2}})
        self.observed('workspace_projection.replace',replace)
        def reject():
            with self.assertRaisesRegex(ValueError,'文件数量超过配置上限'),patch.dict(os.environ,{'XIAOBAI_CONVERSATION_WORKSPACE_MAX_FILES':'1'}):
                with db.tx() as cur:workspace_projection.replace(cur,cid,{'x':{},'y':{}})
            return 0
        self.observed('workspace_projection.reject_overflow',reject)
        self.effect_check=('SELECT COUNT(*) n FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,),2)
        with db.tx() as cur:
            cur.execute('SELECT path FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0 ORDER BY path',(cid,))
            self.assertEqual([row['path'] for row in cur.fetchall()],['a.txt','b.txt'])


if __name__=='__main__':unittest.main(verbosity=2)
