"""Real MySQL handoff regressions in owned disposable databases; no provider calls."""
import json
import os
from pathlib import Path
from dataclasses import replace
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import pymysql
from shared import db, direct_execution, library_paths, materials
from distributed_lab import owned_files
from v6_provider_deletion_hooks import DIRECT_SCHEMA, accepted, admit, execution, observe, retained
from shared.errors import OperationError

ROOT=Path(__file__).resolve().parents[1]


class DistributedHandoffs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Snapshot the deployed immutable files in memory. Deployment trees do
        # not contain .git, and a real-machine suite must not require it.
        cls.ddl=[(ROOT/file).read_text() for file in ('shared/schema.sql','shared/material_schema.sql',*DIRECT_SCHEMA)]

    def setUp(self):
        self.env=patch.dict(os.environ,{'XIAOBAI_DB_NAME':'xiaobai_claim_check_handoff_'+db.ident()[:10],
            'XIAOBAI_DB_USER':'root','XIAOBAI_DB_PASSWORD':os.environ['MYSQL_ROOT_PASSWORD'],'XIAOBAI_REDIS_URL':'','XIAOBAI_BOS_BUCKET':''})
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

    def attempt(self, *, task=False, completed=False):
        e = execution()
        self.assertTrue(admit(e).fresh)
        if task:
            observe(e, accepted(e,'upstream-one'))
        if completed:
            observe(e, accepted(e,'upstream-one',state='succeeded',tokens=9))
        from check_direct_execution import takeover
        with db.tx() as cur:
            current = takeover(cur, e)
        self.assertNotEqual(current.lease, e.lease)
        return e, current

    def test_late_acceptance_records_original_task_after_lease_takeover(self):
        e, current = self.attempt()
        self.assertEqual(admit(current).state, 'unknown')
        observe(e, accepted(e,'upstream-one'))
        row = retained(e)
        self.assertEqual((row['request_key'], row['task_id'], row['state']), (e.request,'upstream-one','accepted'))
        self.assertEqual(row['binding'], e.binding())
        with self.assertRaises(db.LeaseLost):
            admit(e)
        self.assertFalse(admit(current).fresh)

    def test_late_acceptance_cannot_downgrade_completed_or_overwrite_final_billing(self):
        e, current = self.attempt(task=True, completed=True)
        before = retained(e)
        observe(e, accepted(e,'upstream-one',tokens=1))
        row = retained(e)
        self.assertEqual(row, before)
        self.assertEqual(row['state'], 'completed')
        report = row['diagnostics']['provider_reported']['succeeded']
        self.assertEqual(report['fields'], {'usage.total_tokens':9})
        self.assertFalse(admit(current).fresh)

    def test_conflicting_task_id_is_rejected_without_overwriting_original(self):
        e, _ = self.attempt(task=True)
        with self.assertRaises(OperationError) as raised:
            observe(e, accepted(e,'different-task'))
        self.assertEqual(raised.exception.failure.code, 'direct_identity_conflict')
        self.assertEqual(retained(e)['task_id'], 'upstream-one')

    def test_stale_terminal_result_still_requires_current_lease(self):
        e, current = self.attempt(task=True)
        # Neither a third lease nor a stale submitting worker may publish.
        with self.assertRaises(db.LeaseLost):
            observe(replace(e,lease=db.ident()), accepted(e,'upstream-one',state='succeeded'))
        self.assertEqual(retained(e)['state'], 'accepted')
        with self.assertRaises(db.LeaseLost), db.tx() as cur:
            direct_execution.settle(cur, e, evidence='stale')
        self.assertEqual(admit(current).state, 'accepted')

    def test_same_slug_library_borrow_uses_type_and_exact_conversation_version(self):
        cid='c'*32;ids=[]
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder, owned_files(folder), patch.dict(
                os.environ, XIAOBAI_LIBRARY_CACHE_ROOT=str(Path(folder)/'cache')):
            root=Path(folder)
            descriptors=[]
            for kind in ('blueprint','character'):
                package=root/kind;package.mkdir();(package/'ref.txt').write_text(kind)
                if kind=='character':
                    metadata={'schema_version':'template.character/v2','pack_id':'same','canonical_name':'same character',
                              'entry_type':'单人角色','visual_domain':'3d_cartoon','files':{'reference':'ref.txt'}}
                else:
                    metadata={'schema_version':'template.blueprint/v3','blueprint_id':'same','title':'same blueprint',
                              'template_category':'测试','source_video_mode':'none','sound_mode':'none','base_visual_style':'3d_cartoon',
                              'default_aspect_ratio':'16:9','slots':[],'variants':{},'files':{'reference':'ref.txt'},'shots':[]}
                manifest=json.dumps(metadata,ensure_ascii=False).encode();archive=root/(kind+'.zip')
                with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as bundle:
                    bundle.writestr('library.json',json.dumps({'kind':kind,'slug':'same'}))
                    bundle.writestr('files/manifest.json',manifest);bundle.writestr('files/ref.txt',kind.encode())
                descriptor={'kind':kind,'slug':'same','entity_id':'same','title':'same '+kind,'metadata':metadata,
                            'file_index':[{'path':'manifest.json','size':len(manifest)},{'path':'ref.txt','size':len(kind)}],
                            'file_count':2,'size_bytes':len(manifest)+len(kind)}
                descriptor['package_ref']=materials.store().put(archive);descriptors.append(descriptor)
            with db.tx() as cur:
                for descriptor in descriptors:
                    cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision,current_version) VALUES(%s,%s,'same',%s,%s,'','[]','ready',%s,%s,%s,%s,%s,1,1)",
                                (db.ident(),descriptor['kind'],descriptor['entity_id'],descriptor['title'],db.encode(descriptor['metadata']),db.encode(descriptor['package_ref']),db.encode(descriptor['file_index']),descriptor['file_count'],descriptor['size_bytes']))
                    item=cur.lastrowid;ids.append(item)
                    cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)',
                                (item,db.encode(descriptor),descriptor['package_ref']['sha256']))
                    cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',(cid,item))
            for conversation in (cid,None):
                handle,relative=library_paths.borrow_library_path('characters/same/ref.txt',conversation)
                try:
                    self.assertEqual(relative.as_posix(),'ref.txt')
                    self.assertEqual((handle.root/relative).read_text(),'character')
                    self.assertIn('/'+str(ids[1])+'/1-',str(handle.root))
                finally:handle.close()


if __name__ == '__main__':
    from request_case_capture import install
    install(DistributedHandoffs)
    unittest.main(verbosity=2)
