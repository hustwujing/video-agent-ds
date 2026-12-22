"""Milvus material discovery. MySQL remains the only business authority."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import sys
from threading import local,Lock
import time

from . import catalog_embeddings,db,materials,process,telemetry as obs
from .errors import Failure, OperationError, record
from .runtime_config import value
from .settings import DATA

SCHEMA_VERSION=3
ANALYZER_VERSION='chinese-jieba-bm25f-concept-lsa-v1'
_local=local()
_state_lock=Lock();_state_cache=None;_state_cached_at=0.
_FILTER_FIELDS={'entity_type','kind','readiness','has_audio','template_category','source_video_mode','sound_mode','default_aspect_ratio','item_id','item_version'}


def analyzer_version():
    # Configuration changes request a new baseline; they never reinterpret
    # existing document vectors with new corpus statistics or projection axes.
    settings = [value(name) for name in ('LIBRARY_SEMANTIC_VOCAB_LIMIT',
                'LIBRARY_SEMANTIC_FEATURE_BYTES', 'LIBRARY_SEMANTIC_PASSES')]
    dense = catalog_embeddings.profile()
    if dense:
        settings.append(dense.identity)
    return ANALYZER_VERSION + '-' + hashlib.sha256(json.dumps(settings).encode()).hexdigest()[:12]


def alias_name():
    name=os.getenv('XIAOBAI_MILVUS_ALIAS','xiaobai_materials_current')
    if not name.replace('_','').isalnum() or len(name)>160:raise ValueError('Invalid Milvus alias')
    return name


def token():
    configured=os.getenv('XIAOBAI_MILVUS_TOKEN_FILE')
    path=Path(configured) if configured else DATA/'milvus-token'
    if not path.is_file():return None
    secret=path.read_text().strip()
    if not secret or len(secret)>8192 or '\n' in secret:raise RuntimeError('Invalid Milvus token file')
    return secret


def client():
    instance=getattr(_local,'client',None)
    if instance is not None:return instance
    from pymilvus import MilvusClient
    options={'uri':os.getenv('XIAOBAI_MILVUS_URI','http://127.0.0.1:19530'),
             'db_name':os.getenv('XIAOBAI_MILVUS_DATABASE','default'),'timeout':timeout()}
    credential=token()
    if credential:options['token']=credential
    ca=os.getenv('XIAOBAI_MILVUS_CA_CERT')
    if ca:options.update(secure=True,server_pem_path=ca,server_name=os.getenv('XIAOBAI_MILVUS_SERVER_NAME'))
    instance=MilvusClient(**{key:val for key,val in options.items() if val is not None});_local.client=instance
    return instance


def reset_client():
    instance=getattr(_local,'client',None)
    if instance is not None:
        try:instance.close()
        except Exception:pass
    _local.client=None


def timeout():return value('LIBRARY_SEARCH_TIMEOUT_SECONDS')


def health(*, raise_errors=False):
    try:client().get_server_version(timeout=timeout());return True
    except Exception:
        reset_client()
        if raise_errors:raise
        return False


def server_version():return client().get_server_version(timeout=timeout())


def collection_schema(name):
    from pymilvus import DataType,Function,FunctionType,MilvusClient
    schema=MilvusClient.create_schema(auto_id=False,enable_dynamic_field=False)
    schema.add_field(field_name='row_key',datatype=DataType.VARCHAR,is_primary=True,max_length=64)
    schema.add_field(field_name='doc_key',datatype=DataType.VARCHAR,max_length=255)
    schema.add_field(field_name='item_id',datatype=DataType.INT64)
    schema.add_field(field_name='item_version',datatype=DataType.INT64)
    schema.add_field(field_name='release_revision',datatype=DataType.INT64)
    schema.add_field(field_name='entity_type',datatype=DataType.VARCHAR,max_length=32)
    schema.add_field(field_name='entity_id',datatype=DataType.VARCHAR,max_length=128)
    schema.add_field(field_name='title',datatype=DataType.VARCHAR,max_length=512)
    schema.add_field(field_name='search_text',datatype=DataType.VARCHAR,max_length=16384,enable_analyzer=True,
                     analyzer_params={'type':'chinese'},enable_match=True)
    schema.add_field(field_name='kind',datatype=DataType.VARCHAR,max_length=32)
    schema.add_field(field_name='readiness',datatype=DataType.VARCHAR,max_length=64)
    schema.add_field(field_name='has_audio',datatype=DataType.BOOL)
    schema.add_field(field_name='template_category',datatype=DataType.VARCHAR,max_length=128)
    schema.add_field(field_name='source_video_mode',datatype=DataType.VARCHAR,max_length=128)
    schema.add_field(field_name='sound_mode',datatype=DataType.VARCHAR,max_length=128)
    schema.add_field(field_name='default_aspect_ratio',datatype=DataType.VARCHAR,max_length=32)
    schema.add_field(field_name='popularity',datatype=DataType.DOUBLE)
    schema.add_field(field_name='doc_hash',datatype=DataType.VARCHAR,max_length=64)
    schema.add_field(field_name='payload',datatype=DataType.JSON)
    schema.add_field(field_name='payload_bytes',datatype=DataType.INT64)
    schema.add_field(field_name='sparse',datatype=DataType.SPARSE_FLOAT_VECTOR)
    from .catalog_encoder import DIMENSIONS
    from .catalog_ranking import _NUM_CONCEPTS
    schema.add_field(field_name='bm25f',datatype=DataType.SPARSE_FLOAT_VECTOR)
    schema.add_field(field_name='concept',datatype=DataType.FLOAT_VECTOR,dim=_NUM_CONCEPTS)
    schema.add_field(field_name='lsa',datatype=DataType.FLOAT_VECTOR,dim=DIMENSIONS)
    dense = catalog_embeddings.profile()
    if dense:
        schema.add_field(field_name='dense',datatype=DataType.FLOAT_VECTOR,dim=dense.dimensions)
    schema.add_function(Function(name='material_bm25',function_type=FunctionType.BM25,
                                 input_field_names=['search_text'],output_field_names=['sparse']))
    indexes=MilvusClient.prepare_index_params()
    indexes.add_index(field_name='sparse',index_name='idx_material_bm25',index_type='SPARSE_INVERTED_INDEX',metric_type='BM25')
    indexes.add_index(field_name='bm25f',index_name='idx_material_bm25f',index_type='SPARSE_INVERTED_INDEX',metric_type='IP')
    for field in (['concept','lsa','dense'] if dense else ['concept','lsa']):
        indexes.add_index(field_name=field,index_name='idx_material_'+field,index_type='HNSW',metric_type='IP',
                          params={'M':16,'efConstruction':128})
    return schema,indexes


def create_collection(name):
    schema,indexes=collection_schema(name)
    client().create_collection(collection_name=name,schema=schema,index_params=indexes,consistency_level='Strong',timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))
    client().load_collection(collection_name=name,timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))
    deadline=time.monotonic()+value('LIBRARY_INDEX_OPERATION_SECONDS')
    while time.monotonic()<deadline:
        state=client().get_load_state(collection_name=name,timeout=timeout())
        label=str(state.get('state') or state.get('load_state') or '').lower()
        if 'loaded' in label and 'loading' not in label:return
        time.sleep(.2)
    raise TimeoutError('Milvus collection load timed out')


def has_collection(name):return client().has_collection(collection_name=name,timeout=timeout())


def release_collection(name):
    client().release_collection(collection_name=name,timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def drop_collection(name):client().drop_collection(collection_name=name,timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def switch_alias(collection):
    from pymilvus.exceptions import MilvusException
    instance=client();alias=alias_name()
    try:instance.describe_alias(alias=alias,timeout=timeout())
    except MilvusException as error:
        if error.code!=1600:raise  # Milvus AliasNotFound; other failures do not prove absence.
        instance.create_alias(collection_name=collection,alias=alias,timeout=timeout())
    else:instance.alter_alias(collection_name=collection,alias=alias,timeout=timeout())


def collection_count(collection):
    stats=client().get_collection_stats(collection_name=collection,timeout=timeout())
    return int(stats.get('row_count') or stats.get('rowCount') or 0)


def flush(collection):client().flush(collection_name=collection,timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def get_documents(collection,keys,fields=None):
    if not keys:return []
    return client().query(collection_name=collection,filter='doc_key in '+json.dumps(list(keys)),
                          limit=len(keys),output_fields=fields or ['doc_key','doc_hash','item_id','item_version'],
                          consistency_level='Strong',timeout=timeout())


def collection_checksum(collection,projection_path=None):
    if not isinstance(collection,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,254}',collection):
        raise ValueError('Invalid Milvus collection identity')
    # The pinned iterator SDK omits timeout on an internal DescribeCollection.
    # A process deadline bounds construction, every page and local cleanup.
    result=process.run([sys.executable,'-m','shared.material_audit',str(os.getpid()),collection,*([str(projection_path)] if projection_path else [])],
                       timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'),output_limit=65536,on_stderr=lambda _:None,
                       env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]),
                            'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1'})
    if result.returncode:raise RuntimeError('Milvus checksum process exited without a result')
    reply=record(json.loads(result.stdout))
    if reply.get('ok') is not True:
        details=record(reply.get('error'))
        obs.event('material.audit.failed',collection=collection,**details)
        raise RuntimeError('Milvus checksum query failed')
    count,checksum=reply.get('count'),reply.get('checksum')
    if type(count) is not int or count<0 or not isinstance(checksum,str) or not re.fullmatch('[0-9a-f]{16}',checksum):
        raise RuntimeError('Invalid Milvus checksum result')
    return count,checksum


def _text(document,descriptor):
    values=[document.get('title',''),descriptor.get('title',''),descriptor.get('description',''),*(document.get('aliases') or []),
            *(document.get('tags') or []),*(document.get('trigger_scenarios') or []),*(document.get('negative_boundaries') or []),
            document.get('template_category',''),document.get('source_video_mode',''),document.get('sound_mode',''),
            *(document.get('layer_kinds') or []),*(document.get('supported_layer_modes') or []),*(document.get('supported_cast_modes') or []),
            document.get('voice_mode',''),*(document.get('voice_asset_ids') or []),
            descriptor.get('entity_id',''),descriptor.get('slug','')]
    return _varchar(' '.join(str(entry) for entry in values if entry),16384)


def _varchar(value,max_bytes):
    raw=str(value or '').encode('utf-8')
    return raw[:max_bytes].decode('utf-8','ignore')


def index_documents(descriptor,item_id,item_version,revision,allowed_keys=None):
    result=[];allowed=set(allowed_keys) if allowed_keys is not None else None
    for raw in descriptor.get('search_documents') or materials.search_documents(descriptor):
        key=materials.document_key(raw)
        if allowed is not None and key not in allowed:continue
        document=materials.indexed_document(raw)
        result.append({'doc_key':key,'item_id':int(item_id),'item_version':int(item_version),'release_revision':int(revision),
                       'entity_type':_varchar(document['entity_type'],32),'entity_id':_varchar(document['id'],128),'title':_varchar(document.get('title',''),512),
                       'search_text':_text(document,descriptor),'kind':_varchar(descriptor.get('kind',''),32),
                       'readiness':_varchar(descriptor.get('readiness',''),64),'has_audio':bool(document.get('has_audio')),
                       'template_category':_varchar(document.get('template_category',''),128),
                       'source_video_mode':_varchar(document.get('source_video_mode',''),128),
                       'sound_mode':_varchar(document.get('sound_mode',''),128),
                       'default_aspect_ratio':_varchar(document.get('default_aspect_ratio',''),32),
                       'popularity':float(document.get('popularity_prior',.5)),'doc_hash':materials.document_hash(raw),'payload':document})
    return result


def versioned(documents):
    return [{**document,'row_key':hashlib.sha256(json.dumps([document['doc_key'],int(document['item_id']),int(document['item_version'])],
            ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()} for document in documents]


def delete_obsolete(collection,items):
    # Version numbers never decrease, including delete/recreate. A delayed
    # cleanup may remove only the original bound, never a newer incarnation.
    clauses=['(item_id == '+str(int(row['id']))+' and item_version '+('<=' if row['is_deleted'] else '<')+' '+str(int(row['current_version']))+')' for row in items]
    if clauses:client().delete(collection_name=collection,filter=' or '.join(clauses),timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def insert(collection,documents):
    if documents:
        result=client().insert(collection_name=collection,data=encoded_documents(collection,documents),timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))
        if int(result.get('insert_count',-1))!=len(documents):raise RuntimeError('Milvus insert count mismatch')


def upsert(collection,documents):
    if documents:
        result=client().upsert(collection_name=collection,data=encoded_documents(collection,documents),timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))
        if int(result.get('upsert_count',result.get('insert_count',-1)))!=len(documents):raise RuntimeError('Milvus upsert count mismatch')


class EncodedDocument(dict):
    """Host-created row whose vectors have already been counted in the batch."""


def encode_document(encoder, document):
    row = EncodedDocument(versioned([document])[0])
    row['payload_bytes'] = len(db.encode(row['payload']).encode())
    if row['payload_bytes'] > value('LIBRARY_SEARCH_DOCUMENT_BYTES'):
        raise ValueError('Material search payload exceeds document byte budget')
    row.update(encoder.document(row['payload']))
    return row


def dense_profile(encoder, *, writing=False):
    identity = getattr(encoder,'dense_profile',None)
    if not identity:
        return None
    dense = catalog_embeddings.profile()
    if dense and dense.identity == identity:
        return dense
    if writing:
        raise RuntimeError('Material embedding configuration requires a new baseline')
    return None


def encoded_documents(collection, documents):
    from .catalog_encoder_store import get
    encoder = get(collection, deadline=time.monotonic()+value('LIBRARY_INDEX_OPERATION_SECONDS'))
    rows = [doc if isinstance(doc, EncodedDocument) else encode_document(encoder,doc) for doc in documents]
    dense = dense_profile(encoder,writing=True)
    if dense:
        vectors = catalog_embeddings.vectors(dense,'document',
            [catalog_embeddings.document_text(row['payload']) for row in rows],
            time.monotonic()+value('LIBRARY_INDEX_OPERATION_SECONDS'))
        for row,vector in zip(rows,vectors,strict=True):
            row['dense'] = vector or [0.]*dense.dimensions
    return rows


def hybrid_candidates(collection, query, where, output, wanted, deadline, group_by_item):
    from pymilvus import AnnSearchRequest, RRFRanker
    from .catalog_encoder_store import get
    encoder = get(collection, deadline=deadline)
    vectors = encoder.query(query)
    dense = dense_profile(encoder)
    if dense:
        # Leave at least half the remaining deadline for local fallback and Milvus.
        now = time.monotonic()
        vector = catalog_embeddings.vectors(dense,'query',[query],now+(deadline-now)/2)[0]
        if vector:
            vectors['dense'] = vector
    maximum = value('LIBRARY_SEARCH_SCAN_LIMIT')
    # Library cursors index a single bounded RRF ranking. Changing the ANN
    # depth with each page moves rows across the cursor even on a static index.
    window = min(maximum, max(100, wanted if group_by_item else wanted*2))
    scanned = 0
    while True:
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Material hybrid search deadline exceeded')
        if 'dense' in vectors and window*dense.dimensions*4 > value('LIBRARY_SEARCH_PAYLOAD_BYTES'):
            # A broad window must still allow the original bounded local search.
            del vectors['dense']
        requests = [AnnSearchRequest(data=[query],anns_field='sparse',param={'metric_type':'BM25'},
                                     limit=window,expr=where)]
        for field, vector in vectors.items():
            if not any(vector.values() if isinstance(vector,dict) else vector):
                continue
            param = {'metric_type':'IP'}
            if field != 'bm25f':
                param['params'] = {'ef':max(64,window)}
                if group_by_item:
                    # RRF awards points by rank even for unrelated HNSW neighbors.
                    # Library pages skip reranking, so require positive IP before fusion.
                    param['params']['radius'] = 0.0
            requests.append(AnnSearchRequest(data=[vector],anns_field=field,
                param=param,limit=window,expr=where))
        fields = output if group_by_item else [*output,'concept','lsa']
        if not group_by_item and 'dense' in vectors:
            fields.append('dense')
        result = client().hybrid_search(collection_name=collection,reqs=requests,ranker=RRFRanker(),
            limit=window,output_fields=fields,consistency_level='Strong',timeout=remaining)
        entities = []
        for hit in _rows(result, window):
            row = dict(hit.get('entity',hit))
            key = hit.get('row_key',hit.get('id'))
            if key is not None and row.setdefault('row_key',key) != key:
                raise SearchReceiptError('素材检索命中与文档标识不一致')
            row['_milvus_score'] = float(hit.get('distance') or hit.get('score') or 0)
            if group_by_item:
                entities.append(row)
                continue
            row['_concept_similarity'] = sum(a*b for a,b in zip(vectors['concept'],row.pop('concept',[])))
            row['_lsa_similarity'] = sum(a*b for a,b in zip(vectors['lsa'],row.pop('lsa',[])))
            if 'dense' in vectors:
                row['_dense_similarity'] = sum(a*b for a,b in zip(vectors['dense'],row.pop('dense'),strict=True))
            entities.append(row)
        scanned += len(entities)
        accepted, seen = [], set()
        for entity in current_entities(entities):
            identity = entity['item_id'] if group_by_item else entity['doc_key']
            if identity not in seen:
                seen.add(identity)
                accepted.append(entity)
        if len(accepted) >= wanted or len(entities) < window:
            selected = accepted[:wanted]
            if group_by_item:
                return selected  # Only fetch and verify the requested page below.
            fetch_payloads(collection, selected, deadline)
            for entity in selected:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Material reranking deadline exceeded')
                entity['_shared_rank'] = encoder.rank(query, entity['payload'], {
                    'concept':entity['_concept_similarity'], 'lsa':entity['_lsa_similarity'],
                    'dense':entity.get('_dense_similarity',0.)})
            return selected
        next_window = min(maximum-scanned, window*2)
        if next_window <= window:
            raise RuntimeError('素材索引正在清理历史版本，请稍后重试')
        # Hybrid ANN does not support per-channel offset. Recompute the bounded
        # merged window, including new ranks, rather than skipping unseen rows.
        window = next_window


def fetch_payloads(collection, entities, deadline):
    """Check declared sizes before receiving any JSON document bodies."""
    if not entities:
        return
    sizes = [entity.get('payload_bytes') for entity in entities]
    if any(type(size) is not int or not 0 < size <= value('LIBRARY_SEARCH_DOCUMENT_BYTES') for size in sizes):
        raise SearchReceiptError('素材索引声明的文档大小无效')
    if sum(sizes) > value('LIBRARY_SEARCH_PAYLOAD_BYTES'):
        raise RuntimeError('Material candidates exceed query payload byte budget')
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Material payload deadline exceeded')
    keys = [entity['row_key'] for entity in entities]
    rows = client().query(collection_name=collection,filter='row_key in '+json.dumps(keys),
        limit=len(keys),output_fields=['row_key','payload'],consistency_level='Strong',timeout=remaining)
    if not isinstance(rows,list) or len(rows) != len(keys) or any(
            not isinstance(row,dict) or not isinstance(row.get('row_key'),str) or
            not isinstance(row.get('payload'),dict) for row in rows):
        raise SearchReceiptError('素材详情回执缺失或格式异常')
    by_key = {row['row_key']:row['payload'] for row in rows}
    if len(by_key) != len(keys) or by_key.keys() != set(keys):
        raise SearchReceiptError('素材详情与检索结果标识不一致')
    for entity in entities:
        payload = by_key[entity['row_key']]
        if (len(db.encode(payload).encode()) != entity['payload_bytes'] or
                materials.document_hash(payload) != entity['doc_hash']):
            raise SearchReceiptError('素材详情长度或内容校验失败')
        entity['payload'] = payload


def delete_item(collection,item_id):
    client().delete(collection_name=collection,filter='item_id == '+str(int(item_id)),timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def delete_items(collection,item_ids):
    values=list(dict.fromkeys(int(item_id) for item_id in item_ids))
    if values:client().delete(collection_name=collection,filter='item_id in ['+','.join(map(str,values))+']',timeout=value('LIBRARY_INDEX_OPERATION_SECONDS'))


def _filter(entity_types,filters,filter_entity_types=None):
    clauses=[]
    if entity_types:
        allowed=[str(kind) for kind in entity_types if str(kind) in {'blueprint','character','style','editing_preset'}]
        if not allowed:return 'entity_type == "__none__"'
        clauses.append('entity_type in ['+','.join(json.dumps(kind,ensure_ascii=False) for kind in allowed)+']')
    for field,raw in (filters or {}).items():
        if field not in _FILTER_FIELDS or raw in (None,''):continue
        if isinstance(raw,bool):value_=str(raw).lower()
        elif isinstance(raw,(int,float)) and field in {'item_id','item_version'}:value_=str(int(raw))
        else:value_=json.dumps(str(raw),ensure_ascii=False)
        clause=field+' == '+value_
        if filter_entity_types is not None:
            # Facets constrain requested results; optional auxiliary hints keep
            # the source's distinct type semantics in the same bounded recall.
            scope=[kind for kind in filter_entity_types if kind in {'blueprint','character','style','editing_preset'}]
            if field in {'template_category','source_video_mode','sound_mode','default_aspect_ratio'}:
                scope=[kind for kind in scope if kind=='blueprint']
            if not scope:continue
            clause='(entity_type not in '+json.dumps(scope)+' or '+clause+')'
        clauses.append(clause)
    return ' and '.join(clauses)


class SearchReceiptError(OperationError):
    def __init__(self, message):
        super().__init__(Failure('material_search_receipt_invalid',message,'material_search',
                                 '请稍后重新检索，无需修改关键词',True))


def _rows(result, limit=None):
    if not isinstance(result,list):
        raise SearchReceiptError('素材检索回执缺失或格式异常')
    if result and isinstance(result[0],list):
        if len(result) != 1:
            raise SearchReceiptError('单次素材检索返回了多组结果')
        result=result[0]
    if (limit is not None and len(result)>limit) or any(
            not isinstance(hit,dict) or not isinstance(hit.get('entity',hit),dict) for hit in result):
        raise SearchReceiptError('素材检索命中数量或格式异常')
    return result


def current_entities(entities):
    if not isinstance(entities,list):
        raise SearchReceiptError('素材索引回执格式异常')
    if not entities:return []
    for row in entities:
        if (not isinstance(row,dict) or not isinstance(row.get('doc_key'),str) or not row['doc_key']
                or type(row.get('item_id')) is not int or type(row.get('item_version')) is not int
                or not isinstance(row.get('doc_hash'),str) or not re.fullmatch('[0-9a-f]{64}',row['doc_hash'])
                or row.get('row_key') != versioned([row])[0]['row_key']):
            raise SearchReceiptError('素材索引标识、版本或摘要异常')
    keys=list(dict.fromkeys(entity['doc_key'] for entity in entities))
    with db.tx() as cur:
        cur.execute('SELECT doc_key,item_id,item_version,doc_hash FROM material_search_documents WHERE doc_key IN ('+
                    ','.join(['%s']*len(keys))+') AND is_deleted=0 LIMIT %s',(*keys,len(keys)))
        current={row['doc_key']:row for row in cur.fetchall()}
    return [entity for entity in entities if (row:=current.get(entity['doc_key'])) is not None and
            (int(entity['item_id']),int(entity['item_version']),entity['doc_hash'])==(row['item_id'],row['item_version'],row['doc_hash'])]


def candidates(query,entity_types=None,filters=None,limit=20,offset=0,group_by_item=False,*,filter_entity_types=None):
    limit=max(1,min(int(limit),value('LIBRARY_SEARCH_CANDIDATES')));where=_filter(entity_types,filters,filter_entity_types)
    state=ready_state(False);collection=state.get('active_collection')
    if not collection or state.get('state') not in {'ready','building'} or state.get('schema_version')!=SCHEMA_VERSION:
        raise RuntimeError('素材检索尚未准备完成')
    output=['row_key','doc_key','doc_hash','item_id','item_version','entity_type','entity_id','title','kind','readiness','has_audio',
            'template_category','source_video_mode','sound_mode','popularity','payload_bytes']
    # A stale writer can reintroduce only an old immutable row. SQL confirms
    # current identity and hash before any result can leave this service.
    deadline=time.monotonic()+timeout();scan=0;accepted=[];seen=set()
    wanted=max(0,int(offset))+limit;maximum=value('LIBRARY_SEARCH_SCAN_LIMIT')
    if group_by_item and query.strip():
        wanted=min(maximum,value('LIBRARY_SEARCH_CANDIDATES'))
        if offset>=wanted:return []
    elif wanted>maximum:raise ValueError('Material search offset exceeds scan budget')
    if query.strip():
        accepted = hybrid_candidates(collection,query[:1000],where,output,wanted,deadline,group_by_item)
    while not query.strip() and scan<maximum and len(accepted)<wanted:
        remaining=deadline-time.monotonic()
        if remaining<=0:raise TimeoutError('Material search deadline exceeded')
        size=min(max(limit,100),maximum-scan)
        entities=client().query(collection_name=collection,filter=where or '',limit=size,offset=scan,
            output_fields=output,consistency_level='Strong',timeout=remaining)
        if not isinstance(entities,list) or len(entities)>size:
            raise SearchReceiptError('素材浏览回执格式或数量异常')
        scan+=len(entities)
        for entity in current_entities(entities):
            identity=entity['item_id'] if group_by_item else entity['doc_key']
            if identity not in seen:
                seen.add(identity);accepted.append(entity)
        if len(entities)<size:break
        if scan>=maximum and len(accepted)<wanted:
            raise RuntimeError('素材索引正在清理历史版本，请稍后重试')
    start=max(0,int(offset))
    entities=accepted[start:start+limit]
    if group_by_item or not query.strip():
        fetch_payloads(collection,entities,deadline)
    if not query.strip():
        entities.sort(key=lambda row:(-float(row.get('popularity',0)),row.get('doc_key','')))
    rows=[]
    for entity in entities:
        payload=dict(entity.get('payload') or {});payload['_material_item_id']=int(entity['item_id']);payload['_material_item_version']=int(entity['item_version'])
        if query.strip() and not group_by_item:
            payload['_shared_rank'] = entity['_shared_rank']
        payload['_milvus_score']=float(entity.get('_milvus_score') or 0);rows.append(payload)
    return rows


def item_candidates(query,kind='',readiness='',limit=25,offset=0):
    docs=candidates(query,None,{'kind':kind,'readiness':readiness},limit,offset,group_by_item=True)
    result=[];seen=set()
    for doc in docs:
        item_id=doc['_material_item_id']
        if item_id in seen:continue
        seen.add(item_id);result.append(item_id)
        if len(result)>=limit:break
    return result


def get_document(entity_type,entity_id):
    key=str(entity_type)+':'+str(entity_id)
    with db.tx() as cur:
        cur.execute('SELECT item_id,item_version FROM material_search_documents WHERE doc_key=%s AND is_deleted=0',(key,));projection=cur.fetchone()
        if not projection:raise KeyError(entity_id)
        cur.execute('SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=%s AND is_deleted=0',(projection['item_id'],projection['item_version']));row=cur.fetchone()
    if not row:raise KeyError(entity_id)
    descriptor=db.decode(row['descriptor'])
    document=next((dict(doc) for doc in descriptor.get('search_documents') or materials.search_documents(descriptor) if materials.document_key(doc)==key),None)
    if not document:raise KeyError(entity_id)
    if entity_type=='character':
        from .material_views import descriptor_flags
        document.update(descriptor_flags(descriptor))
    return document,projection['item_id'],projection['item_version']


def current_documents(entity_type,limit,after_id=0):
    """Read exact document details in bounded batches; used for preset detail, not recall."""
    with db.tx() as cur:
        cur.execute('SELECT id,doc_key,item_id,item_version FROM material_search_documents FORCE INDEX(idx_material_search_entity_page) '
                    'WHERE entity_type=%s AND is_deleted=0 AND id>%s ORDER BY id LIMIT %s',
                    (entity_type,int(after_id),int(limit)));projection=cur.fetchall()
        if not projection:return []
        pairs=list(dict.fromkeys((row['item_id'],row['item_version']) for row in projection));marks=','.join(['(%s,%s)']*len(pairs));args=[entry for pair in pairs for entry in pair]
        cur.execute('SELECT item_id,item_version,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0',args)
        versions={(row['item_id'],row['item_version']):db.decode(row['descriptor']) for row in cur.fetchall()}
    wanted={row['doc_key'] for row in projection};result=[]
    for pair,descriptor in versions.items():
        for document in descriptor.get('search_documents') or materials.search_documents(descriptor):
            if materials.document_key(document) in wanted:
                value=dict(document);value['_material_document_id']=next(row['id'] for row in projection if row['doc_key']==materials.document_key(document));result.append(value)
    order={row['doc_key']:index for index,row in enumerate(projection)}
    result.sort(key=lambda row:order[materials.document_key(row)])
    return result


def ready_state(require_current=True):
    global _state_cache,_state_cached_at
    now=time.monotonic();cached=_state_cache
    if cached is None or now-_state_cached_at>value('LIBRARY_SEARCH_STATE_CACHE_SECONDS'):
        with _state_lock:
            now=time.monotonic();cached=_state_cache
            if cached is None or now-_state_cached_at>value('LIBRARY_SEARCH_STATE_CACHE_SECONDS'):
                with db.tx() as cur:
                    cur.execute("SELECT current_revision FROM material_release_state WHERE scope_key='global' AND is_deleted=0");release=cur.fetchone()
                    cur.execute("SELECT active_collection,schema_version,analyzer_version,applied_revision,state,error FROM material_search_index_state WHERE scope_key='global' AND is_deleted=0");index=cur.fetchone()
                cached=(release,index);_state_cache=cached;_state_cached_at=now
    release,index=cached
    ready=bool(release and index and index['state']=='ready' and index['active_collection'] and
               index.get('schema_version')==SCHEMA_VERSION and
               (not require_current or index['applied_revision']>=release['current_revision']))
    return {'ready':ready,'current_revision':release['current_revision'] if release else 0,**(index or {})}
