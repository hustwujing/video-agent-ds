"""Real MySQL handoff regressions in owned disposable databases; no provider calls."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import pymysql
from shared import db,library_paths,provider
from shared.errors import OperationError

ROOT=Path(__file__).resolve().parents[1]


class DistributedHandoffs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.revision=subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip()
        # Pin committed DDL so another workspace's in-progress schema edits
        # cannot change a running fixture. This change adds no DDL.
        cls.ddl=[subprocess.check_output(['git','-C',str(ROOT),'show',cls.revision+':'+file],text=True)
                 for file in ('shared/schema.sql','shared/material_schema.sql')]

    def setUp(self):
        self.env=patch.dict(os.environ,{'XIAOBAI_DB_NAME':'xiaobai_claim_check_handoff_'+db.ident()[:10],
            'XIAOBAI_DB_USER':'root','XIAOBAI_DB_PASSWORD':os.environ['MYSQL_ROOT_PASSWORD'],'XIAOBAI_REDIS_URL':''})
        self.env.start();self.addCleanup(self.env.stop)
        self.name=os.environ['XIAOBAI_DB_NAME'];self.created=False
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
            user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        self.addCleanup(self.close_database)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+self.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created=True
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for source in self.ddl:
                for sql in source.split(';'):
                    if sql.strip():cur.execute(sql)

    def close_database(self):
        if self.created:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+self.name+'`')
        self.admin.close()

    def attempt(self,*,state='submitting',task_id=None,receipt=None):
        jid,cid,uid,turn,new_lease=[db.ident() for _ in range(5)];key='k'*64
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until,created_at) VALUES(%s,%s,%s,%s,'','run_generation',%s,'{}','running','await_provider',%s,NOW(6)+INTERVAL 1 HOUR,NOW(6))",(jid,cid,uid,turn,jid,new_lease))
            cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id,receipt) VALUES(%s,%s,\'video\',\'shot_01\',%s,%s,%s,%s)',(jid,key,cid,state,task_id,db.encode(receipt or {})))
        return {'id':jid,'lease':db.ident()},key

    def record(self,job,key):
        with db.tx() as cur:
            cur.execute('SELECT task_id,state,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s',(job['id'],key));row=cur.fetchone()
            cur.execute('SELECT lease FROM media_jobs WHERE id=%s',(job['id'],));self.assertNotEqual(cur.fetchone()['lease'],job['lease'])
        row['receipt']=db.decode(row['receipt']);return row

    def test_late_acceptance_records_original_task_after_lease_takeover(self):
        job,key=self.attempt()
        provider.remember(job,key,task_id='upstream-one',state='accepted',receipt={'node_id':'original'})
        self.assertEqual(self.record(job,key),{'task_id':'upstream-one','state':'accepted','receipt':{'node_id':'original'}})
        with db.tx() as cur:
            with self.assertRaises(db.LeaseLost):provider.media.owned(cur,job)

    def test_late_acceptance_cannot_downgrade_completed_or_overwrite_final_billing(self):
        job,key=self.attempt(state='completed',task_id='upstream-one',receipt={'credits_charged':9})
        provider.remember(job,key,task_id='upstream-one',state='accepted',receipt={'credits_charged':1,'node_id':'original'})
        row=self.record(job,key);self.assertEqual(row['state'],'completed');self.assertEqual(row['receipt'],{'credits_charged':9,'node_id':'original'})

    def test_conflicting_task_id_is_rejected_without_overwriting_original(self):
        job,key=self.attempt(state='accepted',task_id='upstream-one')
        with self.assertRaises(OperationError) as raised:provider.remember(job,key,task_id='different-task',state='accepted')
        self.assertEqual(raised.exception.failure.code,'provider_receipt_conflict')
        self.assertEqual(self.record(job,key)['task_id'],'upstream-one')

    def test_stale_terminal_result_still_requires_current_lease(self):
        job,key=self.attempt(state='accepted',task_id='upstream-one')
        with self.assertRaises(db.LeaseLost):provider.remember(job,key,state='completed')
        self.assertEqual(self.record(job,key)['state'],'accepted')

    def test_same_slug_library_borrow_uses_type_and_exact_conversation_version(self):
        cid='c'*32;ids=[]
        with db.tx() as cur:
            for kind in ('blueprint','character'):
                cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) VALUES(%s,%s,'same',%s,'test','','[]','ready','{}','{}','[]',0,0,1)",(db.ident(),kind,db.ident()))
                item=cur.lastrowid;ids.append(item)
                cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor) VALUES(%s,1,1,%s)',(item,db.encode({'kind':kind,'slug':'same'})))
                cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',(cid,item))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);source=root/'ref.txt';source.write_text('test')
            for conversation in (cid,None):
                fd=os.open(source,os.O_RDONLY)
                with patch('shared.material_cache.lease_package',return_value=(root,fd)) as lease:
                    handle,_=library_paths.borrow_library_path('characters/same/ref.txt',conversation)
                    try:lease.assert_called_once_with(ids[1],1)
                    finally:handle.close()


if __name__=='__main__':unittest.main(verbosity=2)
