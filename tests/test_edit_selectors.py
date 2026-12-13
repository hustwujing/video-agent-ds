"""Literal preflight is bounded and never executes scripts or discovers files."""
import unittest

from shared.edit_selectors import MAX_SCRIPT_BYTES, validate_selectors
from shared import db, turns


class EditSelectors(unittest.TestCase):
    def spec(self, code, **changes):
        return {'language': 'python', 'code': code, 'workspace_paths': ['docs/a.pdf', 'music/b.wav'], **changes}

    def test_literal_reference_is_exact_and_role_does_not_implicitly_bind(self):
        for query in ('role="soundtrack"', 'ref="workspace:other/a.pdf"', ''):
            with self.subTest(query=query), self.assertRaises(ValueError):
                validate_selectors(self.spec('import edit_kit\np=edit_kit.require_input('+query+')'))
        for query in ('ref="workspace:docs/a.pdf"', 'suffix="b.wav"', 'ref="asset:abc"'):
            validate_selectors(self.spec('import edit_kit\np=edit_kit.require_input('+query+')', upload_ids=['abc']))

        path="dir/"*249+"file"
        validate_selectors(self.spec("import edit_kit\np=edit_kit.require_input(ref="+repr("workspace:"+path)+")", workspace_paths=[path]))
        with self.assertRaises(ValueError):
            validate_selectors(self.spec('import edit_kit\np=edit_kit.require_input(suffix=".pdf")',
                                         workspace_paths=['one.pdf', 'two.pdf']))
        # Staged filenames can match even when their original names do not.
        validate_selectors(self.spec('import edit_kit\np=edit_kit.require_input(suffix=".pdf")',
                                     workspace_paths=['one.PDF']))
        validate_selectors(self.spec('import edit_kit\np=edit_kit.require_input(suffix="a")',
                                     workspace_paths=['no-extension']))

    def test_computed_nested_or_rebound_calls_are_checked_at_execution(self):
        for code in ('import edit_kit\nlabel="soundtrack"\np=edit_kit.require_input(role=label)',
                     'import edit_kit\ndef get():\n return edit_kit.require_input(role="soundtrack")',
                     'import edit_kit\nedit_kit=object()\np=edit_kit.require_input(role="custom")',
                     'from edit_kit import require_input as select\nselect=lambda **k: k\np=select(role="custom")',
                     'import edit_kit\nedit_kit.require_input=lambda **k:k\np=edit_kit.require_input(role="custom")'):
            validate_selectors(self.spec(code))

    def test_syntax_size_and_tree_bounds_fail_without_execution(self):
        for code in ('def invalid(', '#'+('x'*MAX_SCRIPT_BYTES), 'x=0\n'*3000):
            with self.subTest(length=len(code)), self.assertRaises(ValueError):
                validate_selectors(self.spec(code))
        validate_selectors(self.spec('raise RuntimeError("must not run")'))
        validate_selectors(self.spec('printf text', language='bash'))

    def test_all_media_outcomes_distinguish_missing_billing_from_zero_cost(self):
        for status in ('completed', 'failed', 'cancelled'):
            for effect in ('none', 'accepted', 'completed', 'unknown'):
                payload = {'status': status, 'result': {'error': {'side_effect_state': effect}}}
                rendered = turns.input_text({'source': 'media', 'payload': db.encode(payload)})
                value = db.decode(rendered.split('\n', 1)[1])
                self.assertEqual(value['billing_status'], 'unverified')
                self.assertIn('不能证明未计费', value['billing_guidance'])
                self.assertEqual(value['result'], payload['result'])
                self.assertNotIn('billing_status', payload)


if __name__ == '__main__':
    unittest.main()
