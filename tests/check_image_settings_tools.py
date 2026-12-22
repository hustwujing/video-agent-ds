"""Owned MySQL, object store and real compiler; no provider submissions."""
from copy import deepcopy
import os
from unittest.mock import patch
import unittest

import check_real_machine_expansion as lab
import check_generation_settings_tools as fixture
from shared import db, generation_scope, script_confirmation, turns, workspace_projection
from shared.errors import Cancelled, OperationError
from shared.workspace import read_state
from v6_research_hooks import OwnedRedis, research_evidence


EXPECTED_ERRORS = {
    'test_missing_reference_blocks_approval_after_settings_resolution': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_missing_reference_blocks_approval_after_settings_resolution',
        'min_count': 2, 'max_count': 2, 'expected_data_by_event': {
            'tool.correction.allowed': {'failed_attempt':1, 'retry_limit':5},
            'tool.end': {'result_count':0}}}],
    'test_video_settings_change_only_selected_shot_and_require_creative_consent': [],
    'test_video_resolution_requotes_without_approval_or_new_job': [],
    'test_video_rejects_target_injection_and_invalid_values_before_compile': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_video_rejects_target_injection_and_invalid_values_before_compile',
        'min_count': 4, 'max_count': 4, 'expected_data': {'result_count': 0}}],
    'test_exact_image_scope_requote_and_wire_settings_survive_cold_worker': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_exact_image_scope_requote_and_wire_settings_survive_cold_worker',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_existing_api_reuses_request_id_and_rejects_owner_or_body_changes': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_existing_api_reuses_request_id_and_rejects_owner_or_body_changes',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_invalid_settings_and_late_consent_change_cannot_publish': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_invalid_settings_and_late_consent_change_cannot_publish',
        'min_count': 4, 'max_count': 4, 'expected_data': {'result_count': 0}}, {
        'code': 'subprocess_nonzero_exit', 'phase': 'execution',
        'injection_point': 'test_invalid_settings_and_late_consent_change_cannot_publish',
        'min_count': 1, 'max_count': 1, 'expected_data': {'exit_code': 1}}],
    'test_expired_lease_and_cancel_after_compile_keep_original_plan': [{
        'code': 'lease_lost', 'phase': 'ownership',
        'injection_point': 'test_expired_lease_and_cancel_after_compile_keep_original_plan',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}, {
        'code': 'cancelled', 'phase': 'cancellation',
        'injection_point': 'test_expired_lease_and_cancel_after_compile_keep_original_plan',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_legacy_pending_normalized_once_before_quote_preserves_original_takes': [],
}


class ImageSettingsTools(OwnedRedis, lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        lab.RealMySQL.setUpClass.__func__(cls)
        try:
            OwnedRedis.setUpClass.__func__(cls)
        except BaseException:
            lab.RealMySQL.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            OwnedRedis.tearDownClass.__func__(cls)
        finally:
            lab.RealMySQL.tearDownClass.__func__(cls)

    def setUp(self):
        fixture.GenerationSettingsTools.setUp(self)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_REDIS_URL': self.redis_url,
            'XIAOBAI_REDIS_PREFIX': 'image-settings:' + db.ident() + ':'}))
    tool = fixture.GenerationSettingsTools.tool
    workspace = fixture.GenerationSettingsTools.workspace
    init = fixture.GenerationSettingsTools.init

    @research_evidence({'tools.plan_init':1, 'tools.request_approval':1})
    def test_missing_reference_blocks_approval_after_settings_resolution(self):
        self.direct_catalog()
        tool = self.tool('missing-video')
        result = tool.call('plan_init', {'blueprint':'free_create', 'topic':'原创教室','resolution':'480p','aspect_ratio':'16:9','enable_audio':False,
            'script_shots':[{'prompt':'窗前的老师抬头。','dialogue':'','dialogue_mode':'none','duration_sec':3,'enable_audio':False,'requires_source_video':True}]})
        rid = result.get('run_id') or result['view']['run_id']
        with db.tx() as cur:
            cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s AND run_id=%s',
                        (self.cid, rid))
        previous = self.workspace()
        with self.assertRaisesRegex(ValueError,'当前路线无法使用这组参考素材'):
            self.tool('missing-cold').call('request_approval', {
                'run_id':rid, 'phase':'smoke', 'shot_ids':['shot_01'], 'summary':'仅试拍'})
        self.assertEqual(self.workspace(), previous)
        with db.tx() as cur:
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
        self.assert_no_submission()

    def direct_catalog(self):
        from shared import direct_channel
        from test_direct_offers import make_offers
        self.enterContext(patch.object(direct_channel, 'current', return_value=make_offers('ark-image','pixverse-v7')))

    def video(self):
        self.direct_catalog()
        tool = self.tool('new-video')
        result = tool.call('plan_init', {'blueprint':'free_create', 'topic':'海边', 'resolution':'480p','aspect_ratio':'16:9','enable_audio':False,
            'script_shots':[{'prompt':action, 'dialogue_mode':'none', 'duration_sec':3, 'enable_audio':False}
                            for action in ('海边浪花飞溅。','海鸥展翅。')]})
        rid = result.get('run_id') or result['view']['run_id']
        state = read_state(tool.root, rid)
        with db.tx() as cur:
            cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s AND run_id=%s',
                        (self.cid, rid))
        card = tool.call('request_approval', {'run_id':rid,'phase':'smoke','shot_ids':['shot_01'],'summary':'试拍'})
        return rid, state, card

    @research_evidence({'tools.plan_init':1, 'tools.request_approval':1, 'tools.plan_patch':1})
    def test_video_settings_change_only_selected_shot_and_require_creative_consent(self):
        rid, before, card = self.video()
        tool = self.tool('video-cold')
        ratio = '9:16' if before['aspect_ratio'] != '9:16' else '16:9'
        self.assertIs(card['quote']['direct'], True)
        tool.call('plan_patch', {'run_id':rid,'stage':'batch','payload':{'operations':[
            {'stage':'budget','payload':{'aspect_ratio':ratio}},
            {'stage':'shot_refs','payload':{'shot_ids':['shot_01'],'duration_sec':10,'enable_audio':True}}]}})
        after = read_state(tool.root, rid)
        self.assertEqual(after['plan_version'],before['plan_version']+1)
        self.assertEqual(after['aspect_ratio'],ratio)
        self.assertEqual([s['duration_sec'] for s in after['video_shots']], [10,3])
        self.assertEqual([s['shot_spec']['audio_enabled'] for s in after['video_shots']], [True,False])
        self.assertEqual([s['adapter_routes']['primary']['params']['sound'] for s in after['video_shots']], [True,False])
        with db.tx() as cur:
            self.assertFalse(script_confirmation.read(cur,self.cid,rid)['script_confirmed'])
            cur.execute('SELECT status FROM approvals WHERE conversation_id=%s LIMIT 2',(self.cid,))
            self.assertEqual(cur.fetchall(),[{'status':'invalidated'}])
        self.assert_no_submission()

    @research_evidence({'tools.plan_init':1, 'tools.request_approval':2, 'tools.plan_patch':2})
    def test_video_resolution_requotes_without_approval_or_new_job(self):
        rid, before, card = self.video()
        resolution = '1080p' if before['resolution'] != '1080p' else '720p'
        self.assertTrue(card['quote']['direct'])
        def set_resolution(value):
            tool = self.tool('resolution-' + value)
            tool.call('plan_patch', {'run_id':rid, 'stage':'batch','payload':{'operations':[
                {'stage':'budget','payload':{'resolution':value}}]}})
            self.assertEqual(read_state(tool.root, rid)['resolution'], value)
        set_resolution(resolution)
        with db.tx() as cur:
            cur.execute('SELECT status FROM approvals WHERE id=%s',(card['approval_id'],))
            self.assertEqual(cur.fetchone()['status'], 'invalidated')
        # No higher-resolution tier is for sale. Requote the restored, verified setting.
        set_resolution(before['resolution'])
        current = self.tool('reprice').call('request_approval', {
            'run_id':rid,'phase':'smoke','shot_ids':['shot_01'],'summary':'重新试拍'})
        self.assertNotEqual(current['approval_id'],card['approval_id'])
        self.assertEqual(current['status'],'pending')
        item, = current['quote']['items']
        self.assertEqual((item['id'],item['duration_sec'],item['enable_audio'],item['resolution']),
                         ('shot_01',3,False,'480p'))
        self.assert_no_submission()

    @research_evidence({'tools.plan_init':1, 'tools.request_approval':1, 'tools.studio_action':4})
    def test_video_rejects_target_injection_and_invalid_values_before_compile(self):
        rid, _, card = self.video()
        previous = self.workspace()
        tool = self.tool('reject')
        with patch.object(tool,'cli',side_effect=AssertionError('invalid input reached compiler')):
            for update in ({'shot_ids':['shot_02']},{'duration_sec':True},{'enable_audio':1},{'resolution':'4k'}):
                with self.assertRaises(ValueError):
                    self.revise(tool,rid,card['approval_id'],**update)
        self.assertEqual(self.workspace(),previous)
        self.assert_no_submission()

    def design(self):
        tool, rid = self.init()
        tool.call('plan_patch', {'run_id': rid, 'stage': 'add_ref_image',
            'payload': {'title': '花瓶', 'prompt': 'blue vase', 'aspect_ratio': '4:3', 'image_resolution': '4K'}})
        state = read_state(tool.root, rid)
        return tool, rid, state['design_image_stage'][-1]['design_id']

    def approval_row(self, rid, target, status='pending'):
        with db.tx() as cur:
            prepared = generation_scope.read(cur, self.cid, rid)
            frozen = generation_scope.freeze(prepared, 'image', 'design', [target])
            aid = db.ident()
            cur.execute('INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) '
                        'VALUES(%s,%s,%s,\'design\',%s,\'owned image consent\',%s,%s)',
                        (aid, self.cid, rid, aid, db.encode(frozen), status))
        return aid, frozen

    def revise(self, tool, rid, aid, **updates):
        return tool.studio_action({'action': 'revise_approval', 'args': {
            'run_id': rid, 'approval_id': aid, 'updates': updates}})

    def assert_no_submission(self):
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 1, 'tools.studio_action': 2})
    def test_exact_image_scope_requote_and_wire_settings_survive_cold_worker(self):
        self.direct_catalog()
        _, rid, target = self.design()
        aid, frozen = self.approval_row(rid, target)
        tool = self.tool('image-settings-cold-worker')
        result = self.revise(tool, rid, aid, aspect_ratio='1:1', image_resolution='2K')
        self.assertNotEqual(result['approval_id'], aid)
        self.assertEqual(result['status'], 'pending')
        self.assertEqual(result['quote']['domain'], 'image')
        self.assertTrue(result['quote']['direct'])
        item, = result['quote']['items']
        self.assertEqual((item['id'],item['aspect_ratio'],item['resolution']), (target,'1:1','2048x2048'))
        with db.tx() as cur:
            current = generation_scope.read(cur, self.cid, rid)
            self.assertFalse(generation_scope.matches(current, frozen))
            cur.execute('SELECT status,scope FROM approvals WHERE id=%s', (aid,))
            row = cur.fetchone()
            self.assertEqual(row['status'], 'invalidated')
            self.assertEqual(db.decode(row['scope']), frozen)
        with self.assertRaisesRegex(ValueError, '确认卡已经失效'):
            self.revise(self.tool('stale-card'), rid, aid, image_resolution='2K')
        self.assert_no_submission()

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 1, 'queue.enqueue': 3})
    def test_existing_api_reuses_request_id_and_rejects_owner_or_body_changes(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.studio import router
        _, rid, target = self.design()
        aid, _ = self.approval_row(rid, target)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[owner] = lambda: self.uid
        request_id = db.ident()
        body = {'request_id': request_id, 'action': 'revise_approval', 'args': {
            'run_id': rid, 'approval_id': aid, 'updates': {'image_resolution': '1K'}}}
        url = '/api/conversations/' + self.cid + '/studio-actions'
        with TestClient(app) as client:
            app.dependency_overrides[owner] = lambda: db.ident()
            self.assertEqual(client.post(url, json=body).status_code, 404)
            app.dependency_overrides[owner] = lambda: self.uid
            accepted = client.post(url, json=body)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            repeated = client.post(url, json=body)
            self.assertEqual(repeated.status_code, 202, repeated.text)
            self.assertEqual(repeated.json(), accepted.json())
            changed = deepcopy(body)
            changed['args']['updates']['image_resolution'] = '4K'
            self.assertEqual(client.post(url, json=changed).status_code, 409)
        with db.tx() as cur:
            cur.execute('SELECT id FROM turns WHERE conversation_id=%s AND dedupe_key=%s LIMIT 2',
                        (self.cid, 'studio:' + request_id))
            self.assertEqual([row['id'] for row in cur.fetchall()], [accepted.json()['turn_id']])
        self.assert_no_submission()

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 1, 'tools.studio_action': 4})
    def test_invalid_settings_and_late_consent_change_cannot_publish(self):
        self.direct_catalog()
        _, rid, target = self.design()
        aid, frozen = self.approval_row(rid, target)
        before = self.workspace()
        for updates in ({'image_resolution': '8K'}, {'design_ids': [target]}, {'resolution': '720p'}):
            with self.subTest(updates=updates), self.assertRaises((ValueError, OperationError)) as rejected:
                self.revise(self.tool('invalid-' + db.ident()), rid, aid, **updates)
            if 'image_resolution' in updates:
                self.assertIsInstance(rejected.exception, OperationError)
                self.assertEqual(rejected.exception.failure.code, 'invalid_input')
                self.assertIn('image_resolution', rejected.exception.failure.message)
            self.assertEqual(self.workspace(), before)
        def decided():
            with db.tx() as cur:
                db.fence(cur, self.cid, self.lease)
                cur.execute("UPDATE approvals SET status='declined' WHERE id=%s", (aid,))
        with self.assertRaisesRegex(ValueError, '确认卡已经失效'):
            self.revise(self.tool('late-decision', decided), rid, aid, image_resolution='1K')
        self.assertEqual(self.workspace(), before)
        with db.tx() as cur:
            self.assertTrue(generation_scope.matches(generation_scope.read(cur, self.cid, rid), frozen))
        self.assert_no_submission()

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 1, 'tools.studio_action': 2})
    def test_expired_lease_and_cancel_after_compile_keep_original_plan(self):
        _, rid, target = self.design()
        aid, _ = self.approval_row(rid, target)
        before = self.workspace()
        for failure in ('expired', 'cancelled'):
            with self.subTest(failure=failure):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s', (self.cid,))
                    cur.execute("UPDATE turns SET status='running',cancel_requested=NULL WHERE id=%s", (self.tid,))
                def interrupt():
                    with db.tx() as cur:
                        if failure == 'expired':
                            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
                        else:
                            turns.cancel(cur, self.cid, self.tid)
                with self.assertRaises(db.LeaseLost if failure == 'expired' else Cancelled):
                    self.revise(self.tool('after-cli-' + failure, interrupt), rid, aid, image_resolution='1K')
                self.assertEqual(self.workspace(), before)
        self.assert_no_submission()

    @research_evidence({'tools.plan_init': 1, 'tools.plan_patch': 1, 'tools.refresh_generation_settings': 2})
    def test_legacy_pending_normalized_once_before_quote_preserves_original_takes(self):
        tool, rid, target = self.design()
        state = read_state(tool.root, rid)
        design = state['design_image_stage'][-1]
        for key in ('image_settings_version', 'aspect_ratio', 'image_resolution', 'image_quality'):
            design.pop(key, None)
        design.update(layer_role='lead', title='老师定妆', prompt='老师穿蓝色外套，背景为教室。')
        completed = {**deepcopy(design), 'design_id': 'owned_completed', 'status': 'completed',
                     'takes': [{'task_id': 'original-task', 'prompt': 'original paid prompt'}]}
        unknown = {**deepcopy(design), 'design_id': 'owned_unknown', 'active_task_id': 'original-unknown'}
        state['design_image_stage'].extend([completed, unknown])
        (tool.root / 'runs' / rid / 'run_state.json').write_text(db.encode(state))
        manifest = self.store.snapshot(tool.root, portable=True)
        prepared = generation_scope.prepare(state, manifest, tool.root)
        with db.tx() as cur:
            db.fence(cur, self.cid, self.lease)
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest), self.cid))
            workspace_projection.replace(cur, self.cid, manifest)
            generation_scope.sync(cur, self.cid, prepared)
            script_confirmation.sync(cur, self.cid, script_confirmation.prepare(state))
        aid, frozen = self.approval_row(rid, target)
        # Explicit model change forces the original plan compiler to refresh pending images.
        fixture.GenerationSettingsTools.select(self, 'sed2')
        fresh = self.tool('normalize-legacy')
        fresh.refresh_generation_settings(rid)
        saved = read_state(fresh.root, rid)
        current = next(item for item in saved['design_image_stage'] if item['design_id'] == target)
        self.assertNotIn('背景为教室', current['prompt'])
        self.assertIn('纯净', current['prompt'])
        self.assertEqual(current['aspect_ratio'], '3:4')
        self.assertEqual(saved['design_image_stage'][-2:], [completed, unknown])
        with db.tx() as cur:
            self.assertFalse(generation_scope.matches(generation_scope.read(cur, self.cid, rid), frozen))
            cur.execute('SELECT status FROM approvals WHERE id=%s', (aid,))
            self.assertEqual(cur.fetchone()['status'], 'invalidated')
        before = self.workspace()
        restarted = self.tool('already-normalized')
        with patch.object(restarted, 'cli', side_effect=AssertionError('unchanged settings cannot recompile')):
            restarted.refresh_generation_settings(rid)
        self.assertEqual(self.workspace(), before)
        self.assert_no_submission()


if __name__ == '__main__': unittest.main()
