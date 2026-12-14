"""Private source evidence and public partial results remain bounded and independently useful."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import discovery_diagnostics as diagnostics, failure_diagnostics as sink


class DiscoveryEvidence(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.data/tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.enterContext(patch.object(sink, 'DATA', self.root))

    def test_source_failure_has_private_cause_and_public_reference(self):
        @diagnostics.observe
        def search():
            try:
                raise TimeoutError('upstream read exceeded token=secret-value https://example.com/?private=yes')
            except TimeoutError as error:
                for _ in range(20):
                    diagnostics.record('discovery_source_unavailable', 'owned_source', error)
            return {'images':[{'image_id':'original'}]}
        result = search()
        records = (self.root / 'diagnostics/discovery-failures.jsonl').read_text().splitlines()
        self.assertEqual(len(records), 1)
        evidence = json.loads(records[0])
        self.assertEqual(result['warnings'][0]['reference'], evidence['reference'])
        self.assertEqual(result['warning_count'], 20)
        self.assertEqual(result['images'], [{'image_id':'original'}])
        self.assertIn('upstream read exceeded', evidence['exceptions'][0]['message'])
        self.assertTrue(evidence['exceptions'][0]['frames'])
        for secret in ('secret-value', 'private=yes'):
            self.assertNotIn(secret, records[0])
        self.assertNotIn('upstream read', json.dumps(result))

    def test_evidence_storage_failure_keeps_partial_business_result(self):
        @diagnostics.observe
        def search():
            diagnostics.record('discovery_source_unavailable', 'owned_source', OSError('upstream failure'))
            return {'status':'no_image_found'}
        events = []
        with patch.object(sink, '_append', side_effect=OSError('disk full')), \
             patch.object(diagnostics.telemetry, 'event', side_effect=lambda name, **fields: events.append(fields)):
            result = search()
        self.assertEqual(result['status'], 'search_incomplete')
        self.assertTrue(result['warnings'][0]['reference'])
        self.assertFalse(events[0]['warnings'][0]['evidence_saved'])
        self.assertEqual(events[0]['warnings'][0]['error_type'], 'OSError')

    def test_groups_bound_private_writes_even_for_many_failures(self):
        @diagnostics.observe
        def search():
            for index in range(100):
                diagnostics.record('discovery_source_unavailable', f'source_{index}', ValueError('status 403'))
            return {}
        result = search()
        self.assertEqual(len(result['warnings']), 16)
        self.assertEqual(result['warning_count'], 100)
        self.assertEqual(len((self.root / 'diagnostics/discovery-failures.jsonl').read_text().splitlines()), 16)


if __name__ == '__main__':
    unittest.main(verbosity=2)
