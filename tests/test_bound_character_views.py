"""Historical costume restoration cannot be confused by shared image names."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core.orchestrator import _bound_locked_view


class BoundCharacterViews(unittest.TestCase):
    def test_shared_filename_and_view_id_still_restore_selected_costume_and_angle(self):
        default = {'variant_id': 'default', 'view_id': 'front', 'path': 'front.png', 'is_primary': True}
        winter = {'variant_id': 'winter', 'view_id': 'front', 'path': 'winter/front.png', 'is_variant_primary': True}
        winter_side = {'variant_id': 'winter', 'view_id': 'side', 'path': 'winter/side.png'}
        character = {'pack_id': 'actor', 'all_views': [default, winter, winter_side]}
        self.assertIs(_bound_locked_view(character, {'selected_variant_id': 'winter',
            'selected_view_id': 'front'}), winter)
        self.assertIs(_bound_locked_view(character, {'selected_variant_id': 'winter',
            'selected_view_path': 'winter/side.png', 'selected_view_id': 'front'}), winter_side)

    def test_missing_original_costume_cannot_fall_back_to_default(self):
        character = {'pack_id': 'actor', 'views': [{'variant_id': 'default', 'view_id': 'front'}]}
        with self.assertRaisesRegex(ValueError, '原造型 winter'):
            _bound_locked_view(character, {'selected_variant_id': 'winter', 'selected_view_id': 'front'})

    def test_legacy_default_and_characters_without_views_keep_original_semantics(self):
        default = {'view_id': 'front', 'path': 'front.png', 'is_primary': True}
        self.assertIs(_bound_locked_view({'pack_id': 'actor', 'views': [default]}, {}), default)
        self.assertIsNone(_bound_locked_view({'pack_id': 'actor', 'views': []}, {}))
        self.assertIsNone(_bound_locked_view(None, {}))


if __name__ == '__main__':
    unittest.main()
