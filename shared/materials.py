"""MySQL metadata and immutable, content-addressed BOSS material packages."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tempfile
import zipfile

from . import db
from .objects import ObjectStore
from .runtime_config import value
from .settings import DATA

KINDS={'blueprint':'视频模板','character':'角色','squad':'角色小队','shared':'共享资源'}
FIELDS='id,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_index,file_count,size_bytes,owner_id,revision'
JSON_FIELDS={'tags','metadata','package_ref','preview_ref','file_index'}


class MaterialError(ValueError):pass


def store():
    result=ObjectStore('bos')
    result.prefix=os.getenv('XIAOBAI_LIBRARY_BOS_PREFIX',result.prefix.rstrip('/')+'/library').strip('/')
    return result


def decode(row):
    return {key:db.decode(val) if key in JSON_FIELDS else val for key,val in row.items()}


def safe_name(name):
    path=PurePosixPath(name)
    if len(name.encode('utf-8'))>value('LIBRARY_PATH_MAX_BYTES'):
        raise MaterialError('素材包内文件路径过长，请缩短文件名和目录层级后重试')
    if (not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix()!=name
            or '\\' in name or ':' in path.parts[0] or any(ord(c)<32 for c in name)):
        raise MaterialError('素材包包含不安全的文件路径。请使用包内相对路径，不要使用绝对路径、反斜线或 .. 上级目录')
    return name


def identifier(name):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(name)):raise MaterialError('素材标识只能包含字母、数字、下划线和短横线。请修改 blueprint_id／pack_id 和 library.json 的 slug；中文名称写在 title 或 canonical_name')
    return name


def unpack(archive,destination):
    total=0;seen=set();files=[]
    try:
        with open(archive,'rb') as source:
            source.seek(0,2);length=source.tell()
            source.seek(max(0,length-65557));tail=source.read(65557)
        end=tail.rfind(b'PK\x05\x06')
        if end<0 or len(tail)-end<22:raise MaterialError('ZIP 文件表缺失，请重新压缩上传')
        _,disk,central_disk,on_disk,entries,directory_bytes,offset,comment=struct.unpack_from('<4s4H2IH',tail,end)
        if disk or central_disk or on_disk!=entries or entries==65535 or offset==0xffffffff:
            raise MaterialError('不支持多卷或 ZIP64 素材包，请拆分为较小 ZIP 后上传')
        if entries>value('LIBRARY_MAX_FILES') or directory_bytes>value('LIBRARY_ZIP_DIRECTORY_BYTES'):
            raise MaterialError('素材包文件表过大，请减少文件数或缩短文件路径后重新压缩')
        with zipfile.ZipFile(archive) as package:
            if len(package.infolist())>value('LIBRARY_MAX_FILES'):raise MaterialError('素材包文件数量过多')
            for entry in package.infolist():
                name=entry.filename.rstrip('/')
                safe_name(name)
                mode=entry.external_attr>>16
                if stat.S_ISLNK(mode) or entry.flag_bits&1:raise MaterialError('素材包不支持符号链接或加密文件')
                if entry.is_dir():continue
                if name in seen:raise MaterialError('素材包有重名文件')
                seen.add(name);total+=entry.file_size
                if total>value('LIBRARY_MAX_EXPANDED_BYTES'):raise MaterialError('素材包解压后超过大小上限')
                path=destination/name;path.parent.mkdir(parents=True,exist_ok=True)
                with package.open(entry) as source,path.open('wb') as target:
                    count=0
                    while chunk:=source.read(1024*1024):
                        count+=len(chunk)
                        if count>entry.file_size:raise MaterialError('素材文件大小不符')
                        target.write(chunk)
                files.append({'path':name,'size':entry.file_size})
    except (zipfile.BadZipFile,RuntimeError) as error:
        raise MaterialError('ZIP 素材包损坏或无法读取') from error
    return files


def describe(folder, *, kind=None,slug=None):
    json_files=list(folder.rglob('*.json'))
    json_bytes=sum(p.stat().st_size for p in json_files)
    if json_bytes>value('LIBRARY_ITEM_JSON_BYTES') or (kind=='shared' and json_bytes>value('LIBRARY_METADATA_BYTES')):
        raise MaterialError('素材包内 JSON 总量超过配置上限，请减少元信息或拆分素材包后重试')
    for data_file in json_files:
        if data_file.stat().st_size>value('LIBRARY_METADATA_BYTES'):raise MaterialError('JSON 文件超过大小上限')
        json.loads(data_file.read_text())
    if kind=='shared':
        if slug not in {'shared_assets','platform'}:raise MaterialError('共享资源目录必须是 shared_assets 或 platform')
        metadata={p.relative_to(folder).as_posix():json.loads(p.read_text()) for p in folder.rglob('*.json')}
        entity_id=slug;title={'shared_assets':'共享剪辑、画风与声音资源','platform':'模型适配规则'}[slug]
    else:
        path=folder/'manifest.json'
        if not path.is_file() or path.stat().st_size>value('LIBRARY_METADATA_BYTES'):
            raise MaterialError('素材包根目录需要有效的 manifest.json')
        metadata=json.loads(path.read_text())
        if not isinstance(metadata,dict):raise MaterialError('manifest.json 必须是 JSON 对象，不能是数组或字符串。请参考同类素材下载包的元信息格式')
        schema=metadata.get('schema_version')
        if schema=='template.blueprint/v2':kind='blueprint';entity_id=metadata.get('blueprint_id');title=metadata.get('title')
        elif schema=='template.character/v2':
            kind='squad' if metadata.get('entry_type')=='多人小队' else 'character'
            entity_id=metadata.get('pack_id');title=metadata.get('canonical_name')
        else:raise MaterialError('manifest.json 的 schema_version 无效：'+str(schema)+'。支持 template.blueprint/v2 或 template.character/v2；请参考素材馆下载包中的 manifest.json 补全字段')
        identifier(entity_id)
        required=('template_category','source_video_mode','sound_mode','base_visual_style','default_aspect_ratio','slots','variants') if kind=='blueprint' else ('entry_type','visual_domain')
        missing=[key for key in required if key not in metadata]
        if missing:raise MaterialError('manifest.json 缺少字段：'+', '.join(missing)+'。请参考同类素材的下载包补全后重新压缩上传')
        if kind=='blueprint':
            for slot in metadata.get('slots',[]):
                if any(k not in slot for k in ('slot_id','slot_type','role_name','default_action')):raise MaterialError('模板角色槽位字段不完整')
            for variant in metadata.get('variants',{}).values():
                if any(k not in variant for k in ('title','hero_smoke_shot_id')):raise MaterialError('模板变体字段不完整')
        for name in (metadata.get('files') or {}).values():
            if isinstance(name,str):
                safe_name(name)
                if not (folder/name).is_file():raise MaterialError('素材包缺少文件：'+name+'。请将该文件放到包内对应位置，或修正 manifest.json 中 files 的相对路径')
    slug=identifier(slug or entity_id)
    if not isinstance(title,str) or not title.strip() or len(title)>200:raise MaterialError('素材名称需为 1–200 个字符')
    retrieval=metadata.get('retrieval') or {}
    tags=list(dict.fromkeys(str(t)[:80] for t in [*metadata.get('aliases',[]),*retrieval.get('tags',[])]))[:100]
    description='；'.join(str(t) for t in retrieval.get('trigger_scenarios',[]))[:4000]
    return {'kind':kind,'slug':slug,'entity_id':entity_id,'title':title,'description':description,
            'tags':tags,'readiness':str(metadata.get('asset_readiness','ready'))[:32],'metadata':metadata}


def package_folder(folder,output, *, kind=None,slug=None):
    descriptor=describe(folder,kind=kind,slug=slug)
    files=[]
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=1) as package:
        package.writestr('library.json',json.dumps({'kind':descriptor['kind'],'slug':descriptor['slug']},ensure_ascii=False))
        for path in sorted(folder.rglob('*')):
            if path.is_symlink():raise MaterialError('素材目录不允许符号链接')
            if not path.is_file() or any(p.startswith('.') or p=='__pycache__' for p in path.relative_to(folder).parts):continue
            name=path.relative_to(folder).as_posix();safe_name(name)
            package.write(path,'files/'+name);files.append({'path':name,'size':path.stat().st_size})
    descriptor['file_index']=files
    descriptor['file_count']=len(files);descriptor['size_bytes']=sum(f['size'] for f in files)
    return descriptor


def prepare_upload(source,work,uid=None):
    extracted=work/'unpacked';extracted.mkdir()
    unpack(source,extracted)
    envelope=extracted/'library.json'
    if envelope.is_file():
        if envelope.stat().st_size>4096:raise MaterialError('素材包描述过大')
        config=json.loads(envelope.read_text());folder=extracted/'files'
        if not folder.is_dir():raise MaterialError('素材包缺少 files 目录')
        slug=config.get('slug');kind=config.get('kind')
    else:
        candidates=list(extracted.rglob('manifest.json'))
        if not candidates:raise MaterialError('ZIP 内没有 manifest.json。请将一个完整的模板或角色文件夹压缩上传，包含元信息与配套文件；普通图片或视频请在工作台上传。可先下载一个同类素材包参考结构')
        if len(candidates)>1:raise MaterialError(f'ZIP 内检测到 {len(candidates)} 个 manifest.json。每个包应只包含一个模板或角色，请分别压缩为多个 ZIP 后一起选择上传')
        folder=candidates[0].parent;slug=folder.name if folder!=extracted and re.fullmatch(r'[A-Za-z0-9_-]{1,100}',folder.name) else None;kind=None
    packed=work/'package.zip';descriptor=package_folder(folder,packed,kind=kind,slug=slug)
    if uid is not None:authorize_update(descriptor,uid)
    return upload_files(descriptor,packed,folder)


def upload_files(descriptor,archive,folder):
    boss=store();descriptor['package_ref']=boss.put(archive);descriptor['preview_ref']=None
    covers=sorted(p for p in folder.rglob('*') if p.is_file() and p.suffix.lower() in {'.jpg','.jpeg','.png','.webp'})
    covers.sort(key=lambda p:('cover' not in p.name and 'three_view' not in p.name,len(p.parts)))
    if covers and covers[0].stat().st_size<=value('LIBRARY_PREVIEW_BYTES'):
        descriptor['preview_ref']={'ref':boss.put(covers[0]),'media_type':{'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[covers[0].suffix.lower()]}
    return descriptor


def lock_state(cur):
    cur.execute('SELECT revision FROM material_state WHERE id=1 FOR UPDATE')
    return cur.fetchone()['revision']


def snapshot_rows(cur):
    # Reject before fetchall/JSON decoding can multiply metadata memory.
    cur.execute("SELECT COUNT(*) AS n,COALESCE(SUM(OCTET_LENGTH(metadata)+OCTET_LENGTH(file_index)+OCTET_LENGTH(tags)+OCTET_LENGTH(package_ref)+COALESCE(OCTET_LENGTH(preview_ref),0)+4096),0) AS bytes FROM material_items WHERE deleted_at IS NULL")
    size=cur.fetchone()
    if size['n']>value('LIBRARY_MAX_ITEMS') or size['bytes']>value('LIBRARY_CATALOG_MAX_BYTES'):
        raise MaterialError('素材库元信息超过配置容量，本次更新未发布；请联系管理员调整容量')
    cur.execute('SELECT '+FIELDS+' FROM material_items WHERE deleted_at IS NULL ORDER BY kind,slug')
    return [decode(row) for row in cur.fetchall()]


def record_release(cur,revision):
    rows=snapshot_rows(cur)
    characters={r['entity_id'] for r in rows if r['kind'] in ('character','squad')}
    for row in rows:
        metadata=row['metadata']
        refs=metadata.get('member_pack_ids',[])+metadata.get('referenced_character_ids',[])
        for ref in refs:
            if ref not in characters:raise MaterialError('素材引用了不存在的角色：'+ref)
    serialized=db.encode(rows)
    if len(serialized.encode())>value('LIBRARY_CATALOG_MAX_BYTES'):raise MaterialError('素材库索引超过元信息大小上限，本次更新未发布')
    cur.execute('INSERT INTO material_releases VALUES(%s,%s,NOW(6))',(revision,serialized))
    cur.execute('UPDATE material_state SET revision=%s WHERE id=1',(revision,))


def is_admin(cur,uid):
    if value('LIBRARY_DEFAULT_ADMIN'):return True
    names={v.strip() for v in os.getenv('XIAOBAI_LIBRARY_ADMIN_USERS','').split(',') if v.strip()}
    if not names:return False
    cur.execute('SELECT username FROM accounts WHERE id=%s',(uid,));row=cur.fetchone()
    return bool(row and row['username'] in names)


def can_manage(cur,row,uid):return bool(uid and row.get('owner_id')==uid)


def permission_message(row,action):
    if not row.get('owner_id'):return '权限不足：系统迁入素材没有个人上传者，当前为只读资源，不能'+action
    who=row.get('created_by_name') or '其他用户'
    message='权限不足：只能'+action+'自己上传的素材。原上传者：'+who+'。'
    if action=='修改':message+='若要创建自己的副本，请修改 blueprint_id／pack_id 和 library.json.slug 后重新上传'
    return message


def authorize_update(descriptor,uid):
    with db.tx() as cur:
        cur.execute('SELECT owner_id,created_by_name FROM material_items WHERE kind=%s AND (slug=%s OR entity_id=%s)',
                    (descriptor['kind'],descriptor['slug'],descriptor['entity_id']))
        for row in cur.fetchall():
            if not can_manage(cur,row,uid):raise PermissionError(permission_message(row,'修改'))


def publish_item(descriptor,uid, *, bootstrap=False,cur=None,revision=None):
    if cur is None:
        with db.tx() as cursor:
            version=lock_state(cursor)+1
            result=publish_item(descriptor,uid,bootstrap=bootstrap,cur=cursor,revision=version)
            record_release(cursor,version)
            return result
    cur.execute('SELECT * FROM material_items WHERE kind=%s AND (slug=%s OR entity_id=%s) FOR UPDATE',
                (descriptor['kind'],descriptor['slug'],descriptor['entity_id']))
    old=cur.fetchone()
    if old:
        if not bootstrap and not can_manage(cur,old,uid):raise PermissionError(permission_message(old,'修改'))
        if (old['kind'],old['slug'],old['entity_id'])!=(descriptor['kind'],descriptor['slug'],descriptor['entity_id']):
            raise MaterialError('素材标识与已有目录冲突')
        ident=old['id']
    else:ident=db.ident()
    if descriptor['kind']=='shared' and not bootstrap and not is_admin(cur,uid):raise PermissionError('共享系统资源由素材库管理员维护')
    data={**descriptor,'id':ident,'owner_id':old['owner_id'] if old else uid,'revision':revision}
    columns=FIELDS.split(',')
    params=[db.encode(data.get(k)) if k in JSON_FIELDS and data.get(k) is not None else data.get(k) for k in columns]
    updates=','.join(k+'=VALUES('+k+')' for k in columns if k not in {'id','owner_id'})
    cur.execute('INSERT INTO material_items('+FIELDS+') VALUES('+','.join(['%s']*len(columns))+') ON DUPLICATE KEY UPDATE '+updates+',deleted_at=NULL',params)
    actor='系统迁入'
    if uid:
        cur.execute('SELECT username FROM accounts WHERE id=%s',(uid,));user=cur.fetchone()
        actor=user['username'] if user else '未知用户'
    if not old:cur.execute('UPDATE material_items SET created_by_name=%s WHERE id=%s',(actor,ident))
    cur.execute('UPDATE material_items SET last_uploaded_by=%s WHERE id=%s',(actor,ident))
    cur.execute('INSERT INTO material_upload_history(id,item_id,actor_id,actor_name,revision,action,package_ref) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (db.ident(),ident,uid,actor,revision,'update' if old else 'import' if bootstrap else 'upload',db.encode(data['package_ref'])))
    return {'id':ident,'revision':revision,'kind':data['kind'],'title':data['title'],'entity_id':data['entity_id']}


def remove(ident,uid):
    with db.tx() as cur:
        revision=lock_state(cur)+1
        cur.execute('SELECT * FROM material_items WHERE id=%s AND deleted_at IS NULL FOR UPDATE',(ident,));row=cur.fetchone()
        if not row:raise FileNotFoundError('素材不存在或已删除')
        if not can_manage(cur,row,uid):raise PermissionError(permission_message(row,'删除'))
        if row['kind']=='shared':raise MaterialError('共享基础资源需要替换更新，不能直接删除')
        # Current tasks retain the previous immutable release; new releases must
        # not leave a squad pointing at a deleted character.
        cur.execute("SELECT title,metadata FROM material_items WHERE kind='squad' AND deleted_at IS NULL AND id<>%s",(ident,))
        for other in cur.fetchall():
            if row['entity_id'] in db.decode(other['metadata']).get('member_pack_ids',[]):
                raise MaterialError('请先修改或删除引用它的小队：'+other['title'])
        cur.execute('UPDATE material_items SET deleted_at=NOW(6),revision=%s WHERE id=%s',(revision,ident))
        record_release(cur,revision)
    return {'deleted':True,'revision':revision}


def snapshot(revision=None):
    with db.tx() as cur:
        if revision is None:
            cur.execute('SELECT revision FROM material_state WHERE id=1');revision=cur.fetchone()['revision']
        cur.execute('SELECT OCTET_LENGTH(snapshot) AS bytes FROM material_releases WHERE revision=%s',(revision,));size=cur.fetchone()
        if size and size['bytes']>value('LIBRARY_CATALOG_MAX_BYTES'):raise MaterialError('素材版本元信息超过读取大小上限')
        cur.execute('SELECT snapshot FROM material_releases WHERE revision=%s',(revision,));row=cur.fetchone()
        if not row:raise MaterialError('素材版本尚未发布')
    return revision,db.decode(row['snapshot'])


def inherit(cur,source_type,source_id,target_type,target_id):
    if not value('LIBRARY_SYNC_ENABLED'):return
    lock_state(cur)
    cur.execute('INSERT IGNORE INTO material_task_refs(ref_type,task_id,revision) '
                'SELECT %s,%s,revision FROM material_task_refs WHERE ref_type=%s AND task_id=%s',
                (target_type,target_id,source_type,source_id))


def _reference_branches(*,version=False):
    # Keep the three kinds in ONE statement/read view. Separate SELECTs under
    # READ COMMITTED can miss both ends of an atomic media -> turn handoff.
    # Do not force a driver: active tasks can greatly outnumber references too.
    sources=(('turn','turns',"'queued','running'"),
             ('media','media_jobs',"'queued','running'"),
             ('approval','approvals',"'pending','approved'"))
    return ["SELECT r.revision FROM "+table+" task JOIN material_task_refs r "
            "ON r.ref_type='"+kind+"' AND r.task_id=task.id WHERE task.status IN ("+statuses+")"
            +(" AND r.revision=%s" if version else "") for kind,table,statuses in sources]


def active_references(cur,*,limit=None,offset=0):
    sql=('SELECT revision,COUNT(*) AS n FROM ('+' UNION ALL '.join(_reference_branches())
         +') refs GROUP BY revision ORDER BY revision DESC')
    if limit is None:cur.execute(sql)
    else:cur.execute(sql+' LIMIT %s OFFSET %s',(limit,offset))
    return {row['revision']:row['n'] for row in cur.fetchall()}


def has_active_reference(cur,version):
    """Targeted final GC check, called while holding the material-state lock."""
    branches=['(SELECT 1 FROM ('+sql+') matched LIMIT 1)' for sql in _reference_branches(version=True)]
    cur.execute('SELECT EXISTS(SELECT 1 FROM ('+' UNION ALL '.join(branches)
                +') matches_version LIMIT 1) AS active',(version,version,version))
    return bool(cur.fetchone()['active'])
