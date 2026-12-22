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

    def test_only_library_hnsw_requests_exclude_nonpositive_ip_before_rrf(self):
        with patch('shared.catalog_encoder_store.get') as get, patch.object(search, 'client') as client, \
                patch.object(search, 'dense_profile') as dense, \
                patch.object(search.catalog_embeddings, 'vectors', return_value=[[.25, -.5]]), \
                patch.object(db, 'tx') as tx:
            dense.return_value.dimensions = 2
            get.return_value.query.side_effect = lambda query: dict(bm25f={5:1.}, concept=[1., 0.], lsa=[-.5, .5])
            rpc = client.return_value.hybrid_search
            rpc.return_value = [[]]
            for grouped, window in ((True, 300), (False, 600)):
                with self.subTest(grouped=grouped):
                    rows = search.hybrid_candidates('owned', '风景', 'kind == "character"', ['row_key'],
                                                    300, time.monotonic()+5, grouped)
                    self.assertEqual(rows, [])
                    args = rpc.call_args.kwargs
                    self.assertEqual(args['limit'], window)
                    params = {req.anns_field: req.param for req in args['reqs']}
                    self.assertEqual(params.pop('sparse'), {'metric_type':'BM25'})
                    self.assertEqual(params.pop('bm25f'), {'metric_type':'IP'})
                    expected = {'ef':window}
                    if grouped:
                        expected['radius'] = 0.0
                    self.assertEqual(params, {key:{'metric_type':'IP', 'params':expected}
                                              for key in ('concept', 'lsa', 'dense')})
                    for req in args['reqs']:
                        self.assertEqual((req.limit, req.expr), (window, 'kind == "character"'))
            self.assertEqual(rpc.call_count, 2)
            client.return_value.query.assert_not_called()
            tx.assert_not_called()

    def test_no_vector_still_sends_full_text_and_no_match_is_empty(self):
        with patch('shared.catalog_encoder_store.get') as get, patch.object(search, 'client') as client, \
                patch.object(search, 'dense_profile', return_value=None), patch.object(db, 'tx') as tx:
            get.return_value.query.return_value = dict(bm25f={}, concept=[0.], lsa=[0.])
            rpc = client.return_value.hybrid_search
            rpc.return_value = [[]]
            rows = search.hybrid_candidates('owned', '！！！', '', ['row_key'], 300, time.monotonic()+5, True)
            self.assertEqual(rows, [])
            request, = rpc.call_args.kwargs['reqs']
            self.assertEqual((request.anns_field, request.data), ('sparse', ['！！！']))
            client.return_value.query.assert_not_called()
            tx.assert_not_called()

    def test_range_failure_does_not_trigger_unrestricted_retry(self):
        with patch('shared.catalog_encoder_store.get') as get, patch.object(search, 'client') as client, \
                patch.object(search, 'dense_profile', return_value=None), patch.object(db, 'tx') as tx:
            get.return_value.query.return_value = dict(bm25f={}, concept=[1.], lsa=[0.])
            rpc = client.return_value.hybrid_search
            rpc.side_effect = TimeoutError('range search')
            with self.assertRaises(TimeoutError):
                search.hybrid_candidates('owned', '风景', '', ['row_key'], 300, time.monotonic()+5, True)
            rpc.assert_called_once()
            client.return_value.query.assert_not_called()
            tx.assert_not_called()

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
