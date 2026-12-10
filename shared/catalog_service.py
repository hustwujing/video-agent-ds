"""Milvus BM25 recall plus deterministic business Fit Check ranking."""

import sys
from .settings import BUSINESS
from .runtime_config import value
from . import material_search

if str(BUSINESS) not in sys.path:sys.path.insert(0,str(BUSINESS))
from core.catalog import LocalCatalogProvider


def search(query,entity_types=None,filters=None,top_k=5,offset=0):
    docs=material_search.candidates(query,entity_types or ['blueprint','character'],filters or {},value('LIBRARY_SEARCH_CANDIDATES'),0)
    result=LocalCatalogProvider(documents=docs).search(query,entity_types=entity_types,filters=filters,top_k=top_k,offset=offset)
    for row in result.get('results',[]):
        for key in tuple(row):
            if key.startswith('_material_'):row.pop(key,None)
    if len(docs)>=value('LIBRARY_SEARCH_CANDIDATES'):result.pop('total',None)
    return result


def get(entity_type,item_key):
    doc,_,_=material_search.get_document(entity_type,item_key)
    return LocalCatalogProvider(documents=[doc]).get(entity_type,item_key)


def get_located(entity_type,item_key):
    doc,item_id,item_version=material_search.get_document(entity_type,item_key)
    return LocalCatalogProvider(documents=[doc]).get(entity_type,item_key),item_id,item_version


def presets(category=None,offset=0,limit=None):
    size=limit or value('LIBRARY_SEARCH_CANDIDATES')
    docs=material_search.current_documents('editing_preset',size,offset)
    return LocalCatalogProvider(documents=docs).list_editing_presets(category)
