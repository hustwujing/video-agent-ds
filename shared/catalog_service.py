"""Milvus BM25 recall plus deterministic business Fit Check ranking."""

import sys
from .settings import BUSINESS
from .runtime_config import value
from . import material_search

if str(BUSINESS) not in sys.path:sys.path.insert(0,str(BUSINESS))
from core.catalog import LocalCatalogProvider

PREVIEW_SQL = ("SELECT id,item_key,current_version,"
    "JSON_TYPE(JSON_EXTRACT(preview_ref,'$.ref'))='OBJECT' AS has_preview "
    "FROM material_items WHERE id IN %s AND is_deleted=0 LIMIT %s")


def add_preview_urls(rows,documents):
    """Resolve only the returned page to existing public preview routes."""
    from . import db
    if len(rows)>value('LIST_MAX_PAGE_SIZE')+1:
        raise ValueError('Catalog preview page exceeds configured bound')
    locations={(doc['entity_type'],doc['id']):(doc['_material_item_id'],doc['_material_item_version'])
               for doc in documents if '_material_item_id' in doc and '_material_item_version' in doc}
    identities={locations[(row['entity_type'],row['id'])][0] for row in rows
                if (row['entity_type'],row['id']) in locations}
    if not identities:return
    with db.tx() as cur:
        cur.execute(PREVIEW_SQL,(tuple(sorted(identities)),len(identities)))
        available={item['id']:item for item in cur.fetchall()}
    for row in rows:
        identity=locations.get((row['entity_type'],row['id']))
        item=available.get(identity[0]) if identity else None
        if item and item['has_preview'] and item['current_version']==identity[1]:
            row['preview_local']=None
            row['preview_url']='./api/library/items/'+item['item_key']+'/preview'


def search(query,entity_types=None,filters=None,top_k=5,offset=0,*,include_previews=False):
    docs=material_search.candidates(query,entity_types or ['blueprint','character'],filters or {},value('LIBRARY_SEARCH_CANDIDATES'),0)
    result=LocalCatalogProvider(documents=docs).search(query,entity_types=entity_types,filters=filters,top_k=top_k,offset=offset)
    if include_previews:add_preview_urls(result.get('results',[]),docs)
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


def get_version(entity_type,item_key,item_id,item_version):
    """Read the descriptor actually bound to the conversation, not discovery's latest."""
    from . import db,materials
    with db.tx() as cur:
        cur.execute('SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=%s AND is_deleted=0',
                    (item_id,item_version));row=cur.fetchone()
    if not row:raise KeyError(item_key)
    descriptor=db.decode(row['descriptor'])
    docs=descriptor.get('search_documents') or materials.search_documents(descriptor)
    return LocalCatalogProvider(documents=docs).get(entity_type,item_key)


def presets(category=None,after_id=0,limit=None):
    size=limit or value('LIBRARY_SEARCH_CANDIDATES')
    docs=material_search.current_documents('editing_preset',size,after_id)
    return LocalCatalogProvider(documents=docs).list_editing_presets(category)
