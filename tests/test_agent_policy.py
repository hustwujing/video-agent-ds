"""Policy boundaries and detached task snapshots; SQL isolation has a separate suite."""
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

from shared import agent_policy as policy
from shared.errors import OperationError


class AgentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_SCRIPT_WRITER_MODEL': 'hy4-flash',
            'XIAOBAI_SCRIPT_WRITER_ALLOWED_MODELS': 'hy4-flash,hy4',
            'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': '',
            'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '1',
            'XIAOBAI_USER_PROMPT_PROFILES_ENABLED': '1',
        }))
        self.selection = {'revision': 4, 'model': 'hy4',
                          'profile': {'profile_id': 'a' * 32, 'version': 2}}
        self.profile = {'profile_id': 'a' * 32, 'version': 2, 'role': 'script_writer',
                        'name': '我的提示词', 'body_ref': {'sha256': 'b' * 64, 'size': 12}}

    def test_material_admin_does_not_grant_global_settings_write(self):
        with patch.dict(os.environ, {'XIAOBAI_LIBRARY_DEFAULT_ADMIN': '1'}):
            with self.assertRaises(OperationError):
                policy.require_admin('a' * 32)
        with patch.dict(os.environ, {'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': 'a' * 32}):
            policy.require_admin('a' * 32)
            with self.assertRaises(OperationError):
                policy.require_admin('b' * 32)

    def test_snapshot_is_detached_from_later_profile_and_selection_changes(self):
        frozen = policy.effective('script_writer', None, self.selection, self.profile)
        original = deepcopy(frozen)
        self.profile['body_ref']['sha256'] = 'c' * 64
        self.selection['profile']['version'] = 3
        self.selection['model'] = 'hy4-flash'
        self.assertEqual(frozen, original)
        self.assertEqual(frozen['model'], 'hy4')

    def test_disabled_overrides_change_new_resolution_not_old_snapshot(self):
        frozen = policy.effective('script_writer', None, self.selection, self.profile)
        with patch.dict(os.environ, {'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '0',
                                     'XIAOBAI_USER_PROMPT_PROFILES_ENABLED': '0'}):
            new = policy.effective('script_writer', None, self.selection)
        self.assertEqual(new['model'], 'hy4-flash')
        self.assertIsNone(new['profile'])
        self.assertEqual(frozen['profile']['version'], 2)
        self.assertEqual(frozen['model'], 'hy4')

    def test_removed_model_and_unregistered_global_model_are_rejected(self):
        restricted = {'revision': 2, 'default_model': 'hy4-flash', 'allowed_models': ['hy4-flash']}
        with self.assertRaises(OperationError):
            policy.effective('script_writer', restricted, self.selection, self.profile)
        with self.assertRaises(OperationError):
            policy.checked_models('script_writer', 'arbitrary', ['arbitrary'])

    def test_wrong_profile_role_or_version_cannot_supply_prompt(self):
        for field, changed in (('role', 'storyboard'), ('version', 3), ('profile_id', 'c' * 32)):
            with self.subTest(field=field), self.assertRaises(OperationError):
                policy.effective('script_writer', None, self.selection, {**self.profile, field: changed})

    def test_prompt_bound_counts_utf8_bytes_and_preserves_exact_body(self):
        with patch.dict(os.environ, {'XIAOBAI_AGENT_PROFILE_BYTES': '1024'}):
            text = '字' * 341 + '\n'
            self.assertEqual(policy.prompt_identity(text)['size'], 1024)
            with self.assertRaises(OperationError):
                policy.prompt_bytes(text + '字')

    def test_registration_is_bounded_and_cannot_contain_endpoint_secrets(self):
        for text in ('hy4-flash,hy4-flash', 'hy4', 'hy4-flash,https://user:secret@host/path'):
            with self.subTest(text=text), patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_ALLOWED_MODELS': text}):
                with self.assertRaises((ValueError, OperationError)):
                    policy.registered_models('script_writer')


if __name__ == '__main__':
    unittest.main()
