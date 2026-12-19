"""Three-way merge invariants, before enabling any media parallel admission."""
import os
import unittest
from unittest.mock import patch

from shared import media_workspace as workspace


def ref(value):
    return {'sha256': value * 64, 'size': 10}


class MediaWorkspace(unittest.TestCase):
    def test_independent_completions_preserve_additions_deletions_and_updates(self):
        base = {'runs/_research/a.json': ref('a'), 'runs/_research/old.json': ref('b')}
        ours = {'runs/_research/a.json': ref('c'), 'runs/_research/new.json': ref('d')}
        current = {**base, 'runs/_research/peer.json': ref('e'), 'runs/plan.json': ref('f')}
        merged, changes = workspace.merge(base, ours, current)
        self.assertEqual(merged, {**ours, 'runs/_research/peer.json': ref('e'), 'runs/plan.json': ref('f')})
        self.assertEqual(set(changes), set(base) | {'runs/_research/new.json'})
        self.assertEqual(base['runs/_research/a.json'], ref('a'))
        self.assertEqual(workspace.merge(base, ours, merged)[0], merged)

    def test_conflicting_update_delete_or_recreated_path_rejects_whole_set(self):
        path = 'runs/_research/a.json'
        for base, ours, current in [
            ({path:ref('a')}, {path:ref('b')}, {path:ref('c')}),
            ({path:ref('a')}, {}, {path:ref('c')}),
            ({path:ref('a')}, {path:ref('b')}, {}),
            ({}, {path:ref('a')}, {path:ref('c')}),
        ]:
            snapshot = dict(current)
            with self.assertRaises(workspace.Conflict):workspace.merge(base, ours, current)
            self.assertEqual(snapshot, current)

    def test_unchanged_old_files_do_not_restore_deleted_peer_content(self):
        path = 'runs/_research/old.json'
        base = {path:ref('a')}
        self.assertEqual(workspace.merge(base, base, {})[0], {})

    def test_non_research_writes_and_path_aliases_are_rejected(self):
        for path in ('runs/plan.json', '../runs/_research/a', 'runs/_research/../plan.json',
                     '/runs/_research/a', 'runs//_research/a', 'runs/_research/a\\b'):
            with self.assertRaises(workspace.Conflict):workspace.merge({}, {path:ref('a')}, {})

    def test_bound_input_and_output_and_limit_writes(self):
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_WORKSPACE_WRITE_LIMIT':'1'}):
            with self.assertRaises(workspace.Conflict):workspace.merge({}, {
                'runs/_research/a':ref('a'), 'runs/_research/b':ref('b')}, {})
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_WORKSPACE_MANIFEST_BYTES':'1024'}):
            with self.assertRaises(workspace.Conflict):workspace.merge({}, {
                'runs/_research/a':{'data':'x'*1024}}, {})

    def test_captured_scope_is_immutable_and_cannot_be_rebound(self):
        base = {'runs/_research/a.json':ref('a')}
        scope = workspace.capture('a'*32, 'b'*32, base)
        base.clear()
        self.assertTrue(workspace.original(scope, 'a'*32, 'b'*32))
        for job, cid in [('c'*32,'b'*32), ('a'*32,'c'*32)]:
            with self.assertRaises(workspace.Conflict):workspace.original(scope, job, cid)
        scope['base']['runs/_research/a.json'] = ref('c')
        with self.assertRaises(workspace.Conflict):workspace.original(scope, 'a'*32, 'b'*32)


if __name__ == '__main__':unittest.main()
