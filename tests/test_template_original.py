"""Only a checked full demonstration can be offered as a direct file."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import interactions, library_paths
from shared.errors import OperationError
from shared.interaction_media import MAX_PREVIEW_BYTES
import template_original as original


class OriginalBoundaries(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_TEMPLATE_ORIGINAL_ENABLED='1',
                                     XIAOBAI_LIBRARY_SYNC_ENABLED='1'))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(library_paths.bound(self.root))
        self.package = self.root / 'blueprints' / 'different_slug'
        self.package.mkdir(parents=True)
        (self.package / '.package.json').write_text(json.dumps(dict(item_id=41,item_version=7)))
        self.item = dict(kind='blueprint', slug=self.package.name, id=41, bound_version=7)
        self.spec = dict(gate_type='clarify_choice', title='选一项',
                         options=[dict(id='new', label='保留原动作，改成水彩画风')])

    def test_no_fallback_or_path_escape(self):
        clip = self.package / 'shot.mp4'
        clip.write_bytes(b'not video')
        (self.root / 'private.mp4').write_bytes(b'private')
        (self.package / 'link.mp4').symlink_to(self.root / 'private.mp4')
        with (self.package / 'large.mp4').open('wb') as f:
            f.truncate(MAX_PREVIEW_BYTES + 1)
        for key in (None, '../private.mp4', '/tmp/secret.mp4', 'link.mp4', 'shot.mp4', 'large.mp4', 'missing.mp4'):
            manifest = dict(blueprint_id='ocean', schema_version='template.blueprint/v3',
                            reference_assets={'preview_demo': {'demo_video_path': key}})
            (self.package / 'manifest.json').write_text(json.dumps(manifest))
            self.assertIsNone(original.inspect_demo(self.item, 'ocean', None), key)

    def test_closed_and_unavailable(self):
        spec = dict(self.spec, original_blueprint_id='ocean')
        with self.assertRaises(ValueError):
            original.prepare_card(spec, {})
        os.environ['XIAOBAI_TEMPLATE_ORIGINAL_ENABLED'] = '0'
        self.assertEqual(original.prepare_card(self.spec, {}), self.spec)
        with self.assertRaises(ValueError):
            original.prepare_card(spec, {'ocean': object()})
        with self.assertRaises(ValueError):
            original.prepare_card(dict(self.spec, options=[{'id':'a','label':'沿用原版的全部演员'}]), {})
        partial = dict(self.spec, options=[{'id':'b','label':'保留原版角色，换场景'}])
        self.assertEqual(original.prepare_card(partial, {}), partial)
        with self.assertRaises(OperationError):
            original.deliver(None, 'ocean')
        with self.assertRaises(ValueError):
            original.prepare_card(dict(self.spec, options=[{'id':'x','label':'原版视频直接下载'}]), {})

    def test_stale_pending_option_and_history(self):
        spec = original.prepare_card(dict(self.spec, original_blueprint_id='lake'), {'lake':object()})
        row = dict(content=interactions.normalize(spec), gate_id='a'*32, revision=1, state='pending',
                   expires_ms=1, refresh_count=0)
        self.assertEqual(len(interactions._public(row)['options']), 2)
        os.environ['XIAOBAI_TEMPLATE_ORIGINAL_ENABLED'] = '0'
        self.assertEqual(len(interactions._public(row)['options']), 1)
        row['state'] = 'answered'
        self.assertEqual(len(interactions._public(row)['options']), 2)
