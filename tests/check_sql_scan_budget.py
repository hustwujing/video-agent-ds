"""Isolated history-scale plans; this is not a concurrent-user capacity test."""
from contextlib import contextmanager
import json
import os
from unittest.mock import patch
import unittest
import check_real_machine_expansion as lab
from shared import db,direct_execution,conversation_deletion,model_requests,material_indexer
from api import materials as api


class SQLScanBudget(lab.RealMySQL):
    def setUp(self):
        self.uid=db.ident()
        with db.tx() as cur:
            for table in ('provider_attempts','material_upload_attempts','conversation_deletion_jobs','model_gateway_requests','material_search_documents'):
                cur.execute('DELETE FROM '+table)

    @contextmanager
    def capture(self):
        calls=[];original=db.tx
        @contextmanager
        def tx():
            with original() as cur:
                class Cursor:
                    def execute(self,sql,args=None):
                        calls.append((sql,args));return cur.execute(sql,args)
                    def __getattr__(self,key):return getattr(cur,key)
                yield Cursor()
        with patch.object(db,'tx',tx):yield calls

    def test_sparse_upload_search_examines_only_fixed_candidate_batch(self):
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,'fixture','unmatched.zip','completed')",[(format(i,'032x'),self.uid) for i in range(10000)])
        with patch.dict(os.environ,XIAOBAI_LIBRARY_UPLOAD_SCAN_ROWS='16'),self.capture() as calls:
            result=api.upload_records(uid=self.uid,q='absent',page_size=3)
        self.assertEqual(result['items'],[]);self.assertTrue(result['has_more'])
        sql,args=next((sql,args) for sql,args in calls if 'filename_matches' in sql)
        with db.tx() as cur:
            cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('Table scan',plan)
        self.assertNotIn('Sort:',plan)
        # Every actual iterator is bounded by the 16 candidates plus one probe.
        import re
        actual=[float(n) for n in re.findall(r'actual time=[^)]*? rows=([\d.e+]+)',plan)]
        self.assertTrue(actual,plan);self.assertLessEqual(max(actual),17,plan)

    def test_provider_state_heads_keep_global_oldest_due_order(self):
        # The direct sweep merges three bounded state prefixes by original PK.
        # A later deadline is not an excuse to skip an older qualifying intent.
        expected = []
        with db.tx() as cur:
            cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,reconcile_at) VALUES(%s,%s,'video','shot',%s,'completed',NOW(6)-INTERVAL 1 DAY)",[(db.ident(),db.ident(),db.ident()) for _ in range(1000)])
            for state,age in (('submitting',12),('unknown',11),('accepted',-3600),('accepted',10)):
                jid = db.ident()
                cur.execute("""INSERT INTO provider_attempts
                    (job_id,request_key,media_kind,item_id,conversation_id,state,receipt,unconfirmed_until)
                    VALUES(%s,%s,'video','shot',%s,%s,JSON_OBJECT('direct',1),NOW(6)-INTERVAL %s SECOND)""",
                    (jid,direct_execution.request_key(jid,'shot'),db.ident(),state,age))
                if age > 0:
                    expected.append(cur.lastrowid)
        with self.capture() as calls, db.tx() as cur:
            after, released = direct_execution.expire_occupancy(cur)
        self.assertIsNone(after)
        self.assertEqual([r['pk_id'] for r in released],expected)
        with db.tx() as cur:
            self.assertEqual(direct_execution.expire_occupancy(cur),(None,[]))
            cur.execute("SELECT state FROM provider_attempts WHERE pk_id>=%s ORDER BY pk_id LIMIT 5",(expected[0],))
            self.assertEqual([r['state'] for r in cur.fetchall()],
                             ['expired_unknown','expired_unknown','accepted','expired_unknown'])
        sql,args=next((sql,args) for sql,args in calls if 'UNION ALL' in sql)
        with db.tx() as cur:
            cur.execute('EXPLAIN FORMAT=JSON '+sql,args);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('"using_filesort": true',plan)

    def test_deletion_due_order_rotates_without_starving_older_large_job(self):
        identities=[]
        with db.tx() as cur:
            for i in range(3):
                cid=db.ident();identities.append(cid)
                cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,state,next_at) VALUES(%s,'queued',NOW(6)-INTERVAL %s SECOND)",(cid,10-i))
        for _ in identities:self.assertTrue(conversation_deletion.process_one())
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,table_name FROM conversation_deletion_jobs ORDER BY id');rows=cur.fetchall()
        self.assertEqual([row['conversation_id'] for row in rows],identities)
        self.assertTrue(all(row['table_name']==conversation_deletion.TABLES[1][0] for row in rows))

    def test_future_deletion_does_not_block_due_task(self):
        future,ready=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,state,next_at) VALUES(%s,'queued',NOW(6)+INTERVAL 1 DAY),(%s,'running',NOW(6)-INTERVAL 1 DAY)",(future,ready))
        self.assertTrue(conversation_deletion.process_one())
        with db.tx() as cur:
            cur.execute('SELECT table_name FROM conversation_deletion_jobs WHERE conversation_id=%s',(future,));self.assertIsNone(cur.fetchone()['table_name'])
            cur.execute('SELECT table_name FROM conversation_deletion_jobs WHERE conversation_id=%s',(ready,));self.assertEqual(cur.fetchone()['table_name'],conversation_deletion.TABLES[1][0])

    def test_gateway_admission_does_not_walk_completed_history(self):
        job,execution,cid=db.ident(),db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO sandbox_agent_jobs(job_id,conversation_id,execution_id,capability_hash,auth_harness,auth_model,auth_expires_at,requests_left,tokens_left) VALUES(%s,%s,%s,%s,'codex','fixture',UNIX_TIMESTAMP()+3600,10,10000)",(job,cid,execution,'a'*64))
            cur.executemany("INSERT INTO model_gateway_requests(request_id,job_id,conversation_id,execution_id,harness,request_hash,state,reserved_tokens,unconfirmed_until) VALUES(%s,%s,%s,%s,'codex',%s,'completed',1,NOW(6))",[(db.ident(),job,cid,execution,format(i,'064x')) for i in range(1000)])
        with self.capture() as calls:
            model_requests.reserve(job,execution,'a'*64,10,100,harness='codex',request_hash='b'*64)
        probes=[(sql,args) for sql,args in calls if 'UNION ALL' in sql]
        self.assertEqual(len(probes),2)
        with db.tx() as cur:
            for sql,args in probes:
                cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
                # Scalar COUNT scans only its LIMIT-bounded temporary union.
                # Base-table scans remain forbidden, including covering scans.
                scans=[line for line in plan.splitlines() if 'Table scan' in line]
                self.assertTrue(all('Table scan on bounded ' in line for line in scans),plan)
                self.assertNotIn('Covering index scan on model_gateway_requests',plan)
                self.assertNotIn('Sort:',plan)
                import re
                actual=[float(n) for n in re.findall(r'actual time=[^)]*? rows=([\d.e+]+)',plan)]
                self.assertTrue(actual,plan);self.assertLessEqual(max(actual),3,plan)

    def test_index_snapshot_skips_archived_document_range(self):
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_search_documents(doc_key,item_id,item_version,entity_type,entity_id,doc_hash,is_deleted) VALUES(%s,1,1,'character',%s,%s,1)",[(str(i),str(i),'0'*64) for i in range(1000)])
            cur.execute("UPDATE material_release_state SET search_document_count=0,search_checksum='0000000000000000' WHERE scope_key='global'")
        queries=[]
        import pymysql
        execute=pymysql.cursors.Cursor.execute
        def capture(cur,sql,args=None):
            if isinstance(sql,str) and 'FORCE INDEX(idx_material_search_active_page)' in sql:queries.append((sql,args))
            return execute(cur,sql,args)
        with patch.object(pymysql.cursors.Cursor,'execute',capture):
            _,projection=material_indexer.Indexer().snapshot()
        try:self.assertEqual(list(projection.batches(16)),[])
        finally:projection.close()
        self.assertEqual(len(queries),1)
        with db.tx() as cur:
            cur.execute('EXPLAIN ANALYZE '+queries[0][0],queries[0][1]);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('Table scan',plan);self.assertNotIn('Sort:',plan)
        self.assertIn('idx_material_search_active_page',plan)


    def test_retired_index_cleanup_uses_due_index_without_sort(self):
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,base_revision,state,retired_at) VALUES(%s,1,'fixture',1,'retired',NOW(6)-INTERVAL 1 DAY)",[(db.ident(),) for _ in range(1000)])
        with self.capture() as calls,patch.object(material_indexer.Indexer,'housekeeping'),patch.object(material_indexer.material_search,'has_collection',return_value=False):
            material_indexer.Indexer().cleanup()
        sql,args=next((sql,args) for sql,args in calls if 'FORCE INDEX(idx_material_build_retired)' in sql)
        with db.tx() as cur:
            cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('Sort:',plan);self.assertNotIn('Table scan',plan)
        self.assertIn('idx_material_build_retired',plan)


    def test_field_retirement_skips_archived_versions(self):
        from shared import materials
        item=987654321
        with db.tx() as cur:
            cur.execute('DELETE FROM material_field_values WHERE item_id=%s',(item,))
            cur.executemany("INSERT INTO material_field_values(item_id,item_version,field_id,value_text,is_deleted) VALUES(%s,%s,'kind','character',1)",[(item,i) for i in range(1000)])
            cur.execute("INSERT INTO material_field_values(item_id,item_version,field_id,value_text) VALUES(%s,1000,'kind','character')",(item,))
        with self.capture() as calls:
            with db.tx() as cur:
                materials.record_item_version(cur,{'kind':'character'},item,1001,987654321)
        sql,args=next((sql,args) for sql,args in calls if 'UPDATE material_field_values' in sql)
        with db.tx() as cur:
            cur.execute('EXPLAIN FORMAT=JSON '+sql,args);plan=json.loads(next(iter(cur.fetchone().values())))
            table=plan['query_block']['table']
            self.assertEqual(table['key'],'idx_material_field_active')
            self.assertLessEqual(table['rows_examined_per_scan'],2)
            cur.execute('SELECT item_version FROM material_field_values WHERE item_id=%s AND is_deleted=0',(item,))
            self.assertEqual([r['item_version'] for r in cur.fetchall()],[1001])

    def test_dead_cache_retirement_is_bounded_resumable_and_node_scoped(self):
        from shared import material_sync
        base = 2000000
        packages = [(base+i, i+1, None) for i in range(65)]
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version,active) VALUES('turn',%s,%s,%s,%s,%s)",
                            [(db.ident(),self.uid,base,1,0) for _ in range(1000)] +
                            [(db.ident(),self.uid,base,2,1),(db.ident(),self.uid,base+64,65,1)])
        with self.capture() as calls:
            self.assertFalse(material_sync._in_use(packages[:64]))
            self.assertTrue(material_sync._in_use(packages))
        probes = [(sql,args) for sql,args in calls if 'FROM material_task_refs' in sql]
        self.assertEqual([len(args) for _,args in probes],[128,128,2])
        with db.tx() as cur:
            for sql,args in probes:
                cur.execute('EXPLAIN FORMAT=JSON '+sql,args)
                plan=json.loads(cur.fetchone()['EXPLAIN'])['query_block']
                parts=plan.get('select_list_subqueries',plan.get('optimized_away_subqueries',[]))
                self.assertEqual(len(parts),len(args)//2)
                for part in parts:
                    table=part['query_block']['table']
                    self.assertEqual(table['key'],'idx_material_task_item')
                    self.assertEqual(table['access_type'],'ref')
                    self.assertEqual(table['used_key_parts'],['item_id','item_version','active','is_deleted'])
        node,other=db.ident(),db.ident()
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_process_cache_status(node,service,pid,item_id,item_version,state,is_deleted) VALUES(%s,'fixture',1,%s,1,'ready',%s)",[(node,i,int(i<1000)) for i in range(1300)]+[(other,1,0)])
        self.assertFalse(material_sync.retire_cache_status(node))
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM material_process_cache_status WHERE node=%s AND is_deleted=0',(node,))
            self.assertEqual(cur.fetchone()['n'],172)
        self.assertFalse(material_sync.retire_cache_status(node))
        self.assertTrue(material_sync.retire_cache_status(node))
        self.assertTrue(material_sync.retire_cache_status(node))
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM material_process_cache_status WHERE node=%s',(other,))
            self.assertEqual(cur.fetchone()['is_deleted'],0)


    def test_history_active_probes_skip_completed_conversation_records(self):
        from api import history
        uid,cid,tid,_=self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')",[(db.ident(),cid,uid,str(i)) for i in range(1000)])
            cur.executemany("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) VALUES(%s,%s,'run','image',%s,'fixture','{}','consumed')",[(db.ident(),cid,str(i)) for i in range(1000)])
            cur.executemany("INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,content,workspace_version,expires_at,state) VALUES(%s,%s,%s,%s,'{}','fixture',NOW(6),'expired')",[(db.ident(),cid,tid,str(i)) for i in range(1000)])
        with self.capture() as calls:result=history.window(cid,uid,tail=True)
        self.assertEqual(set(result['state']),{'turns','jobs','approvals','interactions'})
        self.assertTrue(all(not rows for rows in result['state'].values()))
        probes=[(sql,args) for sql,args in calls if any('FORCE INDEX('+index+')' in sql for index in ('ix_turn_active','ix_approval_conv','idx_interaction_active'))]
        self.assertEqual(len(probes),3)
        import re
        with db.tx() as cur:
            for sql,args in probes:
                cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
                self.assertNotIn('Table scan',plan)
                actual=[float(n) for n in re.findall(r'actual time=[^)]*? rows=([\d.e+]+)',plan)]
                self.assertTrue(actual,plan);self.assertLessEqual(max(actual),1,plan)

    def test_history_cursor_skips_archived_events(self):
        from api import history
        uid,cid,_,_=self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload,is_deleted) VALUES(%s,%s,'fixture','{}',1)",[(cid,i) for i in range(1,1001)])
            cur.execute('UPDATE conversations SET next_seq=1001 WHERE id=%s',(cid,))
            db.event(cur,cid,'fixture',{'text':'live'})
        with self.capture() as calls:result=history.window(cid,uid,after=0)
        self.assertEqual([row['seq'] for row in result['events']],[1001])
        sql,args=next((sql,args) for sql,args in calls if 'FORCE INDEX(ix_event_live)' in sql)
        with db.tx() as cur:
            cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('Table scan',plan);self.assertNotIn('Sort:',plan)
        import re
        actual=[float(n) for n in re.findall(r'actual time=[^)]*? rows=([\d.e+]+)',plan)]
        self.assertTrue(actual,plan);self.assertLessEqual(max(actual),1,plan)


    def test_director_model_expiry_uses_state_heads_after_completed_history(self):
        from shared import director_model_requests
        cid,tid,lease=db.ident(),db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute('DELETE FROM director_model_requests')
            cur.executemany("INSERT INTO director_model_requests(request_id,conversation_id,input_id,lease_token,request_hash,state,unconfirmed_until) VALUES(%s,%s,%s,%s,%s,'completed',NOW(6)-INTERVAL 1 DAY)",[(db.ident(),cid,tid,lease,format(i,'064x')) for i in range(1000)])
            for state,age in (('started',10),('unknown',20)):
                cur.execute("INSERT INTO director_model_requests(request_id,conversation_id,input_id,lease_token,request_hash,state,unconfirmed_until) VALUES(%s,%s,%s,%s,%s,%s,NOW(6)-INTERVAL %s SECOND)",(db.ident(),cid,tid,lease,'f'*64,state,age))
        with self.capture() as calls:self.assertTrue(director_model_requests.expire_one())
        with db.tx() as cur:
            cur.execute("SELECT state FROM director_model_requests WHERE request_hash=%s ORDER BY id",('f'*64,))
            self.assertEqual([r['state'] for r in cur.fetchall()],['started','expired_unknown'])
            sql,args=next((sql,args) for sql,args in calls if 'UNION ALL' in sql)
            cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
        self.assertNotIn('Table scan',plan);self.assertNotIn('Sort:',plan)
        import re
        actual=[float(n) for n in re.findall(r'actual time=[^)]*? rows=([\d.e+]+)',plan)]
        self.assertTrue(actual,plan);self.assertLessEqual(max(actual),2,plan)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SQLScanBudget)
    unittest.main(verbosity=2)
