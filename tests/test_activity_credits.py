import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import activity_credits as activity


class ActivityPolicy(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'checkpoint.json'
        env = patch.dict(os.environ, XIAOBAI_DB_NAME='isolated')
        env.start()
        self.addCleanup(env.stop)
        start = dict(login=5, create=4, turn=7)
        self.record = dict(approval='test.approved', start=start, cursor=dict(start))
        activity.save(self.path, self.record)

    def test_policy_bound_to_origin(self):
        record = self.record
        digest = activity.policy(record)
        record['cursor']['turn'] += 1
        self.assertEqual(digest, activity.policy(record))
        for key, value in [('approval', 'other'), ('start', dict(record['start'], turn=8))]:
            self.assertNotEqual(digest, activity.policy(dict(record, **{key: value})))
        with patch.dict(os.environ, XIAOBAI_DB_NAME='another'):
            self.assertNotEqual(digest, activity.policy(record))
            with self.assertRaisesRegex(activity.grants.Refused, 'approval_digest_mismatch'):
                activity.sweep(self.path, digest)

    def test_invalid_progress(self):
        for value in [True, 6, '7', 2**63]:
            with self.assertRaisesRegex(activity.grants.Refused, 'invalid_checkpoint'):
                activity.policy(dict(self.record, cursor=dict(self.record['cursor'], turn=value)))
        self.path.write_text('{"approval":"a","approval":"b"}')
        with self.assertRaisesRegex(activity.grants.Refused, 'duplicate_field'):
            activity.sweep(self.path)

    def test_reject_shared_or_linked_checkpoint(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        link = self.path.with_name('link')
        link.symlink_to(self.path)
        self.path.chmod(0o644)
        for path in (self.path, link):
            with self.assertRaisesRegex(activity.grants.Refused, 'private_checkpoint_required'):
                activity.sweep(path)

    def test_preview_counts_account_once_across_sources(self):
        with patch.object(activity, 'page', return_value=(9, {'owner': 9}, 1)), \
             patch.object(activity, 'post', return_value=activity.TARGET) as post, \
             patch.object(activity, 'overdue', return_value=None):
            report = activity.sweep(self.path)
        self.assertEqual((report['grants'], report['scanned'], post.call_count), (1, 3, 1))
        self.assertEqual(json.loads(self.path.read_bytes()), self.record)
