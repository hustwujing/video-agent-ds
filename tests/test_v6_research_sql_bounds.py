"""Real isolated SQL, retained history and original-reference settlement fences."""
import json
import re
from unittest.mock import patch
import unittest

import pymysql
import check_v4_discovery_queue as fixtures
from shared import db, media, video_analysis, research_selection as research, conversation_deletion
from check_video_analysis_lifecycle import publication
from v6_research_hooks import research_evidence


from v6_research_hooks import OwnedRedis


class ResearchSQLBounds(OwnedRedis, unittest.TestCase):
    setUp=fixtures.DiscoveryQueue.setUp
    cleanup=fixtures.DiscoveryQueue.cleanup
    job=fixtures.DiscoveryQueue.job

    def analysis(self, *, running=True, asset_only=False):
        jid=self.job('reference_analyze')
        with db.tx() as cur:
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(jid,));job=cur.fetchone()
            payload={'asset_id':db.ident()} if asset_only else {'ref_id':'original'}
            cur.execute('SELECT * FROM conversations WHERE id=%s FOR UPDATE',(job['conversation_id'],))
            parent=cur.fetchone()
            operation={'action':'create',**payload,'user_confirmed':True}
            prepared=video_analysis.prepare(cur,parent,operation,payload)
            payload['_analysis']=video_analysis.bind(cur,parent,jid,prepared,operation,dict(payload))
            cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s',(db.encode(payload),jid))
            cur.executemany("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,analysis_job_id,state) VALUES(%s,%s,%s,%s,%s,'analyzing')",
                            [(job['conversation_id'],ref,jid,job['turn_id'],jid) for ref in ('original','other')])
        if running:return media.claim('editing',admission=True)
        return job

    def states(self, job):
        with db.tx() as cur:
            cur.execute('SELECT ref_id,state,analysis_job_id FROM reference_candidates WHERE conversation_id=%s AND ref_id IN (%s,%s)',
                        (job['conversation_id'],'original','other'))
            return {row['ref_id']:(row['state'],row['analysis_job_id']) for row in cur.fetchall()}

    @research_evidence({'media.finish':1})
    def test_finish_uses_original_database_reference_and_one_row_amid_10000_history(self):
        job=self.analysis();cid=job['conversation_id']
        for start in range(0,10000,500):
            with db.tx() as cur:
                cur.executemany("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state) VALUES(%s,%s,%s,%s,'analyzed')",
                                [(cid,'history-'+str(i),job['id'],job['turn_id']) for i in range(start,start+500)])
        # Caller metadata is not authority; owned() reloads the persisted payload.
        job['payload']=db.encode({'ref_id':'other'})
        self.assertEqual(media.finish(job,result={},analysis_result=publication(job)), 'completed')
        self.assertEqual(self.states(job),{'original':('analyzed',job['id']),'other':('analyzing',job['id'])})
        with db.tx() as cur:
            cur.execute('EXPLAIN FORMAT=JSON UPDATE reference_candidates SET state=%s,mtime=NOW(6) WHERE conversation_id=%s AND ref_id=%s AND analysis_job_id=%s AND is_deleted=0',
                        ('analyzed',cid,'original',job['id']))
            plan=json.loads(next(iter(cur.fetchone().values())))
            self.assertIn('uk_reference_candidate',json.dumps(plan))
            cur.execute('EXPLAIN ANALYZE SELECT pk_id FROM reference_candidates WHERE conversation_id=%s AND ref_id=%s AND analysis_job_id=%s AND is_deleted=0',(cid,'original',job['id']))
            actual='\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
            self.assertIn('rows=1 loops=1',actual)
            self.assertTrue(all(int(n)<=1 for n in re.findall(r'actual time=[^\n]*?rows=(\d+)',actual)),actual)
        self.sql_plans={'reference_update':plan,'reference_actual':actual}

    @research_evidence({'media.finish':1})
    def test_asset_only_completion_does_not_settle_an_unrelated_reference(self):
        job=self.analysis(asset_only=True);before=self.states(job)
        self.assertEqual(media.finish(job,result={},analysis_result=publication(job)), 'completed')
        self.assertEqual(self.states(job),before)

    @research_evidence({'media.finish':1,'media.cancel':1})
    def test_cancelled_late_completion_cannot_settle_reference_rebound_to_new_job(self):
        job=self.analysis();new_job=db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE reference_candidates SET analysis_job_id=%s WHERE conversation_id=%s AND ref_id=%s',(new_job,job['conversation_id'],'original'))
            self.assertEqual(media.cancel(cur,job['conversation_id'],job['id']),'cancelling')
        self.assertEqual(media.finish(job,result={}), 'cancelled')
        self.assertEqual(self.states(job),{'original':('analyzing',new_job),'other':('analyzing',job['id'])})
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='media' LIMIT 2",(job['conversation_id'],))
            notifications=cur.fetchall();self.assertEqual(len(notifications),1)
            notice=db.decode(notifications[0]['payload'])
            self.assertEqual((notice['job_id'],notice['status']),(job['id'],'cancelled'))
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 2',(job['conversation_id'],))
            self.assertEqual(cur.fetchall(),[{'id':job['id']}])
            cur.execute('SELECT group_id FROM research_selection_groups WHERE conversation_id=%s LIMIT 1',(job['conversation_id'],))
            self.assertFalse(cur.fetchall())

    @research_evidence({'media.cancel':2})
    def test_queued_cancel_settles_only_original_reference_and_asset_only_skips(self):
        job=self.analysis(running=False)
        with db.tx() as cur:self.assertEqual(media.cancel(cur,job['conversation_id'],job['id']),'cancelled')
        self.assertEqual(self.states(job),{'original':('available',None),'other':('analyzing',job['id'])})
        attachment=self.analysis(running=False,asset_only=True);before=self.states(attachment)
        with db.tx() as cur:self.assertEqual(media.cancel(cur,attachment['conversation_id'],attachment['id']),'cancelled')
        self.assertEqual(self.states(attachment),before)

    @research_evidence({'research._matching':1,'deletion.process_one':2})
    def test_64_token_lookup_and_maximum_deletion_pages_do_not_scan_retained_history(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,turn_id FROM media_jobs WHERE id=%s',(jid,));job=cur.fetchone()
        cid=job['conversation_id'];tokens=['research_img:'+format(i+1,'012x') for i in range(64)]
        groups=[db.ident() for _ in range(128)]
        for start in range(0,128,32):
            with db.tx() as cur:
                cur.executemany("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','pending')",[(g,cid,db.ident(),job['turn_id']) for g in groups[start:start+32]])
                cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token) VALUES(%s,%s,%s)',[(cid,g,t) for g in groups[start:start+32] for t in tokens[:12]])
        for start in range(0,10000,500):
            old=[db.ident() for _ in range(500)]
            with db.tx() as cur:
                cur.executemany("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','selected')",[(g,cid,db.ident(),job['turn_id']) for g in old])
                cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token,usable) VALUES(%s,%s,%s,0)',[(cid,g,tokens[0]) for g in old])
        observed=[];original=pymysql.cursors.DictCursor.execute
        def capture(cursor,sql,args=None):
            if sql.startswith('SELECT') and 'FORCE INDEX(idx_research_' in sql:
                original(cursor,'EXPLAIN ANALYZE '+sql,args)
                actual='\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                observed.append((sql,actual))
            return original(cursor,sql,args)
        with patch.object(pymysql.cursors.DictCursor,'execute',capture):
            with db.tx() as cur:
                candidates,selected=research._matching(cur,cid,tokens)
                self.assertEqual((len(candidates),len(selected)),(1536,128))
            for table in ('research_selection_groups','research_selection_candidates'):
                with db.tx() as cur:
                    cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,table_name) VALUES(%s,%s) ON DUPLICATE KEY UPDATE table_name=VALUES(table_name),last_pk=0,state='queued'",(cid,table))
                with patch.dict('os.environ',{'XIAOBAI_CONVERSATION_DELETE_BATCH_SIZE':'5000'}):
                    self.assertTrue(conversation_deletion.process_one())
        self.assertEqual(len(observed),3)
        for index,(sql,actual) in enumerate(observed):
            limit=1536 if index==0 else 5000
            scans=[int(n) for n in re.findall(r'actual time=[^\n]*?rows=(\d+)',actual)]
            self.assertTrue(scans,actual);self.assertLessEqual(max(scans),limit,actual)
            self.assertIn('idx_research_candidate_token' if index==0 else '_page',sql)
        self.sql_plans={'actual_queries':[{'sql':s,'actual':a} for s,a in observed]}


    @research_evidence({'deletion.process_one':2})
    def test_sparse_maximum_delete_updates_only_exact_page_keys_and_preserves_foreign_rows(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,turn_id FROM media_jobs WHERE id=%s',(jid,));job=cur.fetchone()
        cid=job['conversation_id'];foreign=db.ident()
        for start in range(0,10000,500):
            groups=[db.ident() for _ in range(500)]
            with db.tx() as cur:
                cur.executemany("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','selected')",
                                [(group,cid if i%2==0 else foreign,db.ident(),job['turn_id']) for i,group in enumerate(groups,start)])
                cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token,usable) VALUES(%s,%s,%s,0)',
                                [(cid if i%2==0 else foreign,group,'research_img:'+format(i,'012x')) for i,group in enumerate(groups,start)])
        observed=[];original=pymysql.cursors.DictCursor.execute
        def capture(cursor,sql,args=None):
            if sql.startswith('UPDATE research_selection_') and 'FORCE INDEX(PRIMARY)' in sql:
                original(cursor,'EXPLAIN FORMAT=JSON '+sql,args)
                plan=json.loads(next(iter(cursor.fetchone().values())))
                table=plan['query_block']['table']
                self.assertEqual((table['access_type'],table['key']),('range','PRIMARY'))
                selected='SELECT id FROM '+sql.split(' SET ',1)[0].removeprefix('UPDATE ')+' WHERE '+sql.split(' WHERE ',1)[1]
                original(cursor,'EXPLAIN ANALYZE '+selected,args)
                actual='\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                scans=[int(n) for n in re.findall(r'actual time=[^\n]*?rows=(\d+)',actual)]
                self.assertTrue(scans,actual);self.assertLessEqual(max(scans),5000,actual)
                observed.append({'sql':sql,'plan':plan,'actual':actual})
            return original(cursor,sql,args)
        for table in ('research_selection_groups','research_selection_candidates'):
            with db.tx() as cur:
                cur.execute('SELECT id,is_deleted,mtime FROM '+table+' WHERE conversation_id=%s ORDER BY id LIMIT 5001',(foreign,))
                original_foreign=cur.fetchall();self.assertEqual(len(original_foreign),5000)
                cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,table_name) VALUES(%s,%s) ON DUPLICATE KEY UPDATE table_name=VALUES(table_name),last_pk=0,state='queued'",(cid,table))
            with patch.object(pymysql.cursors.DictCursor,'execute',capture), patch.dict('os.environ',{'XIAOBAI_CONVERSATION_DELETE_BATCH_SIZE':'5000'}):
                self.assertTrue(conversation_deletion.process_one())
            with db.tx() as cur:
                cur.execute('SELECT id,is_deleted,mtime FROM '+table+' WHERE conversation_id=%s ORDER BY id LIMIT 5001',(foreign,))
                self.assertEqual(cur.fetchall(),original_foreign)
                cur.execute('SELECT id FROM '+table+' WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 1',(cid,))
                self.assertFalse(cur.fetchall())
        self.assertEqual(len(observed),2)
        self.sql_plans={'sparse_delete':observed}


    @research_evidence({'deletion.process_one':2})
    def test_existing_asset_batch_handles_unsorted_keys_empty_page_and_foreign_holes(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s',(jid,));cid=cur.fetchone()['conversation_id']
            foreign=db.ident()
            cur.executemany("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,'image/png','{}')",
                            [(db.ident(),cid if i%2==0 else foreign,str(i)) for i in range(6)])
            cur.execute('SELECT pk_id,is_deleted,mtime FROM assets WHERE conversation_id=%s ORDER BY pk_id LIMIT 4',(foreign,));untouched=cur.fetchall()
            cur.execute('SELECT pk_id FROM assets WHERE conversation_id=%s ORDER BY pk_id LIMIT 4',(cid,));ids=[r['pk_id'] for r in cur.fetchall()]
            cur.execute("INSERT INTO conversation_deletion_jobs(conversation_id,table_name) VALUES(%s,'assets')",(cid,))
        original=pymysql.cursors.DictCursor.execute;updates=[]
        def capture(cursor,sql,args=None):
            if sql.startswith('UPDATE assets FORCE INDEX(PRIMARY)'):
                self.assertEqual(tuple(args[:2]),(min(ids),max(ids)))
                self.assertEqual(list(args[2:]),list(reversed(ids)))
                original(cursor,'EXPLAIN FORMAT=JSON '+sql,args)
                plan=json.loads(next(iter(cursor.fetchone().values())))
                self.assertEqual(plan['query_block']['table']['key'],'PRIMARY')
                updates.append(plan)
            result=original(cursor,sql,args)
            if sql.startswith('SELECT pk_id AS pk FROM assets '):cursor._rows=tuple(reversed(cursor._rows))
            return result
        with patch.object(pymysql.cursors.DictCursor,'execute',capture):
            self.assertTrue(conversation_deletion.process_one())
            with db.tx() as cur:
                cur.execute('SELECT last_pk FROM conversation_deletion_jobs WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone()['last_pk'],max(ids))
            self.assertTrue(conversation_deletion.process_one())
        self.assertEqual(len(updates),1,'Empty second page must not issue another asset UPDATE')
        with db.tx() as cur:
            cur.execute('SELECT pk_id,is_deleted,mtime FROM assets WHERE conversation_id=%s ORDER BY pk_id LIMIT 4',(foreign,))
            self.assertEqual(cur.fetchall(),untouched)
            cur.execute('SELECT is_deleted FROM assets WHERE conversation_id=%s LIMIT 4',(cid,))
            self.assertEqual(cur.fetchall(),[{'is_deleted':1}]*3)
        self.sql_plans={'asset_update':updates}

    @research_evidence({'deletion._release_material_batch':5})
    def test_material_reference_batches_bound_scans_preserve_counts_and_rollback(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s',(jid,));cid=cur.fetchone()['conversation_id']
        foreign=db.ident();selected=list(range(1,10001,2));observed=[]
        for start in range(1,10001,500):
            with db.tx() as cur:
                cur.executemany('INSERT INTO material_version_usage(item_id,item_version,active_count,retained_count) VALUES(%s,1,1,1)',[(i,) for i in range(start,start+500)])
                cur.executemany("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version) VALUES('media',%s,%s,%s,1)",[(db.ident(),cid if i%2 else foreign,i) for i in range(start,start+500)])
                cur.executemany('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',[(cid if i%2 else foreign,i) for i in range(start,start+500)])
        original=pymysql.cursors.DictCursor.execute
        def capture(cursor,sql,args=None):
            if ' FORCE INDEX(PRIMARY) ' in sql and any('FROM '+t+' ' in sql or 'UPDATE '+t+' ' in sql for t in ('material_task_refs','conversation_material_refs')):
                original(cursor,'EXPLAIN FORMAT=JSON '+sql,args)
                plan=json.loads(next(iter(cursor.fetchone().values())))
                def plan_tables(node):
                    if isinstance(node,dict):
                        if 'table_name' in node:yield node
                        for child in node.values():yield from plan_tables(child)
                    elif isinstance(node,list):
                        for child in node:yield from plan_tables(child)
                tables=list(plan_tables(plan));self.assertEqual(len(tables),1)
                table=tables[0];self.assertEqual(table['access_type'],'range')
                # UPDATE and lock SELECT both use exact PRIMARY ranges. An
                # already-deleted retry may optimize to an empty range.
                self.assertEqual(table['key'],'PRIMARY')
                select=sql if sql.startswith('SELECT') else 'SELECT id FROM '+sql.split(' SET ',1)[0].removeprefix('UPDATE ')+' WHERE '+sql.split(' WHERE ',1)[1]
                original(cursor,'EXPLAIN ANALYZE '+select,args)
                actual='\n'.join(str(next(iter(row.values()))) for row in cursor.fetchall())
                scans=[int(n) for n in re.findall(r'actual time=[^\n]*?rows=(\d+)',actual)]
                self.assertTrue(scans,actual);self.assertLessEqual(max(scans),5000,actual)
                observed.append({'sql':sql,'plan':plan,'actual':actual})
            return original(cursor,sql,args)
        def release(table,ids):
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                conversation_deletion._release_material_batch(cur,table,ids)
        with patch.object(pymysql.cursors.DictCursor,'execute',capture):
            with self.assertRaisesRegex(RuntimeError,'rollback after release'):
                with db.tx() as cur:
                    cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                    conversation_deletion._release_material_batch(cur,'material_task_refs',list(reversed(selected)))
                    raise RuntimeError('rollback after release')
            with db.tx() as cur:
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=1 AND item_version=1')
                self.assertEqual(cur.fetchone(),{'active_count':1,'retained_count':1})
                cur.execute('SELECT is_deleted FROM material_task_refs WHERE id=1');self.assertEqual(cur.fetchone()['is_deleted'],0)
            release('material_task_refs',list(reversed(selected)))
            release('material_task_refs',selected) # Already archived: no decrement twice.
            release('conversation_material_refs',list(reversed(selected)))
            count=len(observed);release('material_task_refs',[]);self.assertEqual(len(observed),count)
        with db.tx() as cur:
            cur.execute('SELECT item_id,active_count,retained_count FROM material_version_usage ORDER BY item_id LIMIT 10001')
            counters=cur.fetchall();self.assertEqual(len(counters),10000)
            self.assertTrue(all(row['active_count']==row['retained_count']==(0 if row['item_id']%2 else 1) for row in counters))
            for table in ('material_task_refs','conversation_material_refs'):
                cur.execute('SELECT id,is_deleted FROM '+table+' ORDER BY id LIMIT 10001')
                self.assertTrue(all(row['is_deleted']==row['id']%2 for row in cur.fetchall()))
        self.sql_plans={'material_batches':observed}


if __name__=='__main__':unittest.main()
