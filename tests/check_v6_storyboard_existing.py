"""Real SQL, CLI and owned objects; injected model, no paid/provider requests."""
from copy import deepcopy
import json
import shutil
import unittest

import check_real_machine_expansion as lab
import check_v6_storyboard_tools as fixtures
from shared import db, generation_scope, library_paths
from shared.workspace_projection import replace
from v6_process_hooks import storyboard_success


class ExistingStoryboard(lab.RealMySQL):
    setUp = fixtures.StoryboardTools.setUp
    tool = fixtures.StoryboardTools.tool
    workspace = fixtures.StoryboardTools.workspace
    model = fixtures.StoryboardTools.model
    response = fixtures.StoryboardTools.response

    def exercise(self, blueprint):
        with library_paths.bound(self.folder/'templates'):
            plan = self.tool('initial').call('plan_init', {'blueprint':'free_create','topic':'固定教室',
                'script_shots':[{'shot_id':sid,'duration_sec':5,'visual_action':'沿窗向前走',
                                'dialogue_mode':'none','enable_audio':False} for sid in ('shot_01','untouched')]})
            rid = plan.get('run_id') or plan['view']['run_id']
            root = self.folder/'seed-existing'
            self.store.hydrate(self.workspace(),root,portable=True)
            path = root/'runs'/rid/'run_state.json'
            state = json.loads(path.read_text())
            state['blueprint_id'] = blueprint
            state['segments'] = [{'segment_id':'source-segment','blueprint_id':'fixed-template'}]
            source = path.parent/'original.mp4'
            shutil.copyfile(self.media_fixture.clip,source)
            target = state['video_shots'][0]
            target.update(source_clip_local=str(source),requires_source_video=True,
                          generation_mode='原片视觉换角',takes=[{'take_id':'old_v3','version':3,
                              'task_id':'original-paid-task','media_job_id':'original-job','local_path':str(source)}],
                          active_take_index=0,status='completed')
            target['shot_spec']['mode'] = '原片视觉换角'
            untouched = deepcopy(state['video_shots'][1])
            path.write_text(json.dumps(state,ensure_ascii=False,indent=2))
            manifest = self.store.snapshot(root,portable=True,previous=self.workspace())
            with db.tx() as cur:
                cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),self.cid))
                replace(cur,self.cid,manifest)
                prepared=generation_scope.prepare(state,manifest,root)
                generation_scope.sync(cur,self.cid,prepared)
                frozen=generation_scope.freeze(prepared,'video','batch',['shot_01'])
                aid=db.ident()
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                            "VALUES(%s,%s,%s,'batch',%s,'owned consent',%s,'approved')",
                            (aid,self.cid,rid,aid,db.encode(frozen)))
            response=self.response(action='看向窗边再回头')
            response['artifact']['script_shots'][0]['requires_source_video']=True
            with self.model(response):
                task=self.tool('storyboard').call('director_storyboard_a2a',
                    {'action':'create','brief':'仅修订既有 shot_01，保留原片',
                     'context':{'has_source_clips':True}})
            args={'run_id':rid,'stage':'script','payload':{},'storyboard_task_id':task['task_id'],
                  'storyboard_revision':task['revision']}
            result=self.tool('apply').call('plan_patch',args)
            self.assertEqual(result['storyboard']['scope'],{'semantics':'patch_existing','shot_ids':['shot_01']})
            published=self.workspace()
            self.assertEqual(self.tool('replay').call('plan_patch',args),result)
            self.assertEqual(self.workspace(),published)
            destination=self.folder/'verify-existing'
            self.store.hydrate(published,destination,portable=True)
            updated=json.loads((destination/'runs'/rid/'run_state.json').read_text())
            self.assertEqual(updated['video_shots'][1],untouched)
            self.assertEqual(updated['segments'],state['segments'])
            self.assertEqual(updated['video_shots'][0]['takes'],[])
            self.assertEqual(updated['video_shots'][0]['take_version_floor'],3)
            self.assertEqual(updated['video_shots'][0]['source_clip_local'],str(destination/'runs'/rid/'original.mp4'))
            archived=json.loads((destination/updated['storyboard_history']['latest']['path']).read_text())
            self.assertEqual(archived['video_shots'][0]['takes'][0]['task_id'],'original-paid-task')
            self.assertEqual(updated['storyboard_history']['count'],1)
            self.assertEqual((destination/'runs'/rid/'original.mp4').read_bytes(),self.media_fixture.clip.read_bytes())
            with db.tx() as cur:
                cur.execute('SELECT status,scope FROM approvals WHERE id=%s',(aid,))
                approval=cur.fetchone()
                self.assertEqual(approval['status'],'invalidated')
                self.assertEqual(db.decode(approval['scope']),frozen)
                cur.execute('SELECT confirmed_hash FROM creative_plans WHERE conversation_id=%s AND run_id=%s',(self.cid,rid))
                self.assertIsNone(cur.fetchone()['confirmed_hash'])

    @storyboard_success(operations=('plan_init','director_storyboard_a2a','plan_patch','plan_patch'),requests=1)
    def test_template_exact_patch_preserves_source_and_invalidates_original_approval(self):
        self.exercise('fixed-template')

    @storyboard_success(operations=('plan_init','director_storyboard_a2a','plan_patch','plan_patch'),requests=1)
    def test_blend_exact_patch_preserves_segment_and_untouched_shot(self):
        self.exercise('blended_plan')


if __name__ == '__main__':unittest.main(verbosity=2)
