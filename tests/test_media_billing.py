"""Media receipts must not invent billing conclusions."""
import unittest
from shared import db, turns

class MediaBilling(unittest.TestCase):
    def test_broken_original_needs_a_replacement_not_a_second_probe(self):
        for kind, status, code, direct in (
                ('video_read', 'failed', 'video_probe_failed', True),
                ('video_read', 'failed', 'storage_unavailable', False),
                ('video_read', 'completed', 'video_probe_failed', False),
                ('edit_script', 'failed', 'video_probe_failed', False)):
            payload = dict(kind=kind, status=status, result=dict(error=dict(code=code)))
            label, raw = turns.input_text({'source':'media','payload':db.encode(payload)}).split('\n', 1)
            self.assertEqual('不要调用工具' in label, direct)
            self.assertEqual('重新导出完整视频' in label, direct)
            self.assertEqual(db.decode(raw)['result'], payload['result'])
            self.assertEqual(db.decode(raw)['billing_status'], 'unverified')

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


if __name__ == '__main__': unittest.main()
