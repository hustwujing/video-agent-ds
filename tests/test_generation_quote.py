"""Direct director quote on a disposable SQL lease and private local object store."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import check_direct_director as fixtures
import check_priority_dispatch as priority
import direct_sales
from core import orchestrator
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, telemetry
from shared.direct_media import DirectMediaAdapter


class GenerationQuote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        priority.PriorityDispatch.setUpClass.__func__(cls)
        cls.redis_url = cls.url

    restore_environment = classmethod(priority.PriorityDispatch.restore_environment.__func__)
    close_database = fixtures.Director.close_database
    arrange = fixtures.Director.arrange
    publish = fixtures.Director.publish
    tools = fixtures.Director.tools
    not_enqueued = fixtures.Director.not_enqueued

    def setUp(self):
        fixtures.Director.setUp(self)
        self.arrange()
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id': db.ident()}))
        self.context = self.tools()
        self.submit = self.enterContext(patch.object(DirectMediaAdapter, 'submit', side_effect=AssertionError))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.context.root / 'runs'))
        self.data = orchestrator.init_run_plan(
            blueprint_id='free_create', run_id='run', max_shots=1, conversation_id=self.cid,
            generation_settings=self.data['generation_settings'], resolution='480p', enable_audio=False,
            slot_args={'lead': {'name': '蓝蓝', 'adhoc': True, 'appearance': '蓝色机器玩具'}})
        self.sid = self.data['video_shots'][0]['shot_id']
        self.spec = dict(design_id='portrait', prompt='蓝色机器玩具全身', role_tag='蓝蓝',
                         aspect_ratio='1:1', image_resolution='2K')

    def add_design(self):
        self.data = orchestrator.patch_run_stage('run', 'add_ref_image', dict(self.spec, bind_to_shots=[self.sid]))
        self.assertEqual(len(self.data['design_image_stage']), 1)
        self.assertIn('design:portrait', [r.get('stage_ref') for r in self.data['video_shots'][0]['ref_images']])

    def publish_revision(self):
        # Tool validation errors are cached for each director step. Start a new
        # step after publishing an edited plan instead of reusing a stale error.
        self.publish()
        self.context = self.tools()

    def preview(self, phase, target):
        return self.context.call('run_generation', dict(phase=phase, run_id='run', shot_ids=[target], dry_run=True))

    def invalid(self, phase, target, pattern='.+'):
        def attempt():
            with self.assertRaisesRegex(ValueError, pattern), telemetry.bind(
                    error_phase='validation', reason='invalid_target'):
                self.preview(phase, target)

        self.trace.call('run_generation', attempt,
                        lambda _: dict(result_category='invalid_target', submit_count=self.submit.call_count),
                        injection_point='invalid_target')
        self.submit.assert_not_called()

    def observed_quote(self, phase):
        target = self.spec['design_id']
        self.publish_revision()
        original = (self.root / 'recipe.json').read_bytes()
        evidence = self.trace
        with patch.object(direct_sales, 'prepare', wraps=direct_sales.prepare) as prepare:
            quote = evidence.call('run_generation', lambda: self.preview(phase, target),
                                  lambda result: dict(result_category='image_quote', result_count=len(result['items'])))

            def commands():
                prepare.assert_called_once_with(self.context, 'run', dict(phase=phase, run_id='run',
                                                shot_ids=[target], dry_run=True), preview=True)
                self.assertIs(quote['direct'], True)
                self.cli.assert_not_called()
                return {'matched_count': prepare.call_count}

            def dry():
                self.submit.assert_not_called()
                self.not_enqueued()
                self.assertIsNone(quote['expires_at'])
                with db.tx() as cur:
                    cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
                    self.assertIsNone(cur.fetchone())
                    cur.execute('SELECT workspace FROM conversations WHERE id=%s', (self.cid,))
                    ref = db.decode(cur.fetchone()['workspace'])['runs/run/run_state.json']
                self.assertEqual((self.store.local / self.store.key(ref)).read_bytes(), original)
                self.assertEqual((self.root / 'recipe.json').read_bytes(), original)
                return {'submit_count': self.submit.call_count}

            def identity():
                route = self.sale.resolve('image', self.data['generation_settings']['image']['model']).route
                self.assertEqual((quote['model'], quote['provider'], quote['price_version']),
                                 (route.model, route.provider, route.price_version))
                self.assertEqual((quote['domain'], quote['phase']), ('image', phase))
                self.assertEqual([i['id'] for i in quote['items']], [target])
                self.assertEqual(quote['estimated_credits'], '1.0000')
                self.assertEqual(quote['items'][0]['credits'], quote['estimated_credits'])
                self.assertEqual(quote['items'][0]['resolution'], '2048x2048')
                return {'result_count': len(quote['items'])}

            evidence.assertion('dedicated_tools_first', commands)
            evidence.assertion('no_duplicate_side_effects', dry)
            evidence.assertion('original_identity_preserved', identity)
            return quote

    def test_original_character_must_bind_design_before_image_quote(self):
        self.publish_revision()
        self.invalid('design', self.sid)
        for wrong in ({'shot_id':self.sid}, {'shot_ids':[self.sid]},
                      {'shot_ids':[self.sid], 'bind_to_shots':[self.sid]}):
            with self.assertRaisesRegex(ValueError, 'bind_to_shots'):
                orchestrator.patch_run_stage('run', 'add_ref_image', {**self.spec, **wrong})
        self.add_design()
        self.publish_revision()
        self.invalid('design', self.sid)
        self.observed_quote('design')

    def test_old_budget_snapshot_is_recomputed_without_changing_original_plan(self):
        self.add_design()
        self.data['budget'].pop('image_per_task')
        self.data['budget']['rate_per_video_sec'] = 0
        self.data['budget']['estimated_credits'] = 99999
        original = deepcopy(self.data)
        quote = self.observed_quote('design')
        self.assertNotEqual(quote['estimated_credits'], str(original['budget']['estimated_credits']))
        self.assertEqual(self.data, original)

    def test_completed_image_repair_is_priced_as_a_new_image(self):
        self.add_design()
        design = self.data['design_image_stage'][0]
        design['status'] = 'completed'
        orchestrator.save_run_state(self.data)
        self.publish_revision()
        self.invalid('repair', 'portrait', '返修')
        self.data = orchestrator.patch_run_stage('run', 'qc_repair', dict(
            design_id='portrait', issue='外形需要调整', prompt='蓝色方形机器玩具全身'))
        self.assertEqual(self.data['design_image_stage'][0]['status'], 'pending_repair')
        quote = self.observed_quote('repair')
        self.assertEqual(quote['items'][0]['mode'], 'text_to_image')


if __name__ == '__main__':
    unittest.main()
