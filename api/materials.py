"""Authenticated material library management."""
import asyncio
from pathlib import Path
import tempfile
import json

from fastapi import APIRouter,Depends,HTTPException,Request
from fastapi.responses import JSONResponse
from .auth import owner
from .pagination import bounds,pack
from .studio import media_response
from shared import db,materials,telemetry as obs
from shared.storage_budget import require_space
from shared.errors import OperationError
from shared.runtime_config import value
from shared.settings import DATA

router=APIRouter(prefix='/api/library')


def active_sync_nodes(cur):
    cur.execute("SELECT node,service,pid,state,revision,checked_at,error FROM material_sync_status "
                "WHERE service<>'' AND state<>'stopped' AND checked_at>NOW(6)-INTERVAL %s SECOND "
                "ORDER BY service,node",(value('LIBRARY_SYNC_SECONDS')*3,))
    return cur.fetchall()


def item_sync(revision,nodes,*,details=False):
    expected={role:value(option) for role,option in (('api','API_INSTANCE_COUNT'),('dsh-worker','DSH_WORKER_COUNT'),
                                                     ('edit-worker','EDIT_WORKER_COUNT'),('generation-worker','GENERATION_WORKER_COUNT'))}
    rows=[];ready=0;errors=0
    for node in nodes:
        synced=node['state']=='ready' and node['revision']>=revision
        ready+=int(synced);errors+=int(node['state']=='error')
        if details:
            rows.append({'node':node['node'],'service':node['service'],'pid':node['pid'],'state':node['state'],
                         'applied_revision':node['revision'],'synced':synced,'error':node['error'],
                         'checked_at':node['checked_at'].isoformat()+'Z'})
    expected_total=sum(expected.values())
    result={'ready':ready,'reported':len(nodes),'expected':expected_total,'expected_by_service':expected,'errors':errors,
            'metadata_state':'ready' if ready==expected_total and len(nodes)==expected_total else 'pending'}
    if details:result['nodes']=rows
    return result


def item(cur,ident):
    cur.execute('SELECT id,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_count,size_bytes,owner_id,revision,created_at,updated_at,deleted_at,created_by_name,last_uploaded_by FROM material_items WHERE id=%s AND deleted_at IS NULL',(ident,))
    row=cur.fetchone()
    if not row:raise HTTPException(404,'素材不存在或已删除')
    return materials.decode(row)


@router.get('/items')
def listing(q:str='',kind:str='',readiness:str='',page:int=1,page_size:int=24,uid:str=Depends(owner)):
    page_size,offset=bounds(page,page_size)
    if len(q)>200:raise HTTPException(422,'筛选参数无效')
    where=['deleted_at IS NULL'];args=[]
    if q:
        where.append('(title LIKE %s OR description LIKE %s OR entity_id LIKE %s OR CAST(tags AS CHAR) LIKE %s OR created_by_name LIKE %s OR last_uploaded_by LIKE %s)');args.extend(['%'+q+'%']*6)
    if kind:
        if kind not in materials.KINDS:raise HTTPException(422,'素材分类无效')
        where.append('kind=%s');args.append(kind)
    if readiness:where.append('readiness=%s');args.append(readiness)
    condition=' AND '.join(where)
    with db.tx() as cur:
        admin=materials.is_admin(cur,uid)
        cur.execute('SELECT COUNT(*) AS n FROM material_items WHERE '+condition,args);total=cur.fetchone()['n']
        cur.execute("SELECT id,kind,slug,entity_id,title,description,tags,readiness,file_count,size_bytes,owner_id,revision,preview_ref,created_at,updated_at,created_by_name,last_uploaded_by FROM material_items WHERE "+condition+" ORDER BY (preview_ref IS NULL),FIELD(kind,'blueprint','character','squad','shared'),updated_at DESC,id LIMIT %s OFFSET %s",(*args,page_size,(page-1)*page_size))
        rows=[]
        for raw in cur.fetchall():
            row=materials.decode(raw);row['can_manage']=materials.can_manage(cur,row,uid)
            row['preview_url']='./api/library/items/'+row['id']+'/preview' if row.pop('preview_ref') else None
            for key in ('created_at','updated_at'):row[key]=row[key].isoformat()+'Z'
            row.pop('owner_id');rows.append(row)
        cur.execute('SELECT kind,COUNT(*) AS n FROM material_items WHERE deleted_at IS NULL GROUP BY kind');counts={r['kind']:r['n'] for r in cur.fetchall()}
        cur.execute('SELECT revision FROM material_state WHERE id=1');revision=cur.fetchone()['revision']
    return {**pack(rows,page,page_size,total=total),'counts':counts,'revision':revision,'admin':admin}


def item_file_page(cur,ident,page,page_size):
    size,offset=bounds(page,page_size)
    cur.execute("SELECT f.path,f.size FROM material_items m JOIN JSON_TABLE(m.file_index,'$[*]' "
                "COLUMNS(n FOR ORDINALITY,path VARCHAR(4096) PATH '$.path',size BIGINT PATH '$.size')) f "
                "WHERE m.id=%s AND m.deleted_at IS NULL ORDER BY f.n LIMIT %s OFFSET %s",(ident,size+1,offset))
    return pack(cur.fetchall(),page,size)


def item_history_page(cur,ident,page,page_size):
    size,offset=bounds(page,page_size)
    cur.execute('SELECT actor_name,revision,action,created_at FROM material_upload_history WHERE item_id=%s ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s',(ident,size+1,offset))
    rows=cur.fetchall()
    for row in rows:row['created_at']=row['created_at'].isoformat()+'Z'
    return pack(rows,page,size)


@router.get('/items/{ident}')
def detail(ident:str,files_page:int=1,history_page:int=1,page_size:int=0,uid:str=Depends(owner)):
    with db.tx() as cur:
        row=item(cur,ident);row['can_manage']=materials.can_manage(cur,row,uid)
        row['sync']=item_sync(row['revision'],active_sync_nodes(cur),details=True)
        row['permission_hint']='' if row['can_manage'] else ('该素材由系统迁入，没有个人上传者，当前为只读资源。' if not row['owner_id'] else '仅上传者“'+row['created_by_name']+'”可修改或删除这份素材。')
        files=item_file_page(cur,ident,files_page,page_size)
        history=item_history_page(cur,ident,history_page,page_size)
        row.update(file_index=files['items'],upload_history=history['items'],file_pagination={k:v for k,v in files.items() if k!='items'},history_pagination={k:v for k,v in history.items() if k!='items'})
    for key in ('package_ref','preview_ref','owner_id'):row.pop(key,None)
    for key in ('created_at','updated_at','deleted_at'):
        if row.get(key):row[key]=row[key].isoformat()+'Z'
    return row


@router.get('/items/{ident}/files')
def item_files(ident:str,page:int=1,page_size:int=0,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT id FROM material_items WHERE id=%s AND deleted_at IS NULL',(ident,))
        if not cur.fetchone():raise HTTPException(404,'素材不存在或已删除')
        return item_file_page(cur,ident,page,page_size)


@router.get('/items/{ident}/history')
def item_history(ident:str,page:int=1,page_size:int=0,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT id FROM material_items WHERE id=%s AND deleted_at IS NULL',(ident,))
        if not cur.fetchone():raise HTTPException(404,'素材不存在或已删除')
        return item_history_page(cur,ident,page,page_size)


def upload_record(uid,filename):
    ident=db.ident()
    with db.tx() as cur:
        cur.execute('SELECT username FROM accounts WHERE id=%s',(uid,));row=cur.fetchone()
        cur.execute("INSERT INTO material_upload_attempts(id,actor_id,actor_name,filename,status) VALUES(%s,%s,%s,%s,'receiving')",(ident,uid,row['username'] if row else '未知用户',filename))
    return ident


def upload_result(ident,status,size,item_id=None,error=None):
    with db.tx() as cur:
        cur.execute('UPDATE material_upload_attempts SET status=%s,size_bytes=%s,item_id=%s,error=%s WHERE id=%s',(status,size,item_id,error,ident))


def publish_uploaded(descriptor,uid,ident,size,base_revision):
    with db.tx() as cur:
        revision=materials.lock_state(cur)+1
        if revision!=base_revision+1:raise HTTPException(409,'校验期间素材库发生更新，本次素材尚未入库。请重新上传，系统会按最新素材库重新校验')
        result=materials.publish_item(descriptor,uid,cur=cur,revision=revision)
        materials.record_release(cur,revision)
        cur.execute("UPDATE material_upload_attempts SET status='completed',size_bytes=%s,item_id=%s,error=NULL WHERE id=%s",(size,result['id'],ident))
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
        elif isinstance(error,OperationError):status,reason=503,error.failure.message+'。'+error.failure.guidance
        elif isinstance(error,TimeoutError):status,reason=408,'接收素材包超时，请检查网络或缩小素材包后重新上传'
        elif isinstance(error,PermissionError):status,reason=403,str(error)
        elif isinstance(error,json.JSONDecodeError):status,reason=422,f'JSON 格式错误：第 {error.lineno} 行、第 {error.colno} 列，{error.msg}。请检查引号、逗号和括号后重新压缩上传'
        elif isinstance(error,materials.MaterialError):status,reason=422,str(error)
        elif isinstance(error,(ValueError,KeyError,TypeError,AttributeError)):status,reason=422,'素材元信息格式错误：'+str(error)+'。请按对应示例包检查字段名称、对象／数组类型和引用文件后重试'
        else:status,reason=503,'上传处理暂时失败，素材尚未完成入库。请稍后重试，仍失败时提供上传记录编号排查'
        reason=reason[:4000]
        try:await asyncio.to_thread(upload_result,ident,'failed',count,error=reason)
        except Exception as record_error:
            obs.event('library.upload.failure_record_unavailable',upload_id=ident,error_type=type(record_error).__name__,original_error_type=type(error).__name__)
        if isinstance(error,OperationError):
            return JSONResponse({'detail':reason,'error':error.failure.public(),'upload_id':ident},status_code=status,
                                headers={'X-Upload-Id':ident,'Retry-After':str(value('QUEUE_RETRY_SECONDS'))})
        raise HTTPException(status,reason,headers={'X-Upload-Id':ident,**({'Retry-After':str(value('QUEUE_RETRY_SECONDS'))} if status==503 else {})}) from None


@router.get('/uploads')
def upload_records(page:int=1,page_size:int=10,q:str='',status:str='',mine:bool=True,uid:str=Depends(owner)):
    page_size,offset=bounds(page,page_size)
    if len(q)>200:raise HTTPException(422,'上传记录分页参数无效')
    where=['1=1'];args=[]
    with db.tx() as cur:
        if mine or not materials.is_admin(cur,uid):where.append('actor_id=%s');args.append(uid)
        if q:where.append('(filename LIKE %s OR actor_name LIKE %s)');args.extend(['%'+q+'%']*2)
        if status:
            if status=='interrupted':
                where.append("status IN ('receiving','validating') AND updated_at<NOW(6)-INTERVAL %s SECOND");args.append(value('LIBRARY_UPLOAD_STALE_SECONDS'))
            elif status in {'receiving','validating','completed','failed'}:
                where.append('status=%s');args.append(status)
                if status in {'receiving','validating'}:where.append('updated_at>=NOW(6)-INTERVAL %s SECOND');args.append(value('LIBRARY_UPLOAD_STALE_SECONDS'))
            else:raise HTTPException(422,'上传记录状态筛选无效')
        condition=' AND '.join(where)
        cur.execute('SELECT COUNT(*) AS n FROM material_upload_attempts WHERE '+condition,args);total=cur.fetchone()['n']
        cur.execute("SELECT id,actor_name,filename,size_bytes,item_id,error,created_at,updated_at, "
                    "IF(status IN ('receiving','validating') AND updated_at<NOW(6)-INTERVAL %s SECOND,'interrupted',status) AS status "
                    'FROM material_upload_attempts WHERE '+condition+' ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s',
                    (value('LIBRARY_UPLOAD_STALE_SECONDS'),*args,page_size,(page-1)*page_size))
        rows=cur.fetchall()
    for row in rows:
        for key in ('created_at','updated_at'):row[key]=row[key].isoformat()+'Z'
        if row['status']=='interrupted':row['error']='上传连接或处理进程已中断。请确认网络正常后重新上传；原文件无需重新制作'
    return pack(rows,page,page_size,total=total)


@router.get('/items/{ident}/download')
def download(ident:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:row=item(cur,ident)
    return media_response(request,row['slug']+'.zip','application/zip',row['package_ref'],download=True)


@router.get('/examples')
def examples(page:int=1,page_size:int=0,uid:str=Depends(owner)):
    size,offset=bounds(page,page_size)
    with db.tx() as cur:
        cur.execute('SELECT kind,title,description,filename FROM material_examples ORDER BY kind LIMIT %s OFFSET %s',(size+1,offset));rows=cur.fetchall()
    for row in rows:row['download_url']='./api/library/examples/'+row['kind']+'/download'
    return pack(rows,page,size)


@router.get('/examples/{kind}/download')
def example_download(kind:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT filename,object_ref FROM material_examples WHERE kind=%s',(kind,));row=cur.fetchone()
    if not row:raise HTTPException(404,'该类示例包尚未发布')
    return media_response(request,row['filename'],'application/zip',db.decode(row['object_ref']),download=True)


@router.get('/items/{ident}/preview')
def preview(ident:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:row=item(cur,ident)
    if not row['preview_ref']:raise HTTPException(404,'暂无预览图')
    p=row['preview_ref']
    return media_response(request,'preview',p['media_type'],p['ref'])


@router.delete('/items/{ident}')
def delete(ident:str,uid:str=Depends(owner)):
    try:return materials.remove(ident,uid)
    except FileNotFoundError as error:raise HTTPException(404,str(error)) from None
    except PermissionError as error:raise HTTPException(403,str(error)) from None
    except materials.MaterialError as error:raise HTTPException(409,str(error)) from None


@router.get('/sync-status')
def sync_status(page:int=1,page_size:int=0,references_page:int=1,uid:str=Depends(owner)):
    size,offset=bounds(page,page_size);_,ref_offset=bounds(references_page,size)
    with db.tx() as cur:
        cur.execute("SELECT node,revision,checked_at,synced_at,error,service,pid,state, "
                    "(state<>'stopped' AND checked_at>NOW(6)-INTERVAL %s SECOND) AS active "
                    "FROM material_sync_status WHERE service<>'' ORDER BY active DESC,service,node LIMIT %s OFFSET %s",(value('LIBRARY_SYNC_SECONDS')*3,size+1,offset))
        rows=cur.fetchall()
        cur.execute("SELECT service,SUM(state<>'stopped' AND checked_at>NOW(6)-INTERVAL %s SECOND) AS n FROM material_sync_status WHERE service<>'' GROUP BY service",(value('LIBRARY_SYNC_SECONDS')*3,))
        active={r['service']:int(r['n']) for r in cur.fetchall()}
        refs=materials.active_references(cur,limit=size+1,offset=ref_offset)
    for row in rows:
        for key in ('checked_at','synced_at'):
            if row[key]:row[key]=row[key].isoformat()+'Z'
    expected={role:value(option) for role,option in (('api','API_INSTANCE_COUNT'),('dsh-worker','DSH_WORKER_COUNT'),('edit-worker','EDIT_WORKER_COUNT'),('generation-worker','GENERATION_WORKER_COUNT'))}
    page_result=pack(rows,page,size)
    ref_result=pack([{'revision':v,'count':n} for v,n in refs.items()],references_page,size)
    return {'nodes':page_result.pop('items'),'active_counts':active,'expected':expected,'task_references':{r['revision']:r['count'] for r in ref_result.pop('items')},
            'interval_seconds':value('LIBRARY_SYNC_SECONDS'),'pagination':page_result,'references_pagination':ref_result}
