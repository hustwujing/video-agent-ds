"""Authenticated material library management."""
import asyncio
from pathlib import Path
import tempfile

from fastapi import APIRouter,Depends,HTTPException,Request
from .auth import owner
from .studio import media_response
from shared import db,materials
from shared.runtime_config import value
from shared.settings import DATA

router=APIRouter(prefix='/api/library')


def item(cur,ident):
    cur.execute('SELECT * FROM material_items WHERE id=%s AND deleted_at IS NULL',(ident,))
    row=cur.fetchone()
    if not row:raise HTTPException(404,'素材不存在或已删除')
    return materials.decode(row)


@router.get('/items')
def listing(q:str='',kind:str='',readiness:str='',page:int=1,page_size:int=24,uid:str=Depends(owner)):
    if len(q)>200 or not 1<=page_size<=100 or page<1:raise HTTPException(422,'筛选参数无效')
    where=['deleted_at IS NULL'];args=[]
    if q:
        where.append('(title LIKE %s OR description LIKE %s OR entity_id LIKE %s OR CAST(tags AS CHAR) LIKE %s)');args.extend(['%'+q+'%']*4)
    if kind:
        if kind not in materials.KINDS:raise HTTPException(422,'素材分类无效')
        where.append('kind=%s');args.append(kind)
    if readiness:where.append('readiness=%s');args.append(readiness)
    condition=' AND '.join(where)
    with db.tx() as cur:
        admin=materials.is_admin(cur,uid)
        cur.execute('SELECT COUNT(*) AS n FROM material_items WHERE '+condition,args);total=cur.fetchone()['n']
        cur.execute("SELECT id,kind,slug,entity_id,title,description,tags,readiness,file_count,size_bytes,owner_id,revision,preview_ref,updated_at FROM material_items WHERE "+condition+" ORDER BY (preview_ref IS NULL),FIELD(kind,'blueprint','character','squad','shared'),updated_at DESC,id LIMIT %s OFFSET %s",(*args,page_size,(page-1)*page_size))
        rows=[]
        for raw in cur.fetchall():
            row=materials.decode(raw);row['can_manage']=admin or row['owner_id']==uid
            row['preview_url']='./api/library/items/'+row['id']+'/preview' if row.pop('preview_ref') else None
            row['updated_at']=row['updated_at'].isoformat();row.pop('owner_id');rows.append(row)
        cur.execute('SELECT kind,COUNT(*) AS n FROM material_items WHERE deleted_at IS NULL GROUP BY kind');counts={r['kind']:r['n'] for r in cur.fetchall()}
        cur.execute('SELECT revision FROM material_state WHERE id=1');revision=cur.fetchone()['revision']
    return {'items':rows,'total':total,'page':page,'page_size':page_size,'counts':counts,'revision':revision,'admin':admin}


@router.get('/items/{ident}')
def detail(ident:str,uid:str=Depends(owner)):
    with db.tx() as cur:
        row=item(cur,ident);row['can_manage']=materials.can_manage(cur,row,uid)
    for key in ('package_ref','preview_ref','owner_id'):row.pop(key,None)
    for key in ('created_at','updated_at','deleted_at'):
        if row.get(key):row[key]=row[key].isoformat()
    return row


@router.post('/uploads',status_code=201)
async def upload(request:Request,uid:str=Depends(owner)):
    limit=value('LIBRARY_MAX_PACKAGE_BYTES')
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as temporary:
        root=Path(temporary);source=root/'upload.zip';count=0
        with source.open('wb') as target:
            async for chunk in request.stream():
                count+=len(chunk)
                if count>limit:raise HTTPException(413,'素材包超过上传大小上限')
                target.write(chunk)
        try:
            descriptor=await asyncio.to_thread(materials.prepare_upload,source,root)
            return await asyncio.to_thread(materials.publish_item,descriptor,uid)
        except PermissionError as error:raise HTTPException(403,str(error)) from None
        except (ValueError,KeyError,TypeError) as error:raise HTTPException(422,str(error)[:300]) from None


@router.get('/items/{ident}/download')
def download(ident:str,request:Request,uid:str=Depends(owner)):
    with db.tx() as cur:row=item(cur,ident)
    return media_response(request,row['slug']+'.zip','application/zip',row['package_ref'],download=True)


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
def sync_status(uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT node,revision,checked_at,synced_at,error FROM material_sync_status ORDER BY node')
        rows=cur.fetchall();refs=materials.active_references(cur)
    for row in rows:
        for key in ('checked_at','synced_at'):
            if row[key]:row[key]=row[key].isoformat()
    return {'nodes':rows,'task_references':refs,'interval_seconds':value('LIBRARY_SYNC_SECONDS')}
