"""Offline identity preservation and actual V6 compiler/consent contracts; no providers."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import migrate_v6_source_data as migration
from core import loader, orchestrator
from shared import generation_scope


class OfflinePacing(unittest.TestCase):
    def test_invalid_limits_rejected_before_database_or_object_work(self):
        from shared import db
        for batch,pause in ((0,100),(11,100),(True,100),(1,49),(1,5001),(1,True),(1,100.0)):
            with self.subTest(batch=batch,pause=pause), patch.object(migration,'assert_quiescent') as probe, patch.object(db,'tx') as tx:
                with self.assertRaises(ValueError):
                    migration.apply_receipts(None,None,source_schema='unused',source_ruleset='unused',batch_size=batch,pause_ms=pause)
                probe.assert_not_called();tx.assert_not_called()

    def test_completed_pages_pause_outside_all_transactions(self):
        from contextlib import contextmanager
        from shared import db
        for pause in (50,100,5000):
            active=[];committed=[];sleeps=[]
            rows=[{'pk_id':i,'id':str(i),'workspace_bytes':0,'checkpoint_bytes':0} for i in (1,2)]
            pages=iter([[rows[0]],[rows[1]],[]])
            class Cursor:
                def execute(self,*args):pass
                def fetchall(self):return next(pages)
            @contextmanager
            def transaction():
                active.append(True)
                try:yield Cursor()
                finally:active.pop()
            def prepare(row,*args,**kwargs):
                self.assertFalse(active)
                return {'row':row,'plans':[{}],'preserved_runs':[]}
            def commit(prepared):
                with transaction():committed.append(prepared['row']['id'])
                return True
            def sleep(seconds):
                self.assertFalse(active);sleeps.append((seconds,len(committed)))
            with tempfile.TemporaryDirectory() as folder, patch.object(db,'tx',transaction), \
                 patch.object(migration,'assert_quiescent'), \
                 patch.object(migration,'receipt_evidence',side_effect=lambda page:{row['id']:[] for row in page}), \
                 patch.object(migration,'creative_evidence',side_effect=lambda page:{row['id']:{} for row in page}), \
                 patch.object(migration,'prepare_conversation',side_effect=prepare), \
                 patch.object(migration,'commit_conversation',side_effect=commit), \
                 patch.object(migration.time,'sleep',side_effect=sleep):
                result=migration.apply_receipts(None,Path(folder),source_schema='unused',source_ruleset='unused',batch_size=1,pause_ms=pause)
            self.assertEqual(result['conversations_changed'],2)
            self.assertEqual(sleeps,[(pause/1000,1),(pause/1000,2)])

    def test_failed_page_does_not_pause_or_continue_to_another_page(self):
        from contextlib import contextmanager
        from shared import db
        row={'pk_id':1,'id':'one','workspace_bytes':0,'checkpoint_bytes':0}
        queries=[]
        class Cursor:
            def execute(self,*args):queries.append(args)
            def fetchall(self):return [row]
        @contextmanager
        def transaction():yield Cursor()
        with tempfile.TemporaryDirectory() as folder, patch.object(db,'tx',transaction), \
             patch.object(migration,'assert_quiescent'), \
             patch.object(migration,'receipt_evidence',return_value={'one':[]}), \
             patch.object(migration,'creative_evidence',return_value={'one':{}}), \
             patch.object(migration,'prepare_conversation',return_value={'plans':[{}],'preserved_runs':[]}), \
             patch.object(migration,'commit_conversation',side_effect=RuntimeError('injected CAS conflict')), \
             patch.object(migration.time,'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError,'injected CAS conflict'):
                migration.apply_receipts(None,Path(folder),source_schema='unused',source_ruleset='unused',batch_size=1)
            sleep.assert_not_called();self.assertEqual(len(queries),1)


class HistoricalConversion(unittest.TestCase):
    def setUp(self):
        self.state = {'run_id': 'historical', 'schema_version': 'video_agent.run_state/v1',
                      'shooting_ruleset': 'reviewed-old', 'plan_version': 2,
                      'generation_auth': {'approved_run_id': 'historical', 'scopes': {'video': {'scope': 'batch'}}},
                      'credits_spent': 900, 'video_shots': [{'shot_id': 'shot_01',
                          'shot_state': 'generate', 'duration_sec': 8, 'prompt': 'original',
                          'active_take_index': 0, 'takes': [{'task_id': 'paid-original',
                              'take_id': 'shot_01_v1', 'local_path': 'original.mp4', 'version': 1}]}]}
        self.attempt = {'conversation_id': 'conversation', 'owner_id': 'owner', 'kind': 'video',
                        'item_id': 'shot_01', 'task_id': 'paid-original', 'job_id': 'job-original',
                        'state': 'completed'}

    def convert(self, state=None, rows=None):
        return migration.convert_run_state(state or self.state, rows if rows is not None else [self.attempt],
            conversation_id='conversation', owner_id='owner',
            source_ruleset='reviewed-old', source_schema='video_agent.run_state/v1')

    def test_identity_assets_spend_and_original_consent_preserved(self):
        before = deepcopy(self.state)
        result = self.convert()
        self.assertEqual(self.state, before)
        take = result['video_shots'][0]['takes'][0]
        self.assertEqual({k: v for k, v in take.items() if k != 'media_job_id'}, before['video_shots'][0]['takes'][0])
        self.assertEqual(take['media_job_id'], 'job-original')
        self.assertEqual(result['credits_spent'], 900)
        self.assertTrue(result['generation_auth']['stale'])
        self.assertTrue(result['generation_auth']['scopes']['video']['stale'])
        self.assertEqual(result['v6_migration_history'][0]['generation_auth'], before['generation_auth'])
        again = migration.convert_run_state(result, [self.attempt], conversation_id='conversation', owner_id='owner',
            source_schema=result['schema_version'], source_ruleset=result['shooting_ruleset'])
        self.assertEqual(again, result)

    def test_missing_ambiguous_foreign_and_conflicting_identity_block(self):
        for rows in ([], [self.attempt, {**self.attempt, 'job_id': 'another'}],
                     [{**self.attempt, 'owner_id': 'foreign'}],
                     [{**self.attempt, 'state': 'unknown'}],
                     [{**self.attempt, 'kind': 'image'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.convert(rows=rows)
        self.state['video_shots'][0]['takes'][0]['media_job_id'] = 'wrong'
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            self.convert()

    def test_local_import_not_given_paid_identity_and_cancel_not_reset(self):
        take = self.state['video_shots'][0]['takes'][0]
        del take['task_id']
        self.state['cancel_requested'] = True
        result = self.convert(rows=[])
        self.assertEqual(result['video_shots'][0]['takes'][0], take)
        self.assertTrue(result['cancel_requested'])

    def test_wrong_source_protocol_rejected_without_mutation(self):
        self.state['shooting_ruleset'] = 'unreviewed'
        with self.assertRaisesRegex(ValueError, 'protocol'):
            self.convert()


class StrictCreativeDeclarations(unittest.TestCase):
    def test_missing_shot_creative_fields_are_not_inferred(self):
        from test_v6_template_contract import V6TemplateContract
        manifest = V6TemplateContract().manifest()
        shot = {'shot_id': 'shot_01', 'motion_primitive': '向前走',
                'default_scene_detail': '白色舞台', 'qc_must_keep': ['保持行走方向']}
        for field in ('motion_primitive', 'default_scene_detail', 'qc_must_keep'):
            changed = deepcopy(shot)
            del changed[field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                loader.extract_v3_adaptability(manifest, manifest['slots'], [changed], {})
        for field in ('default_scene_env', 'scene_leak_guards'):
            changed = deepcopy(manifest)
            del changed['world_spec'][field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                loader.extract_v3_adaptability(changed, changed['slots'], [shot], {})


class CompilerConsent(unittest.TestCase):
    def test_real_long_shot_compile_quote_route_and_consent(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(orchestrator, 'RUNS_ROOT', Path(folder)):
            state = orchestrator.init_run_plan(blueprint_id='free_create', run_id='long-shot',
                script_shots=[{'shot_id': 'shot_01', 'duration_sec': 45,
                               'visual_action': '演员从门口走到窗边，保持镜头连续',
                               'beats': [{'t': '0-20s', 'action': '走到窗边'},
                                         {'t': '20-45s', 'action': '望向远处'}]}], _persist=False)
        shot = state['video_shots'][0]
        self.assertEqual(shot['duration_sec'], 45)
        self.assertIn('20-45s', shot['prompt'])
        quote = orchestrator.estimate_plan_credits(state)
        self.assertEqual(quote['full_video_credits'], 45 * quote['rate_per_video_sec'])
        self.assertEqual(shot['adapter_routes']['primary']['params']['duration'], 45)
        frozen = generation_scope.freeze(generation_scope.prepare(state, {}), 'video', 'batch', [shot['shot_id']])
        for key, value in [('duration_sec', 44), ('prompt', 'changed'), ('prefer_route', 'fallback_1')]:
            changed = deepcopy(state)
            changed['video_shots'][0][key] = value
            self.assertFalse(generation_scope.matches(generation_scope.prepare(changed, {}), frozen), key)
        changed = deepcopy(state)
        changed['video_shots'][0]['adapter_routes']['primary']['model'] = 'different-model'
        self.assertFalse(generation_scope.matches(generation_scope.prepare(changed, {}), frozen))

    def test_model_alias_resolves_exact_existing_route(self):
        routes = orchestrator._resolve_video_routes(loader.load_adapter_policy(), '文生视频', 'standard',
                                                     45, '720p', '9:16', '静音')
        self.assertEqual(orchestrator._resolve_prefer_route('pixverse-v7', routes), 'primary')
        tier = orchestrator._resolve_prefer_route('wan3', routes)
        self.assertEqual(routes[tier]['model'], 'wan-3.0-enhanced')
        with self.assertRaises(ValueError):
            orchestrator._resolve_prefer_route('nonexistent-model', routes)


class CatalogSlotProjection(unittest.TestCase):
    def test_empty_search_uses_exact_document_metadata_without_local_library(self):
        from core.catalog import LocalCatalogProvider
        doc = {'entity_type': 'blueprint', 'id': 'bp_fixture', 'title': '演出',
               'aliases': [], 'tags': [], 'trigger_scenarios': [], 'popularity_prior': .8,
               'full_metadata': {'slots': [{'slot_id': 'scene', 'layer_kind': 'environment',
                                            'role_name': '舞台', 'private': 'hidden'}]}}
        result = LocalCatalogProvider(documents=[doc]).search('', ['blueprint'], {}, top_k=1)
        entry = result['results'][0]
        self.assertEqual(entry['ref_token'], 'blueprint:bp_fixture')
        self.assertEqual(entry['slots'], [{'slot_id': 'scene', 'layer_kind': 'environment', 'role_name': '舞台'}])


class FinalV6Protocol(unittest.TestCase):
    def test_retired_v4_backfill_refuses_final_v6(self):
        from scripts import backfill_v4_scripts
        state = {'run_id':'current', 'schema_version':generation_scope.RUN_STATE_SCHEMA,
                 'shooting_ruleset':generation_scope.SHOOTING_RULESET}
        raw = json.dumps(state)
        class Store:
            def get(self, ref, destination):
                destination.write_text(raw)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'run.json'
            with self.assertRaisesRegex(ValueError,'unsupported shooting protocol'):
                backfill_v4_scripts.prepare_file(Store(), {'size':len(raw)}, 'current', path, {})
            self.assertEqual(path.read_text(),raw)

    def test_old_and_incomplete_runtime_states_are_rejected_without_rewrite(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(orchestrator, 'RUNS_ROOT', Path(folder)):
            for schema, ruleset in [('video_agent.run_state/v2', 'ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3'),
                                     ('video_agent.run_state/v6', 'wrong'), (None, None)]:
                state = {'run_id':'legacy', 'schema_version':schema, 'shooting_ruleset':ruleset}
                path = Path(folder) / 'legacy' / 'run_state.json'
                path.parent.mkdir(exist_ok=True)
                path.write_text(json.dumps(state))
                before = path.read_bytes()
                with self.assertRaises(ValueError):orchestrator.load_run_state('legacy')
                with self.assertRaises(ValueError):generation_scope.require_run_protocol(state)
                self.assertEqual(path.read_bytes(), before)

    def test_old_consent_and_old_projection_cannot_be_resigned(self):
        state = {'run_id':'fixture', 'plan_version':1, 'video_shots':[
            {'shot_id':'shot', 'shot_state':'generate', 'prompt':'Original'}]}
        prepared = generation_scope.prepare(state,{})
        frozen = generation_scope.freeze(prepared,'video','batch',['shot'])
        self.assertEqual(frozen['version'],6)
        old = {**frozen,'version':2}
        self.assertFalse(generation_scope.matches(prepared,old))
        del prepared['targets']['scope_protocol']
        with self.assertRaisesRegex(ValueError,'rebuild'):
            generation_scope.freeze(prepared,'video','batch',['shot'])


class StrictRuntimeReceipts(unittest.TestCase):
    def test_unmarked_take_never_causes_sql_fallback_and_foreign_job_is_not_retagged(self):
        from shared import db, generation_receipts
        item = {'shot_id': 'shot', 'takes': [{'task_id': 'original', 'version': 1}]}
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': 'job'}), patch.object(db, 'tx', side_effect=AssertionError('No SQL')):
            self.assertIsNone(generation_receipts.committed_result(item, 'video'))
            with self.assertRaises(ValueError):
                generation_receipts.reuse_completion(item, {'task_id': 'original'})
            item['takes'][0]['media_job_id'] = 'job'
            result = generation_receipts.committed_result(item, 'video')
            self.assertEqual(result['task_id'], 'original')
            self.assertTrue(result['reused'])


@unittest.skipUnless(os.getenv('MYSQL_ROOT_PASSWORD'), 'Requires owned disposable MySQL')
class OfflineReceiptSQL(unittest.TestCase):
    def setUp(self):
        import check_remaining_db_risks as fixtures
        self.fixture_db = fixtures.FinalProtocol()
        self.fixture_db.setUp()
        self.addCleanup(self.fixture_db.tearDown)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        from shared.objects import ObjectStore
        self.store = ObjectStore()
        self.store.bucket = None
        self.store.local = self.root / 'objects'

    def fixture(self):
        from shared import db
        state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1,
                                           run_id='historical', _persist=False)
        state['video_shots'][0].update(takes=[{'task_id': 'paid-original', 'version': 1,
            'take_id': 'shot_01_v1', 'local_path': 'preserved.mp4'}], active_take_index=0)
        source = self.root / 'source.json'
        source.write_text(json.dumps(state))
        manifest = {'runs/historical/run_state.json': self.store.put(source)}
        uid, cid, tid = self.fixture_db.fixture(workspace=manifest)
        job = db.ident()
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET checkpoint=%s,active_run='historical' WHERE id=%s",
                        (db.encode({'session': 'preserved'}), cid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase) "
                        "VALUES(%s,%s,%s,%s,'historical','run_generation',%s,'{}','completed','completed')",
                        (job,cid,uid,tid,job))
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,task_id,state,conversation_id) "
                        "VALUES(%s,'original','video','shot_01','paid-original','completed',%s)", (job,cid))
        return uid, cid, job, manifest

    def apply(self):
        return migration.apply_receipts(self.store, self.root,
            source_schema='video_agent.run_state/v6', source_ruleset=orchestrator.SHOOTING_RULESET, batch_size=2)

    def test_batched_migration_repeat_projection_and_snapshot_restore(self):
        from shared import db, maintenance
        first = self.fixture()
        second = self.fixture()
        with maintenance.offline(test_database=True):
            maintenance.snapshot(self.root / 'backup')
            original = maintenance.data_fingerprints()
            report = self.apply()
            self.assertEqual(report['conversations_changed'], 2)
            self.assertEqual(self.apply()['conversations_changed'], 0)
            with db.tx() as cur:
                for uid, cid, job, manifest in (first, second):
                    cur.execute('SELECT workspace,checkpoint,active_run FROM conversations WHERE id=%s',(cid,))
                    row = cur.fetchone()
                    self.assertEqual(db.decode(row['checkpoint']), {'session': 'preserved'})
                    self.assertEqual(row['active_run'], 'historical')
                    ref = db.decode(row['workspace'])['runs/historical/run_state.json']
                    cur.execute('SELECT object_ref FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,))
                    self.assertEqual(db.decode(cur.fetchone()['object_ref']), ref)
            path = self.root / 'converted.json'
            self.store.get(ref, path)
            self.assertEqual(json.loads(path.read_text())['video_shots'][0]['takes'][0]['media_job_id'], job)
        self.fixture_db.use(self.fixture_db.create_database())
        with maintenance.offline(test_database=True):
            maintenance.restore_into_empty(self.root / 'backup')
            self.assertEqual(maintenance.data_fingerprints(), original)

    def test_cas_and_transaction_rollback_preserve_authority(self):
        from shared import db, maintenance, workspace_projection
        _, cid, _, _ = self.fixture()
        with maintenance.offline(test_database=True):
            with db.tx() as cur:
                cur.execute('SELECT pk_id,id,owner_id,workspace,checkpoint,mtime FROM conversations WHERE id=%s',(cid,))
                row = cur.fetchone()
            evidence = migration.receipt_evidence([row])
            prepared = migration.prepare_conversation(row, evidence[cid], self.store, self.root,
                source_schema='video_agent.run_state/v6', source_ruleset=orchestrator.SHOOTING_RULESET)
            with patch.object(workspace_projection, 'replace', side_effect=RuntimeError('injected rollback')):
                with self.assertRaisesRegex(RuntimeError, 'rollback'):
                    migration.commit_conversation(prepared)
            with db.tx() as cur:
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,))
                self.assertEqual(cur.fetchone()['workspace'],row['workspace'])
                cur.execute("UPDATE conversations SET checkpoint='{}' WHERE id=%s",(cid,))
            with self.assertRaisesRegex(RuntimeError,'CAS'):
                migration.commit_conversation(prepared)

    def test_foreign_job_and_ambiguous_identity_fail_before_workspace_write(self):
        from shared import db, maintenance
        uid, cid, job, manifest = self.fixture()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET owner_id=%s WHERE id=%s',(db.ident(),job))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(ValueError, 'owner'):
                self.apply()
            with db.tx() as cur:
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,))
                self.assertEqual(db.decode(cur.fetchone()['workspace']),manifest)

    def test_old_protocol_invalidates_only_live_consent_and_preserves_consumed_identity(self):
        from shared import db, maintenance, script_confirmation
        uid, cid, job, manifest = self.fixture()
        path = self.root / 'old.json'
        self.store.get(manifest['runs/historical/run_state.json'], path)
        state = json.loads(path.read_text())
        prepared_scope = generation_scope.prepare(state, manifest)
        frozen = generation_scope.freeze(prepared_scope, 'video', 'batch', ['shot_01'])
        frozen['version'] = 2
        state['schema_version'] = 'video_agent.run_state/v2'
        state['shooting_ruleset'] = 'ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3'
        state['cancel_requested'] = True
        path.write_text(json.dumps(state))
        manifest['runs/historical/run_state.json'] = self.store.put(path)
        aid, consumed = db.ident(), db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest),cid))
            script_confirmation.sync(cur,cid,script_confirmation.prepare(state))
            cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s',(cid,))
            for identifier,status,original_job in [(aid,'approved',None),(consumed,'consumed',job)]:
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status,consumed_job_id) "
                            "VALUES(%s,%s,'historical','batch',%s,'fixture',%s,%s,%s)",
                            (identifier,cid,identifier,db.encode(frozen),status,original_job))
        with maintenance.offline(test_database=True):
            migration.apply_receipts(self.store,self.root,source_schema='video_agent.run_state/v2',
                                     source_ruleset='ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3')
            with db.tx() as cur:
                cur.execute('SELECT id,status,scope,consumed_job_id FROM approvals WHERE conversation_id=%s',(cid,))
                rows={row['id']:row for row in cur.fetchall()}
                self.assertEqual(rows[aid]['status'],'invalidated')
                self.assertEqual(rows[consumed]['status'],'consumed')
                self.assertEqual(rows[consumed]['consumed_job_id'],job)
                self.assertEqual(db.decode(rows[consumed]['scope']),frozen)
                old_job = {'id':job,'conversation_id':cid,'run_id':'historical','generation_domain':'video',
                           'payload':db.encode({'approval_id':consumed,'phase':'batch'})}
                with self.assertRaisesRegex(ValueError,'历史已消费'):
                    generation_scope.job_scope(cur,old_job)
                cur.execute('SELECT confirmed_hash FROM creative_plans WHERE conversation_id=%s',(cid,))
                self.assertIsNone(cur.fetchone()['confirmed_hash'])

    def test_restart_after_completed_page_does_not_repeat_or_lose_originals(self):
        from shared import maintenance
        self.fixture();self.fixture()
        original = migration.commit_conversation
        calls=[]
        def fail_second(prepared):
            calls.append(True)
            if len(calls)==2:
                raise RuntimeError('injected process boundary')
            original(prepared)
        with maintenance.offline(test_database=True):
            with patch.object(migration,'commit_conversation',side_effect=fail_second):
                with self.assertRaisesRegex(RuntimeError,'process boundary'):
                    self.apply()
            self.assertEqual(self.apply()['conversations_changed'],1)
            self.assertEqual(self.apply()['conversations_changed'],0)

    def test_all_v6_runs_rebuild_stale_scope_without_reupload_or_reauthorizing_consumed(self):
        from shared import db, maintenance
        _,cid,job,_ = self.fixture()
        with maintenance.offline(test_database=True):
            self.apply()
            with db.tx() as cur:
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,))
                original_workspace = cur.fetchone()['workspace']
                cur.execute('SELECT targets FROM generation_plans WHERE conversation_id=%s',(cid,))
                old = db.decode(cur.fetchone()['targets'])
                old.pop('scope_protocol')
                old.pop('video_inputs')
                cur.execute('UPDATE generation_plans SET targets=%s WHERE conversation_id=%s',(db.encode(old),cid))
            with patch.object(self.store,'put',side_effect=AssertionError('Unchanged run must not reupload')):
                self.assertEqual(self.apply()['conversations_changed'],1)
                self.assertEqual(self.apply()['conversations_changed'],0)
            with db.tx() as cur:
                cur.execute('SELECT targets FROM generation_plans WHERE conversation_id=%s',(cid,))
                targets = db.decode(cur.fetchone()['targets'])
                self.assertEqual(targets['scope_protocol'],6)
                self.assertIn('video_inputs',targets)
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,))
                self.assertEqual(cur.fetchone()['workspace'],original_workspace)

    def test_pre_v3_non_executable_archive_is_preserved_without_current_authority(self):
        from shared import db, maintenance
        state = {'schema_version':'video_agent.run_state/v1', 'run_id':'archive',
                 'video_shots':[{'shot_id':'old_shot','takes':[{'task_id':'historical-provider',
                                'local_path':'original.mp4','version':1}]}]}
        source = self.root / 'archive.json'
        source.write_text(json.dumps(state))
        ref = self.store.put(source)
        uid,cid,tid = self.fixture_db.fixture(workspace={'runs/archive/run_state.json':ref})
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET active_run='archive',checkpoint=%s WHERE id=%s",
                        (db.encode({'original':'retained'}),cid))
        with maintenance.offline(test_database=True):
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance',None)
            with patch.object(self.store,'put',side_effect=AssertionError('Archive must not be rewritten')):
                for _ in range(2):
                    report = self.apply()
                    self.assertEqual(report['conversations_changed'],0)
                    self.assertEqual(report['historical_non_executable_runs_preserved'],1)
            after = maintenance.data_fingerprints()
            after.pop('database_maintenance',None)
            self.assertEqual(before,after)
        restored = self.root / 'archive-restored.json'
        self.store.get(ref,restored)
        self.assertEqual(restored.read_bytes(),source.read_bytes())
        with db.tx() as cur:
            cur.execute('SELECT pk_id,id,owner_id,workspace,checkpoint,mtime FROM conversations WHERE id=%s',(cid,))
            row = cur.fetchone()
        state['plan_version'] = 1
        source.write_text(json.dumps(state))
        row['workspace'] = db.encode({'runs/archive/run_state.json':self.store.put(source)})
        with self.assertRaisesRegex(ValueError,'not explicitly reviewed'):
            migration.prepare_conversation(row,[],self.store,self.root,
                source_schema='video_agent.run_state/v6',source_ruleset=orchestrator.SHOOTING_RULESET)

    def test_original_sql_script_restores_missing_object_metadata_with_cas(self):
        from shared import db, maintenance, script_confirmation
        uid,cid,job,manifest = self.fixture()
        path = self.root / 'old-script.json'
        self.store.get(manifest['runs/historical/run_state.json'],path)
        state = json.loads(path.read_text())
        original = script_confirmation.prepare(state)
        state.pop('script_doc')
        state['schema_version'] = 'video_agent.run_state/v2'
        state['shooting_ruleset'] = 'ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3'
        path.write_text(json.dumps(state))
        original_ref = self.store.put(path)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',
                        (db.encode({'runs/historical/run_state.json':original_ref}),cid))
            script_confirmation.sync(cur,cid,original)
            cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s',(cid,))
        with maintenance.offline(test_database=True):
            with db.tx() as cur:
                cur.execute('SELECT pk_id,id,owner_id,workspace,checkpoint,mtime FROM conversations WHERE id=%s',(cid,))
                row = cur.fetchone()
            evidence = migration.receipt_evidence([row])
            records = migration.creative_evidence([row])
            prepared = migration.prepare_conversation(row,evidence[cid],self.store,self.root,
                source_schema=state['schema_version'],source_ruleset=state['shooting_ruleset'],creative_records=records[cid])
            with db.tx() as cur:
                cur.execute('UPDATE creative_plans SET content_hash=%s WHERE conversation_id=%s',('0'*64,cid))
            with self.assertRaisesRegex(RuntimeError,'creative authority changed'):
                migration.commit_conversation(prepared)
            with db.tx() as cur:
                cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,))
                self.assertEqual(db.decode(cur.fetchone()['workspace']),{'runs/historical/run_state.json':original_ref})
                cur.execute('UPDATE creative_plans SET content_hash=%s WHERE conversation_id=%s',(original['content_hash'],cid))
            # Restoring a hash is another SQL revision, so re-prepare from that exact row.
            records = migration.creative_evidence([row])
            prepared = migration.prepare_conversation(row,evidence[cid],self.store,self.root,
                source_schema=state['schema_version'],source_ruleset=state['shooting_ruleset'],creative_records=records[cid])
            self.assertTrue(migration.commit_conversation(prepared))
            with db.tx() as cur:
                cur.execute('SELECT script_doc,confirmed_hash FROM creative_plans WHERE conversation_id=%s',(cid,))
                current = cur.fetchone()
                self.assertEqual(db.decode(current['script_doc']),original['script_doc'])
                self.assertIsNone(current['confirmed_hash'])
            self.assertEqual(migration.apply_receipts(self.store,self.root,
                source_schema=state['schema_version'],source_ruleset=state['shooting_ruleset'],batch_size=2)['conversations_changed'],0)
        self.store.get(prepared['manifest']['runs/historical/run_state.json'],path)
        converted = json.loads(path.read_text())
        self.assertEqual(script_confirmation.prepare(converted)['content_hash'],original['content_hash'])
        self.assertEqual(converted['video_shots'][0]['takes'][0]['media_job_id'],job)
        self.assertTrue(converted['v6_requires_confirmation'])

    def test_sql_creative_isolation_bounds_and_immutable_candidate_cas(self):
        from shared import db,maintenance,script_confirmation
        _,cid,job,manifest=self.fixture()
        _,foreign,_,_=self.fixture()
        path=self.root/'sql-only.json'
        self.store.get(manifest['runs/historical/run_state.json'],path)
        state=json.loads(path.read_text())
        creative=script_confirmation.prepare(state)
        frozen=generation_scope.freeze(generation_scope.prepare(state,manifest),'video','batch',['shot_01'])
        frozen['version']=2
        state.pop('script_doc')
        state.update(schema_version='video_agent.run_state/v2',shooting_ruleset='reviewed-legacy',cancel_requested=True)
        path.write_text(json.dumps(state));old_ref=self.store.put(path)
        consumed,pending=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',
                        (db.encode({'runs/historical/run_state.json':old_ref}),cid))
            script_confirmation.sync(cur,cid,creative)
            script_confirmation.sync(cur,foreign,{**creative,'script_doc':{**creative['script_doc'],'title':'other owner'}})
            for ident,status,paid in ((consumed,'consumed',job),(pending,'approved',None)):
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status,consumed_job_id) "
                            "VALUES(%s,%s,'historical','batch',%s,'fixture',%s,%s,%s)",
                            (ident,cid,ident,db.encode(frozen),status,paid))
        with maintenance.offline(test_database=True):
            with db.tx() as cur:
                cur.execute('SELECT pk_id,id,owner_id,workspace,checkpoint,mtime FROM conversations WHERE id=%s',(cid,))
                row=cur.fetchone()
                cur.execute('SELECT * FROM approvals WHERE id=%s',(consumed,));original_approval=cur.fetchone()
            evidence=migration.receipt_evidence([row])[cid]
            records=migration.creative_evidence([row])[cid]
            kwargs={'source_schema':state['schema_version'],'source_ruleset':state['shooting_ruleset']}
            variants=[{}, {'historical':{**records['historical'],'conversation_id':foreign}},
                {'historical':{**records['historical'],'run_id':'another-run'}},
                {'historical':{**records['historical'],'plan_version':99}},
                {'historical':{**records['historical'],'content_hash':'0'*64}}]
            with patch.object(self.store,'put',side_effect=AssertionError('Invalid metadata must not upload')):
                for invalid in variants:
                    with self.subTest(fields=list(invalid.get('historical',{}))):
                        with self.assertRaises(ValueError):
                            migration.prepare_conversation(row,evidence,self.store,self.root,creative_records=invalid,**kwargs)
            prepared=migration.prepare_conversation(row,evidence,self.store,self.root,creative_records=records,**kwargs)
            with db.tx() as cur:
                # Even manually retaining mtime/hash/version cannot hide changed SQL bytes.
                cur.execute('UPDATE creative_plans SET script_doc=%s,mtime=mtime '
                            'WHERE conversation_id=%s AND run_id=%s',
                            (db.encode({**creative['script_doc'],'title':'concurrent change'}),cid,'historical'))
            with self.assertRaisesRegex(RuntimeError,'creative authority changed'):
                migration.commit_conversation(prepared)
            with db.tx() as cur:
                cur.execute('UPDATE creative_plans SET script_doc=%s WHERE conversation_id=%s AND run_id=%s',
                            (db.encode(creative['script_doc']),cid,'historical'))
            records=migration.creative_evidence([row])[cid]
            prepared=migration.prepare_conversation(row,evidence,self.store,self.root,creative_records=records,**kwargs)
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            with patch.object(db,'approval_invalidated_events',side_effect=RuntimeError('injected event failure')):
                with self.assertRaisesRegex(RuntimeError,'injected event failure'):
                    migration.commit_conversation(prepared)
            after=maintenance.data_fingerprints();after.pop('database_maintenance',None)
            self.assertEqual(before,after,'Workspace/scope/consent/events must roll back together')
            self.assertTrue(migration.commit_conversation(prepared))
            with db.tx() as cur:
                cur.execute('SELECT * FROM approvals WHERE id=%s',(consumed,))
                self.assertEqual(cur.fetchone(),original_approval)
                cur.execute('SELECT status FROM approvals WHERE id=%s',(pending,))
                self.assertEqual(cur.fetchone()['status'],'invalidated')
                cur.execute("SELECT ref_id FROM conversation_events WHERE conversation_id=%s "
                            "AND kind='approval.invalidated' LIMIT 3",(cid,))
                self.assertEqual(cur.fetchall(),[{'ref_id':pending}])
            self.store.get(prepared['manifest']['runs/historical/run_state.json'],path)
            result=json.loads(path.read_text())
            self.assertTrue(result['cancel_requested'])
            self.assertEqual(result['video_shots'][0]['takes'][0]['media_job_id'],job)
            self.assertEqual(result['script_doc'],creative['script_doc'])
            # Oversized SQL documents are excluded before client transfer.
            with db.tx() as cur:
                cur.execute('UPDATE creative_plans SET script_doc=%s WHERE conversation_id=%s AND run_id=%s',
                            (db.encode({'title':'x'*49153}),cid,'historical'))
            with self.assertRaisesRegex(ValueError,'exceeds migration bound'):
                migration.creative_evidence([row])
            with self.assertRaises(ValueError):migration.creative_evidence([row,row])
            with self.assertRaises(ValueError):migration.creative_evidence([row]*11)

    def test_query_plans_use_existing_identity_indexes(self):
        from shared import db
        _,cid,job,_ = self.fixture()
        conversations=[{'id':cid}]
        for _ in range(9):
            _,other,_=self.fixture_db.fixture()
            conversations.append({'id':other})
        _,unrelated,_=self.fixture_db.fixture()
        with db.tx() as cur:
            rows=[(row['id'],'only',1,'a'*64,db.encode({'title':'selected'})) for row in conversations]
            rows.extend((unrelated,'old_'+str(index),1,'b'*64,db.encode({'title':'unrelated'})) for index in range(1000))
            cur.executemany('INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc) '
                            'VALUES(%s,%s,%s,%s,%s)',rows)
        records=migration.creative_evidence(conversations)
        self.assertEqual(set(records),{row['id'] for row in conversations})
        self.assertTrue(all(set(group)=={'only'} for group in records.values()))
        with db.tx() as cur:
            queries = [
                ('SELECT pk_id,id FROM conversations WHERE pk_id>%s ORDER BY pk_id LIMIT 2',(0,), 'PRIMARY'),
                ('SELECT job_id FROM provider_attempts FORCE INDEX(ix_provider_conversation) WHERE conversation_id IN (%s) AND is_deleted=0 LIMIT 10001',(cid,), 'ix_provider_conversation'),
                ('SELECT id FROM media_jobs WHERE id IN (%s) AND is_deleted=0 LIMIT 100',(job,), 'uk_media_id')]
            for sql,args,key in queries:
                cur.execute('EXPLAIN '+sql,args)
                self.assertEqual(cur.fetchone()['key'],key)
            query=migration.CREATIVE_EVIDENCE_SQL.format(marks=','.join(['%s']*10))
            cur.execute('EXPLAIN '+query,(*[row['id'] for row in conversations],1001))
            plan=cur.fetchone()
            self.assertIn(plan['key'],{'uk_creative_plan','idx_creative_plan_page'})
            self.assertIn(plan['type'],{'range','ref'})
            self.assertLessEqual(plan['rows'],20)
            print('creative_evidence EXPLAIN:',{key:plan[key] for key in ('type','key','key_len','rows','Extra')})
            # More than 100 documents in one selected conversation cannot hide
            # below the total 10-conversation page allowance.
            extra=[(cid,'extra_'+str(index),1,'c'*64,db.encode({'title':'extra'})) for index in range(100)]
            cur.executemany('INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc) '
                            'VALUES(%s,%s,%s,%s,%s)',extra)
        with self.assertRaisesRegex(ValueError,'per conversation exceeds'):
            migration.creative_evidence(conversations)


if __name__ == '__main__':
    unittest.main()
