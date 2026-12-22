"""A text-only direct route must never silently discard a continuation."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from shared import direct_story, generation_scope, workspace
from shared.direct_batch import compile_batch
from test_direct_media_adapters import adapter
from test_direct_story import ROOT, POLICY, state
from test_direct_takes import fixture, update


def story(completed=False):
    data = state()
    files = {}
    child = dict(deepcopy(data['video_shots'][0]), shot_id='child', continue_from_shot='s')
    if completed:
        data, files = update(data, *fixture(data, 'ark-video'))
    data['video_shots'].append(child)
    return data, files


def quote(data, files, ids, price):
    return direct_story.build(data, files, ROOT, run_id='run', phase='batch', shot_ids=ids,
                              owner_id='a'*32, conversation_id='b'*32, route=adapter('ark-video').route,
                              policy_for=price, ttl_seconds=120)


class ContinuationQuote(unittest.TestCase):
    def reject(self, data, files, ids):
        price = Mock(return_value=POLICY)
        original = deepcopy((data, files))
        with patch('shared.direct_media.DirectMediaAdapter.submit', side_effect=AssertionError) as submit, \
                self.assertRaises(ValueError):
            quote(data, files, ids, price)
        price.assert_not_called()
        submit.assert_not_called()
        self.assertEqual((data, files), original)

    def test_missing_pending_or_cyclic_source_rejected_before_pricing(self):
        data, files = story()
        for source in ('s', 'missing', 'child'):
            data['video_shots'][1]['continue_from_shot'] = source
            self.reject(data, files, ['child'])

    def test_same_batch_does_not_charge_parent_if_child_is_unsupported(self):
        data, files = story()
        self.reject(data, files, ['s', 'child'])
        data['video_shots'][0]['status'] = 'failed'
        self.reject(data, files, ['s', 'child'])

    def test_completed_source_cannot_be_downgraded_to_text_only(self):
        data, files = story(completed=True)
        frozen = generation_scope.freeze(generation_scope.prepare(data, files, ROOT), 'video', 'batch', ['child'])
        self.reject(data, files, ['child'])
        self.assertTrue(generation_scope.matches(generation_scope.prepare(data, files, ROOT), frozen))
        data['video_shots'][0]['takes'][0]['task_id'] = 'different'
        self.assertFalse(generation_scope.matches(generation_scope.prepare(data, files, ROOT), frozen))

    def test_source_manifest_and_original_digest_remain_bound(self):
        data, files = story(completed=True)
        name, = workspace.video_names(ROOT, files, data, 's')
        for manifest in ({}, {name:dict(files[name], size=0)}, {name:dict(files[name], sha256='bad')}):
            with self.assertRaises(ValueError):
                workspace.video_names(ROOT, manifest, data, 's')
            self.reject(data, manifest, ['child'])
        prepared = generation_scope.prepare(data, files, ROOT)
        frozen = generation_scope.freeze(prepared, 'video', 'batch', ['child'])
        changed = {name:dict(files[name], sha256='0'*64)}
        self.assertFalse(generation_scope.matches(generation_scope.prepare(data, changed, ROOT), frozen))

    def test_exact_independent_targets_only_and_no_consent_mutation(self):
        data, files = story()
        del data['video_shots'][1]['continue_from_shot']
        original = deepcopy(data)
        for ids in ([], ['s', 's'], ['child', 'missing']):
            self.reject(data, files, ids)
        price = Mock(return_value=POLICY)
        result = quote(data, files, ['s', 'child'], price)
        self.assertEqual(compile_batch(result.plans).targets, ('child', 's'))
        self.assertEqual(price.call_count, 2)
        self.assertEqual(data, original)
        self.assertFalse(files)


if __name__ == '__main__':
    unittest.main()
