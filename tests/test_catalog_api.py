"""Catalog failures retain retry semantics; pagination keeps its extra row."""
from contextlib import nullcontext
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from api import studio
from shared import catalog_gate, catalog_service, material_search
from shared.runtime_config import value


class CatalogAPI(unittest.TestCase):
    def test_largest_page_keeps_has_more_sentinel(self):
        size=value('LIST_MAX_PAGE_SIZE')
        docs=[{'entity_type':'character','id':str(number),'title':'素材 '+str(number)} for number in range(size+2)]
        with patch.object(material_search,'candidates',return_value=docs), \
                patch.object(catalog_gate.gate,'acquire',return_value=nullcontext()):
            result=studio.catalog(q='',kind='character',page_size=size,uid='owned')
        self.assertEqual(len(result['items']),size)
        self.assertTrue(result['has_more'])
        self.assertIsNotNone(result['next_cursor'])

    def test_cold_encoder_or_dependency_failure_is_retryable_without_leaking_detail(self):
        with patch.object(catalog_service,'search',side_effect=RuntimeError('private object detail')), \
                patch.object(catalog_gate.gate,'acquire',return_value=nullcontext()), \
                patch('shared.error_diagnostics.report') as report:
            with self.assertRaises(HTTPException) as caught:
                studio.catalog(q='query',kind='character',page_size=10,uid='owned')
        self.assertEqual(caught.exception.status_code,503)
        self.assertEqual(caught.exception.headers['Retry-After'],'5')
        failure = caught.exception.detail
        self.assertNotIn('private',str(failure.public()))
        self.assertEqual((failure.code, failure.phase), ('material_search_unavailable','material_search'))
        self.assertTrue(failure.retryable)
        report.assert_called_once()

    def test_query_keeps_auxiliary_types_without_applying_blueprint_facets_to_characters(self):
        with patch.object(material_search,'candidates',return_value=[]) as recall:
            catalog_service.search('双人跳舞',['blueprint'],{'default_aspect_ratio':'9:16'})
        self.assertEqual(set(recall.call_args.args[1]),{'blueprint','character','style','editing_preset'})
        expr=material_search._filter(recall.call_args.args[1],recall.call_args.args[2],
                                    recall.call_args.kwargs['filter_entity_types'])
        self.assertIn('entity_type not in ["blueprint"]',expr)
        self.assertIn('default_aspect_ratio == "9:16"',expr)


if __name__=='__main__':unittest.main()
