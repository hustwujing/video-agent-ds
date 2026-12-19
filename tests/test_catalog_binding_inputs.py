"""Source skip stages are operation-local, including mixed batches."""
import unittest
from shared.catalog_selection import binding_inputs,explicit_tokens,NON_BINDING_STAGES


class BindingInputs(unittest.TestCase):
    def test_nonbinding_stages_never_turn_subtitle_or_removal_text_into_consent(self):
        for stage in NON_BINDING_STAGES:
            with self.subTest(stage=stage):
                self.assertEqual(binding_inputs('plan_patch',{'stage':stage,
                    'payload':{'text':'char:never_used'}}),[])

    def test_mixed_batch_keeps_actual_binding_operations_for_both_spellings(self):
        for field in ('operations','ops'):
            payload={field:[{'stage':'subtitles','payload':{'text':'char:unused'}},
                            {'stage':'replace_slot','payload':{'character':'char:actual#winter'}}]}
            self.assertEqual(explicit_tokens(binding_inputs('plan_patch',{'stage':'batch','payload':payload})),
                             ['char:actual#winter'])

    def test_creation_and_unknown_binding_stages_do_not_receive_exemption(self):
        args={'stage':'subtitles','payload':{'character':'char:actual'}}
        self.assertEqual(explicit_tokens(binding_inputs('plan_init',args)),['char:actual#default'])
        args['stage']='unrecognized'
        self.assertEqual(explicit_tokens(binding_inputs('plan_patch',args)),['char:actual#default'])

    def test_nested_or_invalid_batches_are_not_silently_treated_as_nonbinding(self):
        for operations in ([],[{}],[{'stage':'batch','payload':{}}],'not-a-list'):
            with self.assertRaises(ValueError):
                binding_inputs('plan_patch',{'stage':'batch','payload':{'operations':operations}})


if __name__=='__main__':unittest.main()
