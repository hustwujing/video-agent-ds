"""SQL inventory refresh must never manufacture an approval or clear findings."""
import unittest
import hashlib
import tempfile
from pathlib import Path
from unittest.mock import patch
from scripts.build_final_sql_review import review
from tests.check_final_sql_review import validate


class SQLReviewGate(unittest.TestCase):
    def setUp(self):
        self.row = {'key': 'query', 'file_sha256': 'source', 'review_status': 'pending'}
        self.context = {'source': 'def read(): pass'}

    def test_new_query_and_legacy_pass_require_evidence(self):
        for prior in (None, {'review_status': 'reviewed', 'plan_status': 'reviewed', 'findings': []}):
            result = review(self.row, self.context, prior, 'schema')
            self.assertEqual(result['review_status'], 'pending')
            self.assertEqual(result['evidence_records'], [])

    def test_changed_source_or_schema_invalidates_but_retains_findings(self):
        prior = review(self.row, self.context, None, 'schema')
        prior.update(review_status='reviewed', findings=[{'id': 'unbounded'}])
        for row, context, dependencies in (({**self.row, 'file_sha256': 'changed'}, self.context, 'schema'),
                                           (self.row, {'source': 'changed'}, 'schema'),
                                           (self.row, self.context, 'changed')):
            result = review(row, context, prior, dependencies)
            self.assertEqual(result['review_status'], 'pending')
            self.assertEqual(result['findings'], prior['findings'])

    def test_refresh_preserves_unchanged_explicit_review_and_pending(self):
        for status in ('pending', 'reviewed'):
            prior = review(self.row, self.context, None, 'schema')
            prior.update(review_status=status, reviewer='human', evidence_records=[{'path': 'proof.json'}])
            result = review(self.row, self.context, prior, 'schema')
            self.assertEqual(result['review_status'], status)
            self.assertEqual(result['evidence_records'], prior['evidence_records'])

    def test_gate_rejects_pending_missing_changed_evidence_and_open_findings(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);proof=root/'proof.txt';proof.write_text('controlled gate test evidence')
            row={**review(self.row,self.context,None,'schema'),'file':'fixture.py','line':1,
                 'review_status':'reviewed','reviewer':'test-only explicit review','expected_index':'fixture',
                 'worst_case_rows':'1','concurrency_and_locks':'none','distributed_contract':'unit fixture',
                 'business_and_soft_delete':'unit fixture','review_conclusion':'unit fixture',
                 'plan_status':'verified','findings':[],
                 'evidence_records':[{'path':'proof.txt','sha256':hashlib.sha256(proof.read_bytes()).hexdigest(),'kind':'unit','scope':'gate validation only'}]}
            summary={'pending':0}
            with patch('tests.check_final_sql_review.build',return_value=([row],summary)):
                self.assertEqual(validate(root,[row],summary),1)
                for field,bad in (('review_status','pending'),('evidence_records',[]),('findings',[{'status':'open'}])):
                    old=row[field];row[field]=bad
                    with self.assertRaises(ValueError):validate(root,[row],summary)
                    row[field]=old
                proof.write_text('changed')
                with self.assertRaisesRegex(ValueError,'changed'):validate(root,[row],summary)


if __name__ == '__main__':
    unittest.main()
