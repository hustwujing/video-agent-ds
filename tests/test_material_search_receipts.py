import time
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from fastapi import HTTPException
from api import materials, studio
from shared import catalog_gate, db, material_search as search
from shared.errors import OperationError


class SearchReceipts(unittest.TestCase):
    def test_invalid_envelope_is_not_zero_hits(self):
        for result in (None, {}, False, '', [[], []], [None]):
            with self.subTest(result=result), self.assertRaises(OperationError):
                search._rows(result)
        for result in ([], [[]]):
            self.assertEqual(search._rows(result), [])

    def test_wrong_identity_and_invalid_rows_fail_before_sql(self):
        with patch.object(db, 'tx') as tx:
            for rows in ({}, None, [None], [{}], [dict(doc_key='key', item_id=1,
                    item_version=1, doc_hash='a'*64, row_key='wrong')]):
                with self.subTest(rows=rows), self.assertRaises(OperationError):
                    search.current_entities(rows)
            tx.assert_not_called()

    def test_payload_identity_size_and_hash(self):
        payload={'id':'owned'}
        row=dict(row_key='owned', payload=payload)
        entity=dict(row_key='owned', payload_bytes=len(db.encode(payload).encode()),
                    doc_hash=search.materials.document_hash(payload))
        with patch.object(search, 'client') as client:
            for result in (None, [], [row,row], [dict(row,row_key='private')], [dict(row,payload={})]):
                client.return_value.query.return_value=result
                with self.subTest(result=result), self.assertRaises(OperationError):
                    search.fetch_payloads('fixture',[entity],time.monotonic()+2)
                self.assertNotIn('payload',entity)
            client.return_value.query.return_value=[row]
            search.fetch_payloads('fixture',[entity],time.monotonic()+2)
            self.assertEqual(entity['payload'],payload)

    def test_both_api_consumers(self):
        with patch.object(catalog_gate.gate,'acquire',return_value=nullcontext()), \
                patch.object(search,'ready_state',return_value=dict(active_collection='owned',
                    state='ready',schema_version=search.SCHEMA_VERSION)), \
                patch.object(search,'hybrid_candidates',side_effect=lambda *args: search._rows(None)):
            for endpoint in (materials.listing, studio.catalog):
                with self.assertRaises(HTTPException) as caught:
                    endpoint(q='owned',uid='owned')
                error=caught.exception
                self.assertEqual((error.status_code,error.headers['Retry-After']),(503,'5'))
                self.assertEqual(error.detail.code,'material_search_receipt_invalid')
                self.assertTrue(error.detail.retryable)
