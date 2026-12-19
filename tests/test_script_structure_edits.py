"""Source UI editing parity without weakening constrained model rewrites."""
from copy import deepcopy
import unittest

import test_script_writer_validation as fixtures
from core.script_validation import edit_screenplay, edit_dialogue, validate_script_artifact


class StructureEdits(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ScriptValidationTests(); fixture.setUp()
        self.context = {'production_mode': 'script'}
        raw = fixture.art
        raw['characters_bible'].append({'slot_id': 'B', 'name': '小白'})
        raw['scenes'][0]['present_slots'].append('B')
        self.art, _ = validate_script_artifact(raw, self.context)

    def test_add_change_speaker_delivery_delete_and_doc_fields_preserve_original(self):
        original = deepcopy(self.art)
        updated, _ = edit_screenplay(self.art, {'title': '新标题', 'concept_direction': '新方向',
            'highlights': ['新的亮点'], 'dialogue_ops': [
                {'op': 'update', 'line_id': 'l1', 'slot_id': 'B', 'delivery': 'inner_monologue'},
                {'op': 'insert', 'scene_id': 's1', 'line_id': 'new1', 'slot_id': 'A',
                    'delivery': 'spoken', 'text': '走吧。'}]}, self.context)
        self.assertEqual(self.art, original)
        self.assertEqual(updated['script_doc']['title'], '新标题')
        self.assertEqual(updated['script_doc']['concept_direction'], '新方向')
        self.assertEqual(updated['script_doc']['highlights'], ['新的亮点'])
        lines = updated['scenes'][0]['dialogue_lines']
        self.assertEqual((lines[0]['slot_id'], lines[0]['delivery']), ('B', 'inner_monologue'))
        self.assertEqual(lines[1]['line_id'], 'new1')
        final, _ = edit_screenplay(updated, {'dialogue_ops': [
            {'op': 'delete', 'line_id': 'l1'}, {'op': 'update', 'line_id': 'new1', 'text': '等等。'}]}, self.context)
        self.assertEqual(final['scenes'][0]['dialogue_lines'], [
            {'line_id': 'new1', 'slot_id': 'A', 'text': '等等。', 'delivery': 'spoken'}])
        self.assertEqual(final['scenes'][0]['action_beat'], original['scenes'][0]['action_beat'])

    def test_invalid_identity_conflicts_and_production_fields_rejected(self):
        cases = [
            {'dialogue_ops': [{'op': 'delete', 'line_id': 'missing'}]},
            {'dialogue_ops': [{'op': 'delete', 'line_id': 'l1'}, {'op': 'update', 'line_id': 'l1', 'text': '啊'}]},
            {'dialogue_ops': [{'op': 'update', 'line_id': 'l1', 'slot_id': 'other'}]},
            {'dialogue_ops': [{'op': 'update', 'line_id': 'l1', 'delivery': 'none'}]},
            {'dialogue_ops': [{'op': 'insert', 'scene_id': 'other', 'line_id': 'n1',
                'slot_id': 'A', 'text': '好', 'delivery': 'spoken'}]},
            {'dialogue_ops': [{'op': 'insert', 'scene_id': 's1', 'line_id': 'l1',
                'slot_id': 'A', 'text': '好', 'delivery': 'spoken'}]},
            {'video_specs': {'duration_sec': 100}}, {'script_confirmed': True},
        ]
        for edits in cases:
            with self.subTest(edits=edits), self.assertRaises(ValueError):
                edit_screenplay(self.art, edits, self.context)

    def test_locked_dialogue_silence_and_timing_are_revalidated(self):
        text = self.art['scenes'][0]['dialogue_lines'][0]['text']
        with self.assertRaisesRegex(ValueError, 'locked_dialogue'):
            edit_screenplay(self.art, {'dialogue_ops': [{'op': 'delete', 'line_id': 'l1'}]},
                {**self.context, 'locked_dialogue': [{'slot_id': 'A', 'text': text}]})
        silent = deepcopy(self.art); silent['scenes'][0]['dialogue_lines'] = []
        silent['scenes'][0]['sound_mode'] = 'silent_visual'
        with self.assertRaises(ValueError):
            edit_screenplay(silent, {'dialogue_ops': [{'op': 'insert', 'scene_id': 's1',
                'line_id': 'n1', 'slot_id': 'A', 'delivery': 'spoken', 'text': '好'}]}, self.context)
        with self.assertRaises(ValueError):
            edit_screenplay(self.art, {'dialogue_ops': [{'op': 'update', 'line_id': 'l1', 'text': '很长的话' * 100}]},
                {'production_mode': 'video', 'duration_sec': 10, 'aspect_ratio': '9:16'})

    def test_model_restricted_dialogue_editor_still_rejects_structural_changes(self):
        with self.assertRaises(ValueError):
            edit_dialogue(self.art, [{'line_id': 'l1', 'text': '好', 'slot_id': 'B'}], self.context, allowed_ids=['l1'])

    def test_paged_highlight_patch_preserves_unseen_highlights(self):
        self.art['script_doc']['highlights'] = ['第一页', '第二页', '第三页']
        result, _ = edit_screenplay(self.art, {'highlight_edits': [{'index': 1, 'text': '修改第二页'}]}, self.context)
        self.assertEqual(result['script_doc']['highlights'], ['第一页', '修改第二页', '第三页'])
        for edits in ({'highlight_edits': [{'index': 3, 'text': '错误'}]},
                      {'highlight_edits': [{'index': True, 'text': '错误'}]},
                      {'highlights': [], 'highlight_edits': [{'index': 0, 'text': '错误'}]}):
            with self.assertRaises(ValueError): edit_screenplay(self.art, edits, self.context)


if __name__ == '__main__': unittest.main()
