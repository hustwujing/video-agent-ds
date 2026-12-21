"""Shared hybrid recall, relevance gates and bounded source score fusion."""

import sys
from .settings import BUSINESS
from .runtime_config import value
from . import material_search, material_views
from .catalog_results import Results

if str(BUSINESS) not in sys.path:sys.path.insert(0,str(BUSINESS))
from core.catalog import LocalCatalogProvider

PREVIEW_SQL = ("SELECT id,item_key,current_version,"
    "JSON_TYPE(JSON_EXTRACT(preview_ref,'$.ref'))='OBJECT' AS has_preview," + material_views.VIEW_FIELDS + " "
    "FROM material_items WHERE id IN %s AND is_deleted=0 LIMIT %s")


def add_preview_urls(rows,documents):
    """Resolve the returned page only. Director tools never receive preview URLs."""
    _add_media(rows,documents,previews=True)


def _add_media(rows,documents,*,previews=False):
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
        if not item or item['current_version']!=identity[1]:
            continue
        if row['entity_type']=='character' and item.get('view_count'):
            row.update(material_views.media_flags(item['view_count'],item['local_view'],item['cloud_view']))
        if previews:
            url=material_views.preview_url(item['item_key'],item['has_preview'],item.get('cloud_view'))
            if url:
                row['preview_local']=None
                row['preview_url']=url


def add_slots(rows, documents):
    """Enrich the returned browse page from exact immutable SQL versions."""
    from . import db
    if len(rows)>value('LIST_MAX_PAGE_SIZE')+1:
        raise ValueError('Catalog slot page exceeds configured bound')
    locations={(doc['entity_type'],doc['id']):(doc['_material_item_id'],doc['_material_item_version'])
               for doc in documents if '_material_item_id' in doc and '_material_item_version' in doc}
    wanted={}
    for row in rows:
        if row['entity_type']!='blueprint' or row.get('is_index_only'):
            continue
        identity=locations.get((row['entity_type'],row['id']))
        if not identity:
            raise ValueError('Catalog template version identity missing')
        wanted[identity]=row
    if not wanted:
        return
    pairs=tuple(sorted(wanted))
    clause=' FROM material_item_versions FORCE INDEX(uk_material_item_version) WHERE (item_id,item_version) IN %s AND is_deleted=0 LIMIT %s'
    slots="COALESCE(JSON_EXTRACT(descriptor,'$.metadata.slots'),JSON_ARRAY())"
    with db.tx() as cur:
        # Preflight before receiving bodies, using the same immutable keys.
        cur.execute('SELECT item_id,item_version,OCTET_LENGTH('+slots+') AS bytes'+clause,(pairs,len(pairs)))
        sizes={(item['item_id'],item['item_version']):item['bytes'] for item in cur.fetchall()}
        if sizes.keys()!=wanted.keys():
            raise ValueError('Catalog template version unavailable')
        if (any(size>value('LIBRARY_SEARCH_DOCUMENT_BYTES') for size in sizes.values())
                or sum(sizes.values())>value('LIBRARY_SEARCH_PAYLOAD_BYTES')):
            raise ValueError('Catalog slot page exceeds byte budget')
        cur.execute('SELECT item_id,item_version,CASE WHEN OCTET_LENGTH('+slots+')<=%s THEN '+slots+' END AS slots'+clause,
                    (value('LIBRARY_SEARCH_DOCUMENT_BYTES'),pairs,len(pairs)))
        found=cur.fetchall()
    if len(found)!=len(pairs):
        raise ValueError('Catalog template version changed during read')
    for item in found:
        identity=(item['item_id'],item['item_version'])
        raw=item['slots']
        if not isinstance(raw,str) or len(raw.encode())!=sizes[identity]:
            raise ValueError('Catalog immutable slot projection changed')
        source=db.decode(raw)
        if source is None:source=[]
        if not isinstance(source,list) or any(not isinstance(slot,dict) for slot in source):
            raise ValueError('Catalog template slots must be objects')
        wanted[identity]['slots']=[{key:slot.get(key) for key in ('slot_id','layer_kind','role_name')} for slot in source]


def search(query,entity_types=None,filters=None,top_k=5,offset=0,*,include_previews=False):
    requested=entity_types or ['blueprint','character']
    recall=['blueprint','character','style','editing_preset'] if query.strip() else requested
    docs=material_search.candidates(query,recall,filters or {},value('LIBRARY_SEARCH_CANDIDATES'),0,
                                    filter_entity_types=requested)
    signals={(doc['entity_type'],doc['id']):doc.pop('_shared_rank') for doc in docs if '_shared_rank' in doc}
    result=Results(docs,signals).search(query,entity_types=entity_types,filters=filters,top_k=top_k,offset=offset)
    if not query.strip():add_slots(result.get('results',[]),docs)
    if include_previews:
        add_preview_urls(result.get('results',[]),docs)
    else:
        characters=[row for row in result.get('results',[]) if row['entity_type']=='character']
        if characters:
            _add_media(characters,docs)
    for row in result.get('results',[]):
        for key in tuple(row):
            if key.startswith('_material_'):row.pop(key,None)
    if len(docs)>=value('LIBRARY_SEARCH_CANDIDATES'):result.pop('total_matched',None)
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
    result=LocalCatalogProvider(documents=docs).get(entity_type,item_key)
    if entity_type=='character':
        result.update(material_views.descriptor_flags(descriptor))
    return result


def presets(category=None,after_id=0,limit=None):
    size=limit or value('LIBRARY_SEARCH_CANDIDATES')
    docs=material_search.current_documents('editing_preset',size,after_id)
    return LocalCatalogProvider(documents=docs).list_editing_presets(category)
