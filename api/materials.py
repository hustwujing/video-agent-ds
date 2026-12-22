"""Authenticated material library management."""
import asyncio
from pathlib import Path
import tempfile
import json

from fastapi import APIRouter,Depends,HTTPException,Request
from fastapi.responses import JSONResponse
from .auth import owner
from .pagination import bounds,pack,encode_cursor,decode_cursor,decode_int_cursor,decode_time_cursor
from .studio import media_response
from shared import db,materials,material_search,telemetry as obs
from shared import material_views
from shared.storage_budget import require_space
from shared.errors import Failure, OperationError
from shared.error_diagnostics import exception_details, report as diagnostic_event
from shared.runtime_config import value
from shared.settings import DATA

router=APIRouter(prefix='/api/library')
from .material_exports import router as export_router
router.include_router(export_router)


def recent_sync_nodes(cur):
    limit=value('LIBRARY_SYNC_ACTIVE_SCAN_LIMIT')
    cur.execute("SELECT id,node,service,pid,state,revision,checked_at,error FROM material_sync_status FORCE INDEX(idx_material_sync_active) "
                "WHERE is_deleted=0 AND checked_at>NOW(6)-INTERVAL %s SECOND ORDER BY checked_at DESC,id DESC LIMIT %s",
                (value('LIBRARY_SYNC_SECONDS')*3,limit+1))
    rows=cur.fetchall()
    if len(rows)>limit:raise HTTPException(503,Failure('material_sync_status_limit',
        '近期同步进程记录过多，状态暂不可用，请稍后重试','material_status','稍后刷新状态，无需重新上传素材',True),headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))})
    return sorted((row for row in rows if row['service'] and row['state']!='stopped'),key=lambda row:(row['service'],row['node'],row['id']))


def active_indexer_count(cur):
    limit=value('LIBRARY_SYNC_ACTIVE_SCAN_LIMIT')
    cur.execute("SELECT id FROM material_indexer_process_status FORCE INDEX(idx_material_indexer_active) "
                "WHERE is_deleted=0 AND heartbeat_at>NOW(6)-INTERVAL %s SECOND ORDER BY heartbeat_at DESC,id DESC LIMIT %s",
                (value('LIBRARY_INDEX_PROCESS_STALE_SECONDS'),limit+1))
    rows=cur.fetchall()
    if len(rows)>limit:raise HTTPException(503,Failure('material_index_status_limit',
        '近期索引进程记录过多，状态暂不可用，请稍后重试','material_status','稍后刷新状态，无需重新上传素材',True),headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))})
    return len(rows)


def active_sync_nodes(cur,cursor,size,*,recent=None):
    rows=recent_sync_nodes(cur) if recent is None else recent
    if cursor:
        service,node,row_id=decode_cursor(cursor,3)
        try:row_id=int(row_id)
        except (TypeError,ValueError):raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None
        rows=[row for row in rows if (row['service'],row['node'],row['id'])>(service,node,row_id)]
    more=len(rows)>size;rows=[dict(row) for row in rows[:size]]
    next_cursor=encode_cursor(rows[-1]['service'],rows[-1]['node'],rows[-1]['id']) if more else None
    for row in rows:row.pop('id',None)
    return rows,next_cursor


def item_sync(revision,nodes,cache=(),*,details=False,summary=None):
    expected={role:value(option) for role,option in (('api','API_INSTANCE_COUNT'),('dsh-worker','DSH_WORKER_COUNT'),
                                                     ('media-worker','MEDIA_WORKER_COUNT'))}
    rows=[];ready=0;errors=0;cached={row['node']:row for row in cache}
    for node in nodes:
        synced=node['state']=='ready' and node['revision']>=revision
        ready+=int(synced);errors+=int(node['state']=='error')
        if details:
            package=cached.get(node['node'])
            rows.append({'node':node['node'],'service':node['service'],'pid':node['pid'],'state':node['state'],
                         'applied_revision':node['revision'],'synced':synced,'error':node['error'],
                         'checked_at':node['checked_at'].isoformat()+'Z','package_state':package['state'] if package else 'not_cached',
                         'package_error':package['error'] if package else None,
                         'last_access_at':package['last_access_at'].isoformat()+'Z' if package and package['last_access_at'] else None})
    expected_total=sum(expected.values());summary=summary or {'ready':ready,'reported':len(nodes),'errors':errors}
    result={**summary,'expected':expected_total,'expected_by_service':expected,
            'metadata_state':'ready' if summary['ready']==expected_total and summary['reported']==expected_total else 'pending'}
    if details:result['nodes']=rows
    return result


def item_sync_page(cur,row,cursor,page_size):
    recent=recent_sync_nodes(cur)
    nodes,next_sync=active_sync_nodes(cur,cursor,page_size,recent=recent)
    node_ids=[node['node'] for node in nodes]
    if node_ids:
        cur.execute('SELECT node,state,last_access_at,error FROM material_process_cache_status WHERE item_id=%s AND item_version=%s AND is_deleted=0 AND node IN ('+
                    ','.join(['%s']*len(node_ids))+')',(row['row_id'],row['current_version'],*node_ids));caches=cur.fetchall()
    else:caches=[]
    summary={'reported':len(recent),'ready':sum(node['state']=='ready' and node['revision']>=row['revision'] for node in recent),
             'errors':sum(node['state']=='error' for node in recent)}
    result=item_sync(row['revision'],nodes,caches,details=True,summary=summary)
    result['pagination']={'has_more':next_sync is not None,'next_cursor':next_sync}
    return result


def item(cur,ident):
    cur.execute('SELECT id AS row_id,current_version,item_key AS id,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_count,size_bytes,owner_id,revision,ctime AS created_at,mtime AS updated_at,deleted_at,created_by_name,last_uploaded_by FROM material_items WHERE item_key=%s AND is_deleted=0',(ident,))
    row=cur.fetchone()
    if not row:raise HTTPException(404,'素材不存在或已删除')
    return materials.decode(row)


@router.get('/items')
def listing(q:str='',kind:str='',readiness:str='',cursor:str|None=None,page_size:int=24,uid:str=Depends(owner)):
    page_size=bounds(page_size);offset=0
    if len(q)>200:raise HTTPException(422,'筛选参数无效')
    if kind:
        if kind not in materials.KINDS:raise HTTPException(422,'素材分类无效')
    item_ids=None
    if cursor:
        cursor_values=decode_cursor(cursor,1 if q else 2)
        if q:offset=decode_int_cursor(cursor)[0]
        else:
            cursor_values=decode_time_cursor(cursor)
    if q and offset>value('LIBRARY_SEARCH_CANDIDATES'):raise HTTPException(422,'素材检索分页游标无效，请重新搜索')
    if q:
        from shared.material_search import SearchReceiptError
        from shared.catalog_gate import gate,Busy
        try:
            with gate.acquire():item_ids=material_search.item_candidates(q,kind,readiness,page_size+1,offset)
        except SearchReceiptError as error:
            diagnostic_event('catalog.search_failed',error_code=error.failure.code,**exception_details(error))
            raise HTTPException(503,error.failure,headers={'Retry-After':'5'}) from error
        except Busy as error:raise HTTPException(503,Failure('material_search_busy',str(error),
            'admission','请稍后重试当前检索',True),headers={'Retry-After':'1'}) from None
        except Exception as error:
            diagnostic_event('catalog.search_failed', **exception_details(error))
            raise HTTPException(503,Failure('material_search_unavailable','素材检索暂不可用，请稍后重试',
                'material_search','请稍后重试当前检索，无需修改关键词',True),headers={'Retry-After':'5'}) from error
    with db.tx() as cur:
        admin=materials.is_admin(cur,uid)
        fields='id AS row_id,item_key AS id,kind,slug,entity_id,title,description,tags,readiness,file_count,size_bytes,owner_id,revision,preview_ref,ctime AS created_at,mtime AS updated_at,created_by_name,last_uploaded_by,'+material_views.CLOUD_FIELD
        if item_ids:
            marks=','.join(['%s']*len(item_ids));cur.execute('SELECT '+fields+' FROM material_items WHERE is_deleted=0 AND id IN ('+marks+')',item_ids)
            fetched={row['row_id']:row for row in cur.fetchall()};raw_rows=[fetched[item_id] for item_id in item_ids if item_id in fetched]
        elif q:raw_rows=[]
        else:
            where=['is_deleted=0'];args=[]
            if kind:where.append('kind=%s');args.append(kind)
            if readiness:where.append('readiness=%s');args.append(readiness)
            if cursor:where.append('(mtime<%s OR (mtime=%s AND id<%s))');args.extend([cursor_values[0],cursor_values[0],cursor_values[1]])
            index={(False, False):'idx_material_list',(True, False):'idx_material_kind_list',
                   (False, True):'idx_material_ready_list',(True, True):'idx_material_kind_ready_list'}[(bool(kind),bool(readiness))]
            cur.execute('SELECT '+fields+' FROM material_items FORCE INDEX('+index+') WHERE '+' AND '.join(where)+' ORDER BY material_items.mtime DESC,material_items.id DESC LIMIT %s',(*args,page_size+1));raw_rows=cur.fetchall()
        rows=[]
        for raw in raw_rows:
            row=materials.decode(raw);row['can_manage']=materials.can_manage(cur,row,uid)
            row['preview_url']=material_views.preview_url(row['id'],row.pop('preview_ref'),row.pop('cloud_view'))
            for key in ('created_at','updated_at'):row[key]=row[key].isoformat()+'Z'
            row.pop('owner_id');row.pop('row_id');rows.append(row)
        cur.execute("SELECT current_revision,item_count,kind_counts FROM material_release_state WHERE scope_key='global' AND is_deleted=0");state=cur.fetchone()
    result=pack(rows,page_size)
    if result['has_more']:
        if q:result['next_cursor']=encode_cursor(offset+page_size)
        else:
            last=raw_rows[page_size-1];result['next_cursor']=encode_cursor(last['updated_at'],last['row_id'])
    else:result['next_cursor']=None
    if not q and not kind and not readiness:result['total']=state['item_count']
    return {**result,'counts':db.decode(state['kind_counts']) or {},'revision':state['current_revision'],'admin':admin}


def item_file_page(cur,row,cursor,page_size):
    size=bounds(page_size);where='item_id=%s AND item_version=%s AND is_deleted=0';args=[row['row_id'],row['current_version']]
    if cursor:
        file_seq,ident=decode_int_cursor(cursor,2);where+=' AND (file_seq>%s OR (file_seq=%s AND id>%s))';args.extend([file_seq,file_seq,ident])
    cur.execute('SELECT id,file_seq,path,size_bytes AS size FROM material_item_files WHERE '+where+' ORDER BY file_seq,id LIMIT %s',(*args,size+1));rows=cur.fetchall();result=pack(rows,size)
    result['next_cursor']=encode_cursor(rows[size-1]['file_seq'],rows[size-1]['id']) if result['has_more'] else None
    for item in result['items']:item.pop('id');item.pop('file_seq')
    return result


def item_history_page(cur,ident,cursor,page_size):
    size=bounds(page_size);where='item_key=%s AND is_deleted=0';args=[ident]
    if cursor:
        stamp,row_id=decode_time_cursor(cursor);where+=' AND (ctime<%s OR (ctime=%s AND id<%s))';args.extend([stamp,stamp,row_id])
    cur.execute('SELECT id,actor_name,revision,action,ctime AS created_at FROM material_upload_history WHERE '+where+' ORDER BY ctime DESC,id DESC LIMIT %s',(*args,size+1))
    rows=cur.fetchall()
    result=pack(rows,size);result['next_cursor']=encode_cursor(rows[size-1]['created_at'],rows[size-1]['id']) if result['has_more'] else None
    for row in result['items']:row.pop('id');row['created_at']=row['created_at'].isoformat()+'Z'
    return result


@router.get('/items/{ident}')
def detail(ident:str,files_cursor:str|None=None,history_cursor:str|None=None,sync_cursor:str|None=None,page_size:int=0,uid:str=Depends(owner)):
    size=bounds(page_size)
    with db.tx() as cur:
        row=item(cur,ident);row['can_manage']=materials.can_manage(cur,row,uid)
        row['sync']=item_sync_page(cur,row,sync_cursor,size)
        cur.execute("SELECT active_collection,applied_revision,state,error FROM material_search_index_state WHERE scope_key='global' AND is_deleted=0");index=cur.fetchone()
        index['active_indexers']=active_indexer_count(cur)
        index['expected_indexers']=value('MATERIAL_INDEXER_COUNT');row['search_index']=index
        row['permission_hint']='' if row['can_manage'] else ('该素材由系统迁入，没有个人上传者，当前为只读资源。' if not row['owner_id'] else '仅上传者“'+row['created_by_name']+'”可修改或删除这份素材。')
        files=item_file_page(cur,row,files_cursor,page_size)
        history=item_history_page(cur,ident,history_cursor,page_size)
        row.update(file_index=files['items'],upload_history=history['items'],file_pagination={k:v for k,v in files.items() if k!='items'},history_pagination={k:v for k,v in history.items() if k!='items'})
    for key in ('package_ref','preview_ref','owner_id','row_id','current_version'):row.pop(key,None)
    for key in ('created_at','updated_at','deleted_at'):
        if row.get(key):row[key]=row[key].isoformat()+'Z'
    return row


@router.get('/items/{ident}/sync')
def item_sync_status(ident:str,cursor:str|None=None,page_size:int=0,uid:str=Depends(owner)):
    size=bounds(page_size)
    with db.tx() as cur:
        row=item(cur,ident);return item_sync_page(cur,row,cursor,size)


@router.get('/items/{ident}/files')
def item_files(ident:str,cursor:str|None=None,page_size:int=0,uid:str=Depends(owner)):
    with db.tx() as cur:
        row=item(cur,ident);return item_file_page(cur,row,cursor,page_size)


@router.get('/items/{ident}/history')
def item_history(ident:str,cursor:str|None=None,page_size:int=0,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT id FROM material_items WHERE item_key=%s AND is_deleted=0',(ident,))
        if not cur.fetchone():raise HTTPException(404,'素材不存在或已删除')
        return item_history_page(cur,ident,cursor,page_size)


def upload_record(uid,filename):
    ident=db.ident()
    with db.tx() as cur:
        cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0',(uid,));row=cur.fetchone()
        cur.execute("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,%s,%s,'receiving')",(ident,uid,row['username'] if row else '未知用户',filename))
    return ident


def upload_result(ident,status,size,item_id=None,error=None):
    with db.tx() as cur:
        cur.execute("UPDATE material_upload_attempts SET status=%s,size_bytes=%s,item_key=%s,error=%s,mtime=NOW(6) "
                    "WHERE attempt_key=%s AND is_deleted=0 AND status<>'completed'",(status,size,item_id,error,ident))
        if not cur.rowcount:raise RuntimeError('Upload attempt is no longer mutable')


def publish_uploaded(descriptor,uid,ident,size,base_revision):
    with db.tx() as cur:
        revision=materials.lock_state(cur)+1
        if revision!=base_revision+1:raise HTTPException(409,'校验期间素材库发生更新，本次素材尚未入库。请重新上传，系统会按最新素材库重新校验')
        result=materials.publish_item(descriptor,uid,cur=cur,revision=revision)
        materials.record_release(cur,revision)
        cur.execute("UPDATE material_upload_attempts SET status='completed',size_bytes=%s,item_key=%s,error=NULL,mtime=NOW(6) "
                    "WHERE attempt_key=%s AND status='validating' AND is_deleted=0",(size,result['id'],ident))
        if not cur.rowcount:raise RuntimeError('Upload attempt changed before publication')
    return result


@router.post('/uploads',status_code=201)
async def upload(request:Request,filename:str='',uid:str=Depends(owner)):
    filename=Path(filename.replace('\\','/')).name[:255] or '未命名 ZIP'
    ident=await asyncio.to_thread(upload_record,uid,filename);count=0
    try:
        if filename!='未命名 ZIP' and not filename.lower().endswith('.zip'):
            raise HTTPException(422,'请上传 ZIP 素材包；普通图片或视频请在工作台上传。请将包含 manifest.json 的素材文件夹压缩为 ZIP 后重试')
        await asyncio.to_thread(require_space,DATA/'tmp',2*value('LIBRARY_MAX_EXPANDED_BYTES')+2*value('LIBRARY_MAX_PACKAGE_BYTES'))
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as temporary:
            root=Path(temporary);source=root/'upload.zip'
            with source.open('wb') as target:
                async with asyncio.timeout(value('API_UPLOAD_SECONDS')):
                    async for chunk in request.stream():
                        count+=len(chunk)
                        if count>value('LIBRARY_MAX_PACKAGE_BYTES'):raise HTTPException(413,'素材包超过上传大小上限，请拆分为多个包或压缩文件大小后重试')
                        await asyncio.to_thread(target.write,chunk)
            await asyncio.to_thread(upload_result,ident,'validating',count)
            descriptor=await asyncio.to_thread(materials.prepare_upload,source,root,uid)
            from shared.material_sync import validate_candidate
            base_revision=await asyncio.to_thread(validate_candidate,descriptor)
            result=await asyncio.to_thread(publish_uploaded,descriptor,uid,ident,count,base_revision)
            return {**result,'upload_id':ident}
    except Exception as error:
        if isinstance(error,HTTPException):status,reason=error.status_code,str(error.detail)
        elif isinstance(error,OperationError):
            status = 422 if error.failure.phase == 'input_validation' else 503
            reason = error.failure.message+'。'+error.failure.guidance
        elif isinstance(error,TimeoutError):status,reason=408,'接收素材包超时，请检查网络或缩小素材包后重新上传'
        elif isinstance(error,PermissionError):status,reason=403,str(error)
        elif isinstance(error,json.JSONDecodeError):status,reason=422,f'JSON 格式错误：第 {error.lineno} 行、第 {error.colno} 列，{error.msg}。请检查引号、逗号和括号后重新压缩上传'
        elif isinstance(error,materials.MaterialError):status,reason=422,str(error)
        elif isinstance(error,(ValueError,KeyError,TypeError,AttributeError)):status,reason=422,'素材元信息格式错误：'+str(error)+'。请按对应示例包检查字段名称、对象／数组类型和引用文件后重试'
        else:status,reason=503,'上传结果暂时无法确认，请先核对原上传记录并提供记录编号排查'
        reason=reason[:4000]
        try:await asyncio.to_thread(upload_result,ident,'failed',count,error=reason)
        except Exception as record_error:
            diagnostic_event('library.upload.failure_record_unavailable',upload_id=ident,
                             error_type=type(record_error).__name__,original_error_type=type(error).__name__,
                             **exception_details(record_error))
        if isinstance(error,OperationError) or status == 503:
            failure = error.failure if isinstance(error,OperationError) else Failure(
                'material_upload_unconfirmed',reason,'material_upload','先检查原上传记录，避免重复发布',False,'unknown')
            request.scope['xiaobai_http_failure'] = failure
            diagnostic_event('library.upload.failed',upload_id=ident,error_code=failure.code,error_phase=failure.phase,
                             side_effect_state=failure.side_effect_state, **exception_details(error))
            headers = {'X-Upload-Id':ident}
            if status == 503:
                headers['Retry-After'] = str(value('QUEUE_RETRY_SECONDS'))
            return JSONResponse({'detail':reason,'error':failure.public(),'upload_id':ident},status_code=status,
                                headers=headers)
        raise HTTPException(status,reason,headers={'X-Upload-Id':ident,**({'Retry-After':str(value('QUEUE_RETRY_SECONDS'))} if status==503 else {})}) from None


@router.get('/uploads')
def upload_records(cursor:str|None=None,page_size:int=10,q:str='',status:str='',mine:bool=True,uid:str=Depends(owner)):
    page_size=bounds(page_size)
    if len(q)>200:raise HTTPException(422,'上传记录分页参数无效')
    if status not in {'','interrupted','receiving','validating','completed','failed'}:
        raise HTTPException(422,'上传记录状态筛选无效')
    where=['is_deleted=0'];args=[]
    fields='id AS row_id,attempt_key AS id,actor_name,filename,size_bytes,item_key AS item_id,error,ctime AS created_at,mtime AS updated_at, '
    effective="IF(status IN ('receiving','validating') AND mtime<NOW(6)-INTERVAL %s SECOND,'interrupted',status) AS status "
    stale=value('LIBRARY_UPLOAD_STALE_SECONDS')
    with db.tx() as cur:
        personal=mine or not materials.is_admin(cur,uid)
        if personal:where.append('actor_id=%s');args.append(uid)
        index='idx_material_upload_actor' if personal else 'idx_material_upload_list'
        condition=' AND '.join(where)
        if cursor:
            stamp,row_id=decode_time_cursor(cursor);condition+=' AND (ctime<%s OR (ctime=%s AND id<%s))';args.extend([stamp,stamp,row_id])
        source=' FROM material_upload_attempts FORCE INDEX('+index+') WHERE '+condition
        order=' ORDER BY material_upload_attempts.ctime DESC,material_upload_attempts.id DESC LIMIT %s'
        if q or status:
            budget=max(page_size,value('LIBRARY_UPLOAD_SCAN_ROWS'))
            # Keep LIKE in the projection: the index must visit at most budget+1
            # candidates even when no filename matches. MySQL retains collation
            # and wildcard semantics; application filtering sees bounded scalars.
            cur.execute('SELECT id AS row_id,ctime AS created_at,filename LIKE %s AS filename_matches,'+effective+source+order,
                        (q+'%',stale,*args,budget+1))
            candidates=cur.fetchall();more=len(candidates)>budget;candidates=candidates[:budget]
            matches=[row for row in candidates if row['filename_matches'] and (not status or row['status']==status)]
            more=more or len(matches)>page_size
            tail=matches[page_size-1] if len(matches)>page_size else candidates[-1] if candidates else None
            selected=matches[:page_size];rows=[]
            if selected:
                ids=[row['row_id'] for row in selected]
                cur.execute('SELECT '+fields+effective+'FROM material_upload_attempts FORCE INDEX(PRIMARY) WHERE id IN ('+
                            ','.join(['%s']*len(ids))+') AND '+' AND '.join(where),
                            (stale,*ids,*([uid] if personal else [])))
                found={row['row_id']:row for row in cur.fetchall()}
                rows=[found[row_id] for row_id in ids if row_id in found]
        else:
            cur.execute('SELECT '+fields+effective+source+order,(stale,*args,page_size+1))
            rows=cur.fetchall();more=len(rows)>page_size;rows=rows[:page_size];tail=rows[-1] if rows else None
    result={'items':rows,'page_size':page_size,'has_more':more,
            'next_cursor':encode_cursor(tail['created_at'],tail['row_id']) if more and tail else None,
            'search_incomplete':bool(more and len(rows)<page_size)}
    for row in result['items']:
        row.pop('row_id')
        for key in ('created_at','updated_at'):row[key]=row[key].isoformat()+'Z'
        if row['status']=='interrupted':row['error']='上传连接或处理进程已中断。请确认网络正常后重新上传；原文件无需重新制作'
    return result


def _original(ref, *, preview=False):
    try:
        return materials.private_preview(ref) if preview else materials.private_ref(ref)
    except materials.MaterialError as error:
        raise HTTPException(409, str(error)) from None


@router.api_route('/items/{ident}/download', methods=['GET', 'HEAD'])
def download(ident:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:row=item(cur,ident)
    return media_response(request,row['slug']+'.zip','application/zip',_original(row['package_ref']),download=True)


@router.get('/examples')
def examples(cursor:str|None=None,page_size:int=0,uid:str=Depends(owner)):
    size=bounds(page_size);where='is_deleted=0';args=[]
    if cursor:
        kind,row_id=decode_cursor(cursor,2)
        try:row_id=int(row_id)
        except (TypeError,ValueError):raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None
        where+=' AND (kind>%s OR (kind=%s AND id>%s))';args.extend([kind,kind,row_id])
    with db.tx() as cur:
        cur.execute('SELECT id,kind,title,description,filename FROM material_examples FORCE INDEX(idx_material_example_kind_page) WHERE '+where+' ORDER BY kind,id LIMIT %s',(*args,size+1));rows=cur.fetchall()
    for row in rows:row['download_url']='./api/library/examples/'+row['kind']+'/download'
    result=pack(rows,size);result['next_cursor']=encode_cursor(rows[size-1]['kind'],rows[size-1]['id']) if result['has_more'] else None
    for row in result['items']:row.pop('id')
    return result


@router.api_route('/examples/{kind}/download', methods=['GET', 'HEAD'])
def example_download(kind:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT filename,object_ref FROM material_examples WHERE kind=%s AND is_deleted=0',(kind,));row=cur.fetchone()
    if not row:raise HTTPException(404,'该类示例包尚未发布')
    return media_response(request,row['filename'],'application/zip',_original(db.decode(row['object_ref'])),download=True)


@router.api_route('/items/{ident}/preview', methods=['GET', 'HEAD'])
def preview(ident:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:row=item(cur,ident)
    if not row['preview_ref']:raise HTTPException(404,'暂无预览图')
    p=row['preview_ref']
    ref = _original(p, preview=True)
    return media_response(request,'preview',p['media_type'],ref)


@router.delete('/items/{ident}')
def delete(ident:str,uid:str=Depends(owner)):
    try:return materials.remove(ident,uid)
    except FileNotFoundError as error:raise HTTPException(404,str(error)) from None
    except PermissionError as error:raise HTTPException(403,str(error)) from None
    except materials.MaterialError as error:raise HTTPException(409,str(error)) from None


@router.get('/sync-status')
def sync_status(cursor:str|None=None,page_size:int=0,references_cursor:str|None=None,indexers_cursor:str|None=None,uid:str=Depends(owner)):
    size=bounds(page_size)
    ref_cursor=decode_int_cursor(references_cursor,2) if references_cursor else None
    with db.tx() as cur:
        node_where="is_deleted=0 AND service>''";node_args=[]
        if cursor:
            service,node,row_id=decode_cursor(cursor,3)
            try:row_id=int(row_id)
            except (TypeError,ValueError):raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None
            node_where+=' AND (service>%s OR (service=%s AND (node>%s OR (node=%s AND id>%s))))';node_args.extend([service,service,node,node,row_id])
        cur.execute("SELECT id,node,revision,checked_at,synced_at,error,service,pid,state,(state<>'stopped' AND checked_at>NOW(6)-INTERVAL %s SECOND) AS active "
                    "FROM material_sync_status FORCE INDEX(idx_material_sync_page) WHERE "+node_where+" ORDER BY service,node,id LIMIT %s",
                    (value('LIBRARY_SYNC_SECONDS')*3,*node_args,size+1));rows=cur.fetchall()
        active={role:0 for role in ('api','dsh-worker','media-worker')}
        for node in recent_sync_nodes(cur):active[node['service']]=active.get(node['service'],0)+1
        refs,next_ref=materials.active_references(cur,limit=size,cursor=ref_cursor)
        indexer_where='is_deleted=0';indexer_args=[]
        if indexers_cursor:
            node,row_id=decode_cursor(indexers_cursor,2)
            try:row_id=int(row_id)
            except (TypeError,ValueError):raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None
            indexer_where+=' AND (node>%s OR (node=%s AND id>%s))';indexer_args.extend([node,node,row_id])
        cur.execute("SELECT id,node,pid,state,active_collection,applied_revision,lease_until,error,heartbeat_at,heartbeat_at>NOW(6)-INTERVAL %s SECOND AS active "
                    "FROM material_indexer_process_status FORCE INDEX(idx_material_indexer_page) WHERE "+indexer_where+" ORDER BY node,id LIMIT %s",
                    (value('LIBRARY_INDEX_PROCESS_STALE_SECONDS'),*indexer_args,size+1));indexers=cur.fetchall()
    for row in rows:
        for key in ('checked_at','synced_at'):
            if row[key]:row[key]=row[key].isoformat()+'Z'
    expected={role:value(option) for role,option in (('api','API_INSTANCE_COUNT'),('dsh-worker','DSH_WORKER_COUNT'),('media-worker','MEDIA_WORKER_COUNT'))}
    page_result=pack(rows,size);page_items=page_result.pop('items')
    page_result['next_cursor']=encode_cursor(page_items[-1]['service'],page_items[-1]['node'],page_items[-1]['id']) if page_result['has_more'] else None
    for row in page_items:row.pop('id')
    for row in indexers:
        for key in ('lease_until','heartbeat_at'):
            if row[key]:row[key]=row[key].isoformat()+'Z'
    indexer_result=pack(indexers,size);indexer_items=indexer_result.pop('items')
    indexer_result['next_cursor']=encode_cursor(indexer_items[-1]['node'],indexer_items[-1]['id']) if indexer_result['has_more'] else None
    for row in indexer_items:row.pop('id')
    return {'nodes':page_items,'active_counts':active,'expected':expected,'task_references':refs,
            'indexers':indexer_items,'expected_indexers':value('MATERIAL_INDEXER_COUNT'),
            'interval_seconds':value('LIBRARY_SYNC_SECONDS'),'pagination':page_result,
            'references_pagination':{'has_more':next_ref is not None,'next_cursor':encode_cursor(*next_ref) if next_ref else None},'indexers_pagination':indexer_result}
