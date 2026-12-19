"""Owned SQL, workspace and actual compiler subprocesses; no paid requests."""
import os
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
import check_source_plan_tools as fixtures
from shared import agent_settings, db, generation_scope, library_paths
from shared.workspace import read_state


from v6_research_hooks import research_evidence


class GenerationSettingsTools(lab.RealMySQL):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_VIDEO_MODEL':'paiwo-v7', 'XIAOBAI_VIDEO_ALLOWED_MODELS':'paiwo-v7,sed2',
            'XIAOBAI_IMAGE_MODEL':'seedream-5.0-pro', 'XIAOBAI_IMAGE_ALLOWED_MODELS':'seedream-5.0-pro'}))
        fixtures.SourcePlanTools.setUp(self)
        self.enterContext(library_paths.bound(self.folder / 'templates'))

    tool = fixtures.SourcePlanTools.tool
    workspace = fixtures.SourcePlanTools.workspace

    def select(self, model, revision=0):
        return agent_settings.save_selection(self.uid, self.cid, 'video', model=model, profile=None,
            expected_revision=revision, request_id=db.ident())

    def init(self):
        tool = self.tool('new-' + db.ident())
        result = tool.call('plan_init', {'blueprint':'free_create', 'topic':'原创教室',
            'script_shots':[{'prompt':'窗前的老师抬头。', 'dialogue':'早上好。'}]})
        rid = result.get('run_id') or result['view']['run_id']
        return tool, rid

    @research_evidence({'tools.plan_init':1, 'tools.plan_patch':1})
    def test_selection_reaches_compiler_and_restart_without_rewriting_existing_plan(self):
        selected = self.select('sed2')
        tool, rid = self.init()
        state = read_state(tool.root, rid)
        self.assertEqual(state['generation_settings']['video'], selected)
        self.assertIn(f'run={rid}', tool.context_memory())
        self.assertEqual(state['video_shots'][0]['adapter_routes']['primary']['model'], 'sed2')
        self.select('paiwo-v7', 1)
        restart = self.tool('restarted')
        restart.call('plan_patch', {'run_id':rid, 'stage':'add_ref_image',
            'payload':{'title':'花瓶', 'prompt':'blue vase'}})
        saved = read_state(restart.root, rid)
        self.assertEqual(saved['generation_settings']['video'], selected)
        self.assertEqual(saved['video_shots'][0]['adapter_routes']['primary']['model'], 'sed2')
        with db.tx() as cur:
            projected = generation_scope.read(cur, self.cid, rid)
        self.assertEqual(projected['targets']['generation_settings']['video'], selected)

    @research_evidence({'tools.plan_init':1, 'tools.refresh_generation_settings':1})
    def test_explicit_refresh_changes_scope_and_invalidates_original_paid_authorization(self):
        self.select('sed2')
        _, rid = self.init()
        with db.tx() as cur:
            original = generation_scope.read(cur, self.cid, rid)
            frozen = generation_scope.freeze(original, 'video', 'smoke', ['shot_01'])
            aid = db.ident()
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                "VALUES(%s,%s,%s,'smoke',%s,'owned consent',%s,'approved')",
                (aid,self.cid,rid,aid,db.encode(frozen)))
        updated = self.select('paiwo-v7', 1)
        tool = self.tool('refresh')
        tool.refresh_generation_settings(rid)
        state = read_state(tool.root, rid)
        self.assertEqual(state['generation_settings']['video'], updated)
        self.assertEqual(state['video_shots'][0]['adapter_routes']['primary']['model'], 'paiwo-v7')
        with db.tx() as cur:
            current = generation_scope.read(cur, self.cid, rid)
            self.assertFalse(generation_scope.matches(current, frozen))
            cur.execute('SELECT status,scope FROM approvals WHERE id=%s', (aid,))
            row = cur.fetchone()
            self.assertEqual(row['status'], 'invalidated')
            self.assertEqual(db.decode(row['scope']), frozen)
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    @research_evidence({'tools.plan_init':1, 'tools.refresh_generation_settings':1, 'tools.run_get':1})
    def test_settings_change_during_refresh_prevents_publication(self):
        self.select('sed2')
        _, rid = self.init()
        self.select('paiwo-v7', 1)
        before = self.workspace()
        tool = self.tool('racing-refresh', lambda:self.select('sed2', 2))
        with self.assertRaisesRegex(ValueError, '设置在编译期间已变化'):
            tool.refresh_generation_settings(rid)
        self.assertEqual(self.workspace(), before)
        committed_version = self.tool('read-committed-memory')
        committed_version.call('run_get', {'run_id':rid})
        self.assertEqual(tool.context_memory(), committed_version.context_memory())


if __name__ == '__main__':unittest.main()
