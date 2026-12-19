"""Owned real SQL, immutable storage children and HTTP model-boundary checks."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
from pathlib import Path
import tempfile
from time import monotonic
from unittest.mock import patch

import check_real_machine_expansion as lab
from todos_context_evidence import context_calls
import check_director_model_relay as relay_fixture
from shared import db, director_context, storyboard_storage, workspace_projection
from shared.errors import OperationError
from shared.objects import ObjectStore
from tools import Tools


class WorkingMemoryRestore(lab.RealMySQL):
    relay = relay_fixture.DirectorModelRelay.relay
    call = relay_fixture.DirectorModelRelay.call

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='memory-restore-'))
        self.root = Path(directory)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':'', 'XIAOBAI_BOS_BUCKET':''}))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.uid, self.cid, self.tid, self.lease = self.conversation(lease=True)
        self.raw_turn(self.uid, self.cid, self.tid, status='running')
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (self.tid, self.cid))
        self.run = 'owned-run'
        self.publish(1)
        # The worker's original claim deliberately has no active_run. Refresh
        # must observe SQL, including an existing plan before its first tool.
        self.tool = self.new_tools()

    def new_tools(self):
        root = self.root / ('worker-' + db.ident())
        root.mkdir()
        return Tools({'id':self.cid, 'lease':self.lease}, {'id':self.tid}, root, store=self.store)

    def publish(self, version, *, run=None, rollback=False):
        run = run or self.run
        state = {'run_id':run, 'plan_version':version, 'phase':'PLAN',
                 'video_shots':[{'shot_id':'shot_01','duration_sec':8,
                                 'status':'completed' if version>1 else 'pending'}]}
        path = self.root / 'committed.json'
        path.write_text(json.dumps(state))
        ref = self.store.put(path)
        name = f'runs/{run}/run_state.json'
        with db.connect() as connection, connection.cursor() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s', (self.cid,))
            manifest = db.decode(cur.fetchone()['workspace'])
            manifest[name] = ref
            cur.execute('UPDATE conversations SET active_run=%s,workspace=%s WHERE id=%s',
                        (run, db.encode(manifest), self.cid))
            workspace_projection.replace(cur, self.cid, manifest)
            if rollback:
                connection.rollback()
            else:
                connection.commit()
        return ref

    def refresh(self, tool=None):
        return (tool or self.tool).context_memory(self.tid, deadline=monotonic()+15)

    def writer_fixture(self, *, mode='video', storyboard=True, status='completed', cid=None):
        task_id = db.ident()
        path = self.root / ('writer-'+task_id+'.json')
        path.write_text(json.dumps({'task_id':task_id,'artifact_version':1,
            'context_bundle':{'production_mode':mode,'needs_storyboard':storyboard,
                              'private_brief':'DO_NOT_COPY_USER_TEXT'},'messages':['DO_NOT_COPY_HISTORY']}))
        ref = self.store.put(path)
        with db.tx() as cur:
            cur.execute('INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,revision,artifact_version,'
                'effective_settings,session_ref,content_hash) VALUES(%s,%s,%s,1,1,%s,%s,%s)',
                (task_id,cid or self.cid,status,'{}',db.encode(ref),'a'*64))
            director_context.select_writer(cur,cid or self.cid,task_id)
        return task_id, ref

    @context_calls(3, focuses=1)
    def test_explicit_writer_focus_survives_restart_and_clear_does_not_resurrect_history(self):
        from shared import scriptwriters
        first,_=self.writer_fixture()
        second,_=self.writer_fixture()
        scriptwriters.focus(self.cid,self.tid,self.lease,first,1)
        text=self.refresh(self.new_tools())
        self.assertIn(first,text)
        self.assertNotIn(second,text)
        with db.connect() as conn,conn.cursor() as cur:
            director_context.clear_writer(cur,self.cid)
            conn.rollback()
        self.assertIn(first,self.refresh())
        with db.tx() as cur:
            director_context.clear_writer(cur,self.cid)
        self.assertNotIn('SCRIPT_WRITER',self.refresh(self.new_tools()))

    @context_calls(1, focuses=3)
    def test_invalid_writer_focus_cannot_replace_original_pointer(self):
        from shared import scriptwriters
        first,_=self.writer_fixture()
        _,other,_,_=self.conversation()
        foreign,_=self.writer_fixture(cid=other)
        with self.assertRaises(OperationError):
            scriptwriters.focus(self.cid,self.tid,self.lease,foreign,1)
        with self.assertRaises(OperationError):
            scriptwriters.focus(self.cid,self.tid,self.lease,first,2)
        with self.assertRaises(db.LeaseLost):
            scriptwriters.focus(self.cid,self.tid,db.ident(),first,1)
        self.assertIn(first,self.refresh())

    @context_calls(0, focuses=1)
    def test_deleted_conversation_rejects_focus_and_archives_pointer_without_touching_other_owner(self):
        from shared import conversation_deletion, scriptwriters, reference_dispatch
        current,_=self.writer_fixture()
        _,other,other_turn,other_lease=self.conversation(lease=True)
        removed,_=self.writer_fixture(cid=other)
        with db.tx() as cur:
            reference_dispatch.accepted(cur,other,'deleted-reference',db.ident())
            from shared.catalog_selection import remember_search
            remember_search(cur,other,{'results':[{'entity_type':'character','id':'deleted-character'}]})
            cur.executemany('INSERT INTO design_review_states(conversation_id,run_id,target_id,base_hash,content_hash) '
                "VALUES(%s,'run','design',%s,%s)",[(cid,'a'*64,'b'*64) for cid in (self.cid,other)])
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(other,))
            conversation_deletion.enqueue(cur,other)
        with self.assertRaises(db.LeaseLost):
            scriptwriters.focus(other,other_turn,other_lease,removed,1)
        for _ in range(2*len(conversation_deletion.TABLES)+10):
            if not conversation_deletion.process_one():
                break
        else:
            self.fail('Bounded deletion did not converge')
        self.assertFalse(conversation_deletion.process_one())
        with db.connect() as conn,conn.cursor() as cur:
            cur.execute('SELECT writer_task_id,is_deleted FROM director_context_state WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone(),{'writer_task_id':removed,'is_deleted':1})
            cur.execute('SELECT state,is_deleted FROM reference_analysis_dispatches WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone(),{'state':'attempted','is_deleted':1})
            cur.execute('SELECT state,is_deleted FROM catalog_character_selections WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone(),{'state':'pending','is_deleted':1})
            cur.execute('SELECT state,is_deleted FROM design_review_states WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone(),{'state':'pending','is_deleted':1})
            cur.execute('SELECT state,is_deleted FROM design_review_states WHERE conversation_id=%s',(self.cid,))
            self.assertEqual(cur.fetchone(),{'state':'pending','is_deleted':0})
            cur.execute('SELECT state FROM conversation_deletion_jobs WHERE conversation_id=%s',(other,))
            self.assertEqual(cur.fetchone()['state'],'done')
            cur.execute('SELECT writer_task_id,is_deleted FROM director_context_state WHERE conversation_id=%s',(self.cid,))
            self.assertEqual(cur.fetchone(),{'writer_task_id':current,'is_deleted':0})

    @context_calls(5)
    def test_writer_tail_without_plan_cache_confirmation_and_changed_session(self):
        task_id, ref = self.writer_fixture()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET active_run=NULL WHERE id=%s',(self.cid,))
        text = self.refresh()
        self.assertIn('script_task_id='+task_id,text)
        self.assertIn('本稿未确认',text)
        self.assertNotIn('DO_NOT_COPY',text)
        with patch.object(storyboard_storage,'run',side_effect=AssertionError('cached writer downloaded')):
            with db.tx() as cur:
                cur.execute('UPDATE scriptwriter_tasks SET confirmed_artifact_version=1,confirmed_hash=content_hash,'
                    'confirmation_gate_id=%s WHERE task_id=%s',(db.ident(),task_id))
            self.assertIn('委派分镜',self.refresh())
            with db.tx() as cur:
                cur.execute("UPDATE scriptwriter_tasks SET status='input-required' WHERE task_id=%s",(task_id,))
            self.assertIn('恢复问题',self.refresh())
        path = self.root/'changed-writer.json'
        path.write_text(json.dumps({'task_id':task_id,'artifact_version':2,
            'context_bundle':{'production_mode':'video','needs_storyboard':False}}))
        new_ref = self.store.put(path)
        with db.tx() as cur:
            cur.execute("UPDATE scriptwriter_tasks SET status='completed',artifact_version=2,session_ref=%s,"
                'confirmed_artifact_version=2 WHERE task_id=%s',(db.encode(new_ref),task_id))
        self.assertIn('直接立项',self.refresh())
        self.assertIn('script_version=2',self.refresh(self.new_tools()))
        self.assertNotEqual(ref,new_ref)

    @context_calls(3)
    def test_writer_wrong_object_identity_blocks_model_and_clears_cache(self):
        task_id, _ = self.writer_fixture()
        self.refresh()
        path = self.root/'wrong-writer.json'
        path.write_text(json.dumps({'task_id':db.ident(),'artifact_version':1,'context_bundle':{}}))
        ref = self.store.put(path)
        with db.tx() as cur:
            cur.execute('UPDATE scriptwriter_tasks SET session_ref=%s WHERE task_id=%s',(db.encode(ref),task_id))
        with self.assertRaisesRegex(ValueError,'identity mismatch'):
            self.refresh()
        self.assertEqual(self.tool.memory.read(),'')
        with db.tx() as cur:
            cur.execute('UPDATE scriptwriter_tasks SET is_deleted=1 WHERE task_id=%s',(task_id,))
            director_context.clear_writer(cur,self.cid)
        self.assertIn('owned-run',self.refresh())
        self.assertNotIn('SCRIPT_WRITER',self.tool.memory.read())

    @context_calls(3)
    def test_pending_groups_cards_expiry_commit_rollback_and_owner_isolation(self):
        group, gate = db.ident(),db.ident()
        _, foreign, _, _ = self.conversation()
        self.writer_fixture(cid=foreign)
        with db.tx() as cur:
            cur.execute('INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,'
                'discovery_turn_id,modality,purpose) VALUES(%s,%s,%s,%s,%s,%s)',
                (group,self.cid,db.ident(),self.tid,'image','character_reference'))
            cur.execute('INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,content,'
                'workspace_version,expires_at) VALUES(%s,%s,%s,%s,%s,%s,NOW(6)-INTERVAL 1 SECOND)',
                (gate,self.cid,self.tid,gate,db.encode({'gate_type':'reference_select','media_modality':'image',
                    'text':'DO_NOT_COPY_GATE_BODY'}),'a'*64))
        text = self.refresh()
        self.assertIn(group,text)
        self.assertIn('state=expired',text)
        self.assertNotIn('DO_NOT_COPY',text)
        self.assertNotIn('SCRIPT_WRITER',text)
        with db.connect() as connection, connection.cursor() as cur:
            cur.execute("UPDATE research_selection_groups SET state='selected' WHERE group_id=%s",(group,))
            connection.rollback()
        self.assertIn(group,self.refresh())
        with db.tx() as cur:
            cur.execute("UPDATE research_selection_groups SET state='selected' WHERE group_id=%s",(group,))
            cur.execute("UPDATE interaction_gates SET state='confirmed' WHERE gate_id=%s",(gate,))
        self.assertNotIn('PENDING_GATES',self.refresh())

    def analysis_fixture(self, job_id, *, cid=None, revision=1, artifact=0):
        task_id = db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO video_analysis_tasks(task_id,conversation_id,owner_id,revision,current_job_id,'
                'source,effective_settings,model_budget,revision_limit,artifact_revision) '
                "VALUES(%s,%s,%s,%s,%s,%s,'{}',12,32,%s)",
                (task_id,cid or self.cid,self.uid,revision,job_id,db.encode({'ref_id':'ref-owned',
                    'private':'DO_NOT_COPY_SOURCE'}),artifact))
        return task_id

    @context_calls(6)
    def test_analysis_background_changes_unknown_and_terminal_cancel(self):
        job = self.raw_job(self.uid,self.cid,self.tid,kind='reference_analyze')
        task = self.analysis_fixture(job)
        self.assertIn('status=queued',self.refresh())
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='running',phase='analysis' WHERE id=%s",(job,))
        self.assertIn('后台解析中',self.refresh())
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s",(job,))
            cur.execute('UPDATE video_analysis_tasks SET artifact_revision=1 WHERE task_id=%s',(task,))
        text = self.refresh()
        self.assertNotIn('原分析可用',text)
        self.assertNotIn('ACTIVE_JOBS',text)
        self.assertNotIn('DO_NOT_COPY',text)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET active_run=NULL WHERE id=%s',(self.cid,))
        self.assertIn('原分析可用',self.refresh())
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='failed',result=%s WHERE id=%s",
                (db.encode({'error':{'side_effect_state':'unknown','message':'DO_NOT_COPY_ERROR'}}),job))
        self.assertIn('status=unknown',self.refresh())
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='cancelled',result=NULL,cancel_requested=NOW(6) WHERE id=%s",(job,))
        self.assertIn('status=cancelled',self.refresh())

    @context_calls(1)
    def test_analysis_input_required_survives_active_plan_and_worker_restart(self):
        job = self.raw_job(self.uid,self.cid,self.tid,kind='reference_analyze',status='completed',phase='done')
        task = self.analysis_fixture(job)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET result=%s WHERE id=%s',
                (db.encode({'a2a_state':'input-required','summary':'DO_NOT_COPY_SOURCE_TEXT'}),job))
        self.tool = self.new_tools()
        text = self.refresh()
        self.assertIn('status=input-required',text)
        self.assertIn(task,text)
        self.assertIn('请用户补充素材',text)
        self.assertNotIn('原分析可用',text)
        self.assertNotIn('DO_NOT_COPY_SOURCE_TEXT',text)
        self.assertNotIn('ACTIVE_JOBS',text)

    @context_calls(2)
    def test_snapshot_sees_one_commit_even_when_other_worker_publishes_between_queries(self):
        task, _ = self.writer_fixture(status='input-required')
        original = director_context._tasks
        def publish_between(cur,cid,result,check):
            with db.tx() as writer:
                writer.execute("UPDATE scriptwriter_tasks SET status='failed' WHERE task_id=%s",(task,))
            original(cur,cid,result,check)
        with patch.object(director_context,'_tasks',side_effect=publish_between):
            self.assertIn('恢复问题',self.refresh())
        self.assertIn('核对原失败',self.refresh())

    @context_calls(1)
    def test_task_reads_remain_indexed_and_bounded_with_history_and_lowered_admission(self):
        _, foreign, _, _ = self.conversation()
        active = self.raw_job(self.uid,self.cid,self.tid,kind='reference_analyze')
        old = self.analysis_fixture(active)
        terminals = [self.raw_job(self.uid,self.cid,self.tid,kind='reference_analyze',status='completed',phase='completed')
                     for _ in range(63)]
        # Populate distinct task identities and terminal history, plus another
        # conversation. This is a query-plan fixture, not a capacity benchmark.
        writer, _ = self.writer_fixture()
        with db.tx() as cur:
            cur.executemany('INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,effective_settings) '
                "VALUES(%s,%s,'failed','{}')",[(db.ident(),self.cid) for _ in range(31)]+[(db.ident(),foreign) for _ in range(256)])
            cur.execute('UPDATE scriptwriter_tasks SET mtime=NOW(6)+INTERVAL 1 SECOND WHERE task_id=%s',(writer,))
            cur.executemany('INSERT INTO video_analysis_tasks(task_id,conversation_id,owner_id,current_job_id,'
                "source,effective_settings,model_budget,revision_limit) VALUES(%s,%s,%s,%s,'{}','{}',12,32)",
                [(db.ident(),self.cid,self.uid,terminal) for terminal in terminals]+
                [(db.ident(),foreign,self.uid,None) for _ in range(256)])
            cur.executemany('INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,'
                'discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,%s,%s)',
                [(db.ident(),cid,db.ident(),self.tid,'image',state)
                 for cid,state,count in [(self.cid,'pending',128),(self.cid,'selected',512),(foreign,'pending',512)]
                 for _ in range(count)])
            cur.executemany('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) '
                "VALUES(%s,%s,%s,'smoke',%s,%s,'','{}')",[(db.ident(),self.cid,self.run,db.ident(),status)
                    for status in ('approved','pending','invalidated','consumed') for _ in range(8)])
            cur.executemany('INSERT INTO design_review_states(conversation_id,run_id,target_id,base_hash,content_hash,state,is_deleted) '
                'VALUES(%s,%s,%s,%s,%s,%s,%s)',[(cid,self.run,status+'_'+str(i),'a'*64,'a'*64,status,deleted)
                    for cid,status,deleted,count in [(self.cid,'confirmed',1,512),(self.cid,'pending',0,4),
                                                     (foreign,'pending',0,512)] for i in range(count)])
            cur.executemany('INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,content,'
                'workspace_version,expires_at,state) VALUES(%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL 1 HOUR,%s)',
                [(db.ident(),cid,self.tid,db.ident(),'{}','a'*64,state)
                 for cid,state,count in [(self.cid,'pending',1),(self.cid,'confirmed',512),(foreign,'confirmed',512)]
                 for _ in range(count)])
        queries = []
        original = director_context._tasks
        class RecordingCursor:
            def __init__(self,cur): self.cur=cur
            def execute(self,sql,args):
                queries.append((sql,args))
                return self.cur.execute(sql,args)
            def fetchall(self): return self.cur.fetchall()
            def fetchone(self): return self.cur.fetchone()
        def record(cur,cid,result,check): original(RecordingCursor(cur),cid,result,check)
        with patch.object(director_context,'_tasks',side_effect=record), patch.dict(os.environ,
                {'XIAOBAI_SCRIPT_WRITER_TASK_LIMIT':'1','XIAOBAI_VIDEO_ANALYSIS_TASK_LIMIT':'1'}):
            text = self.refresh()
        self.assertIn('task_id='+old,text)
        self.assertIn(writer,text)
        self.assertLessEqual(len(text.encode()),8192)
        self.assertEqual(len(queries),10)
        plans = []
        expected = [('uk_director_context_conversation',1),('uk_scriptwriter_task',1),
                    ('idx_video_analysis_conversation',65),('ix_media_conversation_active',3),
                    ('uk_media_id',64),('idx_research_group_pending',129),('idx_interaction_active',2),
                    ('ix_approval_run_status',12),('idx_design_review_pending',3),('idx_catalog_selection_pending',3)]
        with db.connect() as connection, connection.cursor() as cur:
            for (sql,args),(index,bound) in zip(queries,expected):
                cur.execute('EXPLAIN '+sql,args)
                plan = cur.fetchall()
                indexed=[row for row in plan if row.get('table')=='approvals'] if 'UNION ALL' in sql else plan
                self.assertTrue(indexed,plan)
                for row in indexed:self.assertEqual(row['key'],index,row)
                cur.execute('EXPLAIN ANALYZE '+sql,args)
                actual = cur.fetchone()
                reads = re.findall(r'actual time=[^\n)]*?rows=([\d.e+-]+) loops=(\d+)',next(iter(actual.values())))
                self.assertTrue(reads,actual)
                self.assertTrue(all(float(rows)*int(loops)<=bound for rows,loops in reads),actual)
                plans.append({'query':sql,'estimated':plan,'actual':actual})
        evidence = Path(__file__).resolve().parents[1]/'.data/source-review/memory-task-query-plans.json'
        evidence.write_text(json.dumps(plans,ensure_ascii=False,indent=2,default=str))

    @context_calls(3)
    def test_first_request_and_restart_restore_without_any_run_get(self):
        self.assertEqual(self.tool.memory.read(), '')
        self.assertIn('owned-run v1', self.refresh())
        self.assertFalse((self.tool.root/'runs').exists())
        self.publish(2)
        self.assertIn('shots(1/1)', self.refresh())
        self.assertIn('v2 ', self.refresh(self.new_tools()))

    @context_calls(3)
    def test_unchanged_reference_uses_cache_and_never_reads_unpublished_cli_file(self):
        first = self.refresh()
        path = self.tool.root/'runs'/self.run/'run_state.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'run_id':'UNPUBLISHED','plan_version':999}))
        with patch.object(storyboard_storage, 'run', side_effect=AssertionError('unchanged object downloaded')):
            self.assertEqual(self.refresh(), first)
            self.publish(3, rollback=True)
            self.assertEqual(self.refresh(), first)

    @context_calls(2)
    def test_sql_receipt_and_running_phase_refresh_without_redownloading_plan(self):
        aid=db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) '
                "VALUES(%s,%s,%s,'design',%s,'pending','PRIVATE',%s)",(aid,self.cid,self.run,aid,
                db.encode({'version':6,'domain':'image','shot_ids':['design_01'],'target_hashes':{'design_01':'a'*64}})))
        self.assertIn('status=pending',self.refresh())
        job=self.raw_job(self.uid,self.cid,self.tid,kind='run_generation',status='running',phase='provider_inflight')
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET status='consumed',consumed_job_id=%s WHERE id=%s",(job,aid))
            cur.execute("UPDATE media_jobs SET run_id=%s,generation_domain='image',payload=%s WHERE id=%s",
                (self.run,db.encode({'phase':'design'}),job))
        with patch.object(storyboard_storage,'run',side_effect=AssertionError('unchanged plan downloaded')):
            text=self.refresh()
            self.assertIn('status=consumed',text)
            self.assertIn('original_job='+job,text)
            self.assertIn('[ACTIVE_STAGE] stage=design phase=provider_inflight',text)
            self.assertNotIn('status=approved',text)
            self.assertNotIn('PRIVATE',text)

    @context_calls(3)
    def test_switch_between_existing_runs_with_unchanged_workspace(self):
        self.refresh()
        self.publish(7, run='other-run')
        self.assertIn('other-run v7', self.refresh())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET active_run=%s WHERE id=%s', (self.run, self.cid))
        self.assertIn('owned-run v1', self.refresh())
        self.assertNotIn('other-run', self.tool.memory.read())

    @context_calls(4)
    def test_missing_plan_and_unselected_run_clear_previous_summary(self):
        self.refresh()
        with db.tx() as cur:
            cur.execute('UPDATE conversation_workspace_files SET is_deleted=1 WHERE conversation_id=%s', (self.cid,))
            cur.execute("UPDATE conversations SET workspace='{}' WHERE id=%s", (self.cid,))
        self.assertNotIn('[WORKING_MEMORY',self.refresh())
        self.assertEqual(self.tool.memory.plan_text,'')
        self.publish(2)
        self.assertIn('v2 ', self.refresh())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET active_run=NULL WHERE id=%s', (self.cid,))
        self.assertEqual(self.refresh(), '')

    @context_calls(3)
    def test_corrupt_object_clears_summary_and_does_not_poison_future_recovery(self):
        self.refresh()
        ref = self.publish(2)
        archive = self.store.local / self.store.key(ref)
        original = archive.read_bytes()
        archive.write_bytes(b'x'*len(original))
        with self.assertRaises(OperationError) as caught:
            self.refresh()
        self.assertEqual(caught.exception.failure.code, 'stored_file_corrupt')
        self.assertEqual(self.tool.memory.read(), '')
        archive.write_bytes(original)
        self.assertIn('v2 ', self.refresh())

    @context_calls(3, rejected_input=1)
    def test_expired_lease_and_foreign_input_fail_before_object_read(self):
        self.refresh()
        with patch.object(storyboard_storage, 'run', side_effect=AssertionError('invalid scope downloaded')):
            with self.assertRaises(ValueError):
                self.tool.context_memory(db.ident(), deadline=monotonic()+15)
            with db.tx() as cur:
                cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
            with self.assertRaises(db.LeaseLost):
                self.refresh()
        self.assertEqual(self.tool.memory.read(), '')

    @context_calls(2)
    def test_cancelled_turn_cannot_refresh_cached_or_new_context(self):
        self.refresh()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_cancel_requested=NOW(6) WHERE id=%s', (self.cid,))
        with patch.object(storyboard_storage, 'run', side_effect=AssertionError('cancelled context downloaded')):
            with self.assertRaises(db.LeaseLost):
                self.refresh()
        self.assertEqual(self.tool.memory.read(), '')

    @context_calls(5)
    def test_concurrent_checks_merge_object_download_and_appended_input_shares_cache(self):
        original = storyboard_storage.run
        with patch.object(storyboard_storage, 'run', wraps=original) as transfer:
            with ThreadPoolExecutor(max_workers=4) as pool:
                texts = list(pool.map(lambda _:self.refresh(), range(4)))
            self.assertEqual(len(set(texts)), 1)
            self.assertEqual(transfer.call_count, 1)
            appended = self.tool.add_input({'id':db.ident(),'payload':'{}'})
            self.assertEqual(appended.context_memory(deadline=monotonic()+15), texts[0])
            self.assertEqual(transfer.call_count, 1)

    @context_calls(1, direct=True)
    def test_sql_reference_reads_use_unique_keys_and_return_only_one_reference(self):
        from shared.workspace_projection import path_hash
        with db.connect() as connection, connection.cursor() as cur:
            cur.execute('EXPLAIN SELECT active_run FROM conversations WHERE id=%s AND lease=%s '
                        'AND lease_until>NOW(6) AND director_cancel_requested IS NULL AND is_deleted=0 LIMIT 1',
                        (self.cid, self.lease))
            conversation = cur.fetchone()
            cur.execute('EXPLAIN SELECT path,object_ref FROM conversation_workspace_files '
                        'WHERE conversation_id=%s AND path_hash=%s AND is_deleted=0 LIMIT 1',
                        (self.cid, path_hash(f'runs/{self.run}/run_state.json')))
            file = cur.fetchone()
        for plan in (conversation, file):
            self.assertEqual(plan['type'], 'const')
            self.assertEqual(plan['rows'], 1)
        self.assertEqual(file['key'], 'uk_conversation_workspace_file')
        run, ref = director_context.plan_reference(self.cid, self.lease, deadline=monotonic()+15)
        self.assertEqual(run, self.run)
        self.assertLess(len(db.encode(ref).encode()), 16384)

    @context_calls(4, models=2)
    def test_actual_http_requests_refresh_between_steps_and_preserve_duplicate_fence(self):
        scope = (self.cid, self.lease, self.tid)
        def memory(sid, lease, input_id, *, deadline):
            self.assertEqual((sid,lease), scope[:2])
            return self.tool.context_memory(input_id, deadline=deadline)
        with self.relay(memory=memory, XIAOBAI_DSH_PROXY_TOTAL_SECONDS='15') as (relay, server):
            self.assertEqual(self.call(relay, scope)[0], 200)
            self.assertIn('v1 ', server.calls[0]['body']['messages'][-1]['content'][-1]['text'])
            self.publish(2)
            self.assertEqual(self.call(relay, scope, extra={'system':'next step'})[0], 200)
            self.assertIn('v2 ', server.calls[1]['body']['messages'][-1]['content'][-1]['text'])
            self.publish(3)
            self.assertEqual(self.call(relay, scope, extra={'system':'next step'})[0], 400)
            self.assertEqual(len(server.calls), 2)
            self.assertIn('v3 ', self.tool.memory.read())
            self.assertEqual(self.call(relay, scope, route='/v1/messages/count_tokens')[0], 200)
            self.assertIn('v3 ', server.calls[-1]['body']['messages'][-1]['content'][-1]['text'])
        with db.tx() as cur:
            cur.execute('SELECT state FROM director_model_requests WHERE conversation_id=%s LIMIT 3', (self.cid,))
            self.assertEqual([row['state'] for row in cur.fetchall()], ['completed','completed'])

    @context_calls(1)
    def test_context_failure_creates_no_model_intent_or_upstream_request(self):
        ref = self.publish(2)
        (self.store.local/self.store.key(ref)).unlink()
        def memory(sid, lease, input_id, *, deadline):
            return self.tool.context_memory(input_id, deadline=deadline)
        with self.relay(memory=memory, XIAOBAI_DSH_PROXY_TOTAL_SECONDS='15') as (relay, server):
            status, body, _ = self.call(relay, (self.cid,self.lease,self.tid))
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)['error']['message'], 'director_context_unavailable')
            self.assertEqual(server.calls, [])
        with db.tx() as cur:
            cur.execute('SELECT id FROM director_model_requests WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__':
    import unittest
    unittest.main()
