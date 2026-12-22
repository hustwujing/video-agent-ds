"""MySQL metadata and immutable, content-addressed BOSS material packages."""
import json
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tempfile
import time
import zipfile

from . import db
from .objects import ObjectStore
from .runtime_config import value
from .settings import DATA

KINDS={'blueprint':'视频模板','character':'角色','squad':'角色小队','shared':'共享资源'}
RUNTIME_SHARED_SLUGS=('platform','shared_assets')
WRITE_FIELDS='item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_index,file_count,size_bytes,owner_id,revision'
FIELDS='item_key AS id,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_index,file_count,size_bytes,owner_id,revision'
JSON_FIELDS={'tags','metadata','package_ref','preview_ref','file_index'}


class MaterialError(ValueError):pass


def search_documents(descriptor):
    metadata=descriptor.get('metadata') or {};kind=descriptor['kind'];documents=[]
    if kind=='blueprint':
        retrieval=metadata.get('retrieval') or {}
        slots=metadata.get('slots') or [];world=metadata.get('world_spec') or {};cast=metadata.get('cast_policy') or {}
        documents.append({'entity_type':'blueprint','id':descriptor['entity_id'],'title':descriptor['title'],'aliases':metadata.get('aliases',[]),
          'template_category':metadata.get('template_category',''),'source_video_mode':metadata.get('source_video_mode',''),'sound_mode':metadata.get('sound_mode',''),
          'default_aspect_ratio':metadata.get('default_aspect_ratio'),'safety_risk_tier':metadata.get('safety_risk_tier','standard'),
          'trigger_scenarios':retrieval.get('trigger_scenarios',[]),'summary':(retrieval.get('trigger_scenarios') or [metadata.get('base_visual_style','')])[0],
          'negative_boundaries':retrieval.get('negative_boundaries',[]),'required_slots':retrieval.get('required_slots',[]),'tags':retrieval.get('tags',[]),
          'schema_version':metadata.get('schema_version'),'layer_kinds':list(dict.fromkeys(slot.get('layer_kind') for slot in slots if slot.get('layer_kind'))),
          'supported_layer_modes':list(dict.fromkeys(mode for slot in slots for mode in (slot.get('supported_modes') or []))),
          'supports_world_adapt':bool(world.get('supports_world_adapt')),'supported_cast_modes':cast.get('supported_cast_modes',[]),
          'supports_dynamic_npc_slots':bool(cast.get('supports_dynamic_npc_slots')),'dialogue_timing_ready':bool(metadata.get('dialogue_timing_policy')),
          'popularity_prior':float(retrieval.get('popularity_prior',.5)),'variants':metadata.get('variants',{}),'asset_readiness':metadata.get('asset_readiness','placeholder'),
          'has_local_media':bool(descriptor.get('file_count')),'is_index_only':False,'full_metadata':metadata})
    elif kind in {'character','squad'}:
        retrieval=metadata.get('retrieval') or {};name=metadata.get('canonical_name') or descriptor['title']
        audio=metadata.get('preloaded_audio') or []
        documents.append({'entity_type':'character','id':descriptor['entity_id'],'title':name,'entry_type':metadata.get('entry_type'),
          'aliases':metadata.get('aliases',[]),'visual_domain':metadata.get('visual_domain',''),'summary':metadata.get('persona_summary') or metadata.get('squad_dynamics') or metadata.get('appearance_features',''),
          'trigger_scenarios':retrieval.get('trigger_scenarios',[]),'negative_boundaries':retrieval.get('negative_boundaries',[]),'tags':retrieval.get('tags',[]),
          'popularity_prior':float(retrieval.get('popularity_prior',.7)),'asset_readiness':metadata.get('asset_readiness','placeholder'),
          'audio_readiness':metadata.get('audio_readiness','missing'),'supports_dub_reshoot':metadata.get('supports_dub_reshoot',False),
          'has_audio':bool(audio),'voice_mode':'preloaded_dry_audio' if audio else 'model_native_voice',
          'voice_asset_ids':[entry.get('audio_id') for entry in audio if entry.get('audio_id')],
          'supports_native_dialogue':True,'shooting_ruleset':'ai-tool/2026-12-11-v3',
          'member_pack_ids':metadata.get('member_pack_ids',[]),'member_names':[],'is_index_only':False,'full_metadata':metadata})
    elif kind=='shared':
        presets=(metadata.get('editing_presets.json') or {}).get('presets',[])
        for preset in presets:documents.append({'entity_type':'editing_preset','id':preset['preset_id'],'title':preset.get('name',preset['preset_id']),
          'aliases':[preset.get('name',''),preset['preset_id']],'trigger_scenarios':[preset.get('tagline','')],'negative_boundaries':[],
          'tags':preset.get('recommended_for',[]),'popularity_prior':.65,'is_index_only':False,'full_metadata':preset})
        styles=(metadata.get('styles.json') or {}).get('styles',[])
        for style in styles:documents.append({'entity_type':'style','id':style['style_id'],'title':style.get('name',style['style_id']),
          'aliases':[style.get('name',''),style.get('visual_domain','')],'visual_domain':style.get('visual_domain',''),
          'trigger_scenarios':[style.get('prompt_desc','')],'negative_boundaries':[],'tags':[style.get('visual_domain','')],
          'popularity_prior':.6,'is_index_only':False,'full_metadata':style})
    return documents


def library_prefix():
    base = os.getenv('XIAOBAI_BOS_PREFIX', '').strip('/')
    prefix = os.getenv('XIAOBAI_LIBRARY_BOS_PREFIX', base + '/library').strip('/')
    if not re.fullmatch(r'[\w-]+(?:/[\w-]+)*', prefix):
        raise MaterialError('素材存储位置配置无效')
    return prefix


def store():
    result = ObjectStore('bos')
    result.prefix = library_prefix()
    return result


def private_ref(ref):
    """Library originals stay in their published BOSS namespace."""
    expected = {'sha256', 'size', 'storage', 'prefix'}
    if type(ref) is dict and ref.keys() == expected:
        valid = ref['storage'] == 'bos' and ref['prefix'] == library_prefix()
    else:
        # Standalone test databases use local content digests without a BOSS account.
        valid = not os.getenv('XIAOBAI_BOS_BUCKET') and type(ref) is dict and ref.keys() == {'sha256', 'size'}
    if (not valid
            or type(ref['sha256']) is not str or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])
            or type(ref['size']) is not int or not 0 < ref['size'] < 2**63):
        raise MaterialError('素材文件引用无效，请联系管理员核对已发布的原件')
    return ref


def private_preview(preview):
    if (type(preview) is not dict or preview.keys() != {'media_type', 'ref'}
            or preview['media_type'] not in ('image/jpeg', 'image/png', 'image/webp')):
        raise MaterialError('素材预览引用无效，请联系管理员核对已发布的预览图')
    return private_ref(preview['ref'])


def decode(row):
    return {key:db.decode(val) if key in JSON_FIELDS else val for key,val in row.items()}


def indexed_document(document):
    """Return exactly the payload stored in Milvus, excluding package metadata."""
    return {key:value for key,value in document.items() if key!='full_metadata'}


def document_key(document):
    return str(document['entity_type'])+':'+str(document['id'])


def document_hash(document):
    return hashlib.sha256(db.encode(indexed_document(document)).encode()).hexdigest()


def search_projection(descriptor):
    result=[]
    for document in descriptor.get('search_documents') or search_documents(descriptor):
        key=document_key(document)
        if len(key.encode('utf-8'))>255 or len(str(document['id']).encode('utf-8'))>128:raise MaterialError('素材搜索标识过长，请缩短实体、预设或风格 ID')
        result.append({'doc_key':key,'entity_type':document['entity_type'],
                       'entity_id':str(document['id']),'doc_hash':document_hash(document)})
    if len({row['doc_key'] for row in result})!=len(result):raise MaterialError('素材包内搜索标识重复。请确保 preset_id、style_id、角色 ID 等标识在同一个素材包内各不相同')
    return result


def xor_checksum(values):
    checksum=0
    for value in values:checksum^=int(str(value)[:16],16)
    return f'{checksum:016x}'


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
        if end<0 or len(tail)-end<22:raise MaterialError('ZIP 文件表缺失，请用标准 ZIP 格式重新压缩后上传，不要上传改后缀或未完成的文件')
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
                if stat.S_ISLNK(mode) or entry.flag_bits&1:raise MaterialError('素材包不支持符号链接或加密文件。请把链接目标复制成普通文件、取消 ZIP 密码后重新压缩')
                if entry.is_dir():continue
                if name in seen:raise MaterialError('素材包有重名文件：'+name+'。请删除重复条目或改名后重新压缩')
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
    parsed={}
    for data_file in json_files:
        if data_file.stat().st_size>value('LIBRARY_METADATA_BYTES'):raise MaterialError('JSON 文件超过大小上限：'+data_file.relative_to(folder).as_posix()+'。请精简元信息或拆分为多个素材包')
        try:parsed[data_file]=json.loads(data_file.read_text())
        except json.JSONDecodeError as error:
            raise MaterialError(f'JSON 格式错误：{data_file.relative_to(folder).as_posix()} 第 {error.lineno} 行、第 {error.colno} 列，{error.msg}。请检查引号、逗号和括号后重试') from None
    if kind=='shared':
        if slug not in {'shared_assets','platform'}:raise MaterialError('共享资源目录必须是 shared_assets 或 platform')
        metadata={p.relative_to(folder).as_posix():parsed[p] for p in json_files}
        entity_id=slug;title={'shared_assets':'共享剪辑、画风与声音资源','platform':'模型适配规则'}[slug]
    else:
        path=folder/'manifest.json'
        if not path.is_file() or path.stat().st_size>value('LIBRARY_METADATA_BYTES'):
            raise MaterialError('素材包根目录需要有效的 manifest.json')
        metadata=parsed[path]
        if not isinstance(metadata,dict):raise MaterialError('manifest.json 必须是 JSON 对象，不能是数组或字符串。请参考同类素材下载包的元信息格式')
        schema=metadata.get('schema_version')
        if schema=='template.blueprint/v3':kind='blueprint';entity_id=metadata.get('blueprint_id');title=metadata.get('title')
        elif schema=='template.character/v2':
            kind='squad' if metadata.get('entry_type')=='多人小队' else 'character'
            entity_id=metadata.get('pack_id');title=metadata.get('canonical_name')
        else:raise MaterialError('manifest.json 的 schema_version 无效：'+str(schema)+'。蓝图只接受 template.blueprint/v3，角色接受 template.character/v2；请下载同类 V3 示例包后修改')
        identifier(entity_id)
        required=('template_category','source_video_mode','sound_mode','base_visual_style','default_aspect_ratio','slots','variants') if kind=='blueprint' else ('entry_type','visual_domain')
        missing=[key for key in required if key not in metadata]
        if missing:raise MaterialError('manifest.json 缺少字段：'+', '.join(missing)+'。请参考同类素材的下载包补全后重新压缩上传')
        if kind=='blueprint':
            for slot in metadata.get('slots',[]):
                if any(k not in slot for k in ('slot_id','slot_type','role_name','default_action')):raise MaterialError('模板角色槽位字段不完整')
            for variant in metadata.get('variants',{}).values():
                if any(k not in variant for k in ('title','hero_smoke_shot_id')):raise MaterialError('模板变体字段不完整')
            from .material_v3 import validate_blueprint
            errors=validate_blueprint(folder)
            if errors:
                shown='；'.join(errors[:8]);remaining=len(errors)-8
                raise MaterialError('V3 模板校验未通过：'+shown+(f'；另有 {remaining} 项，请按 V3 示例包逐项修正' if remaining>0 else ''))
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
    objects = store()
    descriptor['package_ref'] = private_ref(objects.put(archive))
    descriptor['preview_ref'] = None
    covers=sorted(p for p in folder.rglob('*') if p.is_file() and p.suffix.lower() in {'.jpg','.jpeg','.png','.webp'})
    covers.sort(key=lambda p:('cover' not in p.name and 'three_view' not in p.name,len(p.parts)))
    if covers and 0 < covers[0].stat().st_size <= value('LIBRARY_PREVIEW_BYTES'):
        descriptor['preview_ref']={'ref':private_ref(objects.put(covers[0])),'media_type':{'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[covers[0].suffix.lower()]}
    descriptor['search_documents']=search_documents(descriptor)
    return descriptor


def locked_state(cur):
    cur.execute("SELECT * FROM material_release_state WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
    row=cur.fetchone()
    if not row:raise RuntimeError('素材库状态尚未初始化')
    row['kind_counts']=db.decode(row['kind_counts']) or {}
    return row


def lock_state(cur):return locked_state(cur)['current_revision']


def validate_references(cur,descriptor):
    metadata=descriptor.get('metadata') or {}
    refs=list(dict.fromkeys([*(metadata.get('member_pack_ids') or []),*(metadata.get('referenced_character_ids') or [])]))
    if not refs:return
    if len(refs)>value('LIBRARY_REFERENCE_LIMIT'):raise MaterialError('单个素材引用的角色数量超过上限')
    marks=','.join(['%s']*len(refs))
    cur.execute("SELECT entity_id FROM material_items WHERE is_deleted=0 AND kind IN ('character','squad') AND entity_id IN ("+marks+")",refs)
    found={row['entity_id'] for row in cur.fetchall()}
    missing=[ref for ref in refs if ref not in found]
    if missing:raise MaterialError('素材引用了不存在的角色：'+missing[0])


def _projection_checksum(rows):return xor_checksum(row['doc_hash'] for row in rows)


def update_search_projection(cur,state,item_id,item_version,descriptor):
    cur.execute('SELECT doc_key,item_id,doc_hash FROM material_search_documents WHERE item_id=%s AND is_deleted=0 FOR UPDATE',(item_id,))
    old=cur.fetchall();new=search_projection(descriptor) if descriptor else []
    if len(new)>value('LIBRARY_SEARCH_DOCS_PER_ITEM'):raise MaterialError('单个素材产生的搜索条目过多，请拆分素材包')
    if new:
        marks=','.join(['%s']*len(new));cur.execute('SELECT doc_key,item_id FROM material_search_documents WHERE doc_key IN ('+marks+') FOR UPDATE',[row['doc_key'] for row in new])
        conflicts=[row['doc_key'] for row in cur.fetchall() if row['item_id']!=item_id]
        if conflicts:raise MaterialError('素材搜索标识与已有素材冲突：'+conflicts[0])
    cur.execute('UPDATE material_search_documents SET is_deleted=1,mtime=NOW(6) WHERE item_id=%s AND is_deleted=0',(item_id,))
    if new:
        cur.executemany('INSERT INTO material_search_documents(doc_key,item_id,item_version,entity_type,entity_id,doc_hash) VALUES(%s,%s,%s,%s,%s,%s) '
                        'ON DUPLICATE KEY UPDATE item_version=VALUES(item_version),entity_type=VALUES(entity_type),entity_id=VALUES(entity_id),doc_hash=VALUES(doc_hash),is_deleted=0,mtime=NOW(6)',
                        [(row['doc_key'],item_id,item_version,row['entity_type'],row['entity_id'],row['doc_hash']) for row in new])
        # Python/Milvus keys are case-sensitive; MySQL's configured collation
        # may merge distinct keys. Reject and roll back instead of publishing
        # an impossible count/checksum and breaking index readiness.
        cur.execute('SELECT doc_key FROM material_search_documents WHERE item_id=%s AND is_deleted=0',(item_id,))
        if {row['doc_key'] for row in cur.fetchall()}!={row['doc_key'] for row in new}:
            raise MaterialError('素材搜索标识在数据库排序规则下发生冲突，请使用互不冲突的标识')
    checksum=f'{int(state["search_checksum"],16)^int(_projection_checksum(old),16)^int(_projection_checksum(new),16):016x}'
    count=state['search_document_count']-len(old)+len(new)
    cur.execute('UPDATE material_release_state SET search_document_count=%s,search_checksum=%s,mtime=NOW(6) WHERE id=%s',(count,checksum,state['id']))
    state.update(search_document_count=count,search_checksum=checksum)
    cur.execute('UPDATE material_items SET search_document_count=%s,search_checksum=%s,mtime=NOW(6) WHERE id=%s',(len(new),_projection_checksum(new),item_id))


def update_item_count(cur,state,kind,delta):
    counts=dict(state['kind_counts']);counts[kind]=int(counts.get(kind,0))+delta
    if counts[kind]<0 or int(state['item_count'])+delta<0:raise RuntimeError('Material count projection underflow')
    if not counts[kind]:counts.pop(kind,None)
    total=int(state['item_count'])+delta
    cur.execute('UPDATE material_release_state SET item_count=%s,kind_counts=%s,mtime=NOW(6) WHERE id=%s',(total,db.encode(counts),state['id']))
    state.update(item_count=total,kind_counts=counts)


def record_release(cur,revision):
    cur.execute("UPDATE material_release_state SET current_revision=%s,mtime=NOW(6) WHERE scope_key='global' AND is_deleted=0",(revision,))


def record_item_version(cur,data,item_id,item_version,revision,action='upsert'):
    cur.execute('SELECT COALESCE(MAX(change_seq),0)+1 AS n FROM material_release_changes WHERE revision=%s',(revision,));sequence=cur.fetchone()['n']
    if action=='upsert':
        package=data.get('package_ref') or {}
        cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256,size_bytes,uploader_id) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                    (item_id,item_version,revision,db.encode(data),package.get('sha256'),data.get('size_bytes',0),data.get('owner_id')))
        cur.execute('UPDATE material_field_values FORCE INDEX(idx_material_field_active) SET is_deleted=1,mtime=NOW(6) WHERE item_id=%s AND is_deleted=0',(item_id,))
        metadata=data.get('metadata') or {}
        values=[('kind',data.get('kind')),('readiness',data.get('readiness')),('entity_id',data.get('entity_id')),('slug',data.get('slug'))]
        values.extend(('tag',tag) for tag in data.get('tags',[]));values.extend(('member_pack_id',ref) for ref in metadata.get('member_pack_ids',[]))
        values.extend(('referenced_character_id',ref) for ref in metadata.get('referenced_character_ids',[]))
        cur.executemany('INSERT INTO material_field_values(item_id,item_version,field_id,value_text) VALUES(%s,%s,%s,%s)',
                        [(item_id,item_version,field,str(field_value)) for field,field_value in values if field_value is not None])
        cur.execute('INSERT IGNORE INTO material_version_usage(item_id,item_version) VALUES(%s,%s)',(item_id,item_version))
        files=data.get('file_index') or []
        if files:
            cur.executemany('INSERT INTO material_item_files(item_id,item_version,file_seq,path,size_bytes) VALUES(%s,%s,%s,%s,%s)',
                            [(item_id,item_version,index+1,row['path'],row['size']) for index,row in enumerate(files)])
    cur.execute('INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(%s,%s,%s,%s,%s)',
                (revision,sequence,item_id,item_version,action))


def is_admin(cur,uid):
    if value('LIBRARY_DEFAULT_ADMIN'):return True
    names={v.strip() for v in os.getenv('XIAOBAI_LIBRARY_ADMIN_USERS','').split(',') if v.strip()}
    if not names:return False
    cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0',(uid,));row=cur.fetchone()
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
        # Include archived identities: deletion must not transfer ownership.
        # Each branch matches a business unique key, so at most two rows are read.
        cur.execute('(SELECT owner_id,created_by_name FROM material_items FORCE INDEX(uk_material_slug) WHERE kind=%s AND slug=%s) '
                    'UNION ALL (SELECT owner_id,created_by_name FROM material_items FORCE INDEX(uk_material_entity) WHERE kind=%s AND entity_id=%s)',
                    (descriptor['kind'],descriptor['slug'],descriptor['kind'],descriptor['entity_id']))
        for row in cur.fetchall():
            if not can_manage(cur,row,uid):raise PermissionError(permission_message(row,'修改'))


def publish_item(descriptor,uid, *, bootstrap=False,cur=None,revision=None):
    if cur is None:
        with db.tx() as cursor:
            version=lock_state(cursor)+1
            result=publish_item(descriptor,uid,bootstrap=bootstrap,cur=cursor,revision=version)
            record_release(cursor,version)
            return result
    private_ref(descriptor.get('package_ref'))
    if descriptor.get('preview_ref') is not None:
        private_preview(descriptor['preview_ref'])
    state=locked_state(cur);validate_references(cur,descriptor)
    descriptor={**descriptor,'search_documents':search_documents(descriptor)}
    cur.execute('SELECT * FROM material_items WHERE kind=%s AND slug=%s FOR UPDATE',(descriptor['kind'],descriptor['slug']));by_slug=cur.fetchone()
    cur.execute('SELECT * FROM material_items WHERE kind=%s AND entity_id=%s FOR UPDATE',(descriptor['kind'],descriptor['entity_id']));by_entity=cur.fetchone()
    if by_slug and by_entity and by_slug['id']!=by_entity['id']:raise MaterialError('素材标识分别命中了两个已有素材，请修改 slug 或实体标识')
    old=by_slug or by_entity
    if old:
        if not bootstrap and not can_manage(cur,old,uid):raise PermissionError(permission_message(old,'修改'))
        if (old['kind'],old['slug'],old['entity_id'])!=(descriptor['kind'],descriptor['slug'],descriptor['entity_id']):
            raise MaterialError('素材标识与已有目录冲突')
        ident=old['item_key']
    else:ident=db.ident()
    if descriptor['kind']=='shared' and not bootstrap and not is_admin(cur,uid):raise PermissionError('共享系统资源由素材库管理员维护')
    data={**descriptor,'id':ident,'owner_id':old['owner_id'] if old else uid,'revision':revision}
    actor='系统迁入'
    if uid:
        cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0',(uid,));user=cur.fetchone()
        actor=user['username'] if user else '未知用户'
    columns=WRITE_FIELDS.split(',');params=[]
    for column in columns:
        source='id' if column=='item_key' else column;field=data.get(source)
        params.append(db.encode(field) if column in JSON_FIELDS and field is not None else field)
    if old:
        assignments=','.join(column+'=%s' for column in columns if column not in {'item_key','owner_id'})
        update_params=[params[index] for index,column in enumerate(columns) if column not in {'item_key','owner_id'}]
        cur.execute('UPDATE material_items SET '+assignments+',last_uploaded_by=%s,is_deleted=0,deleted_at=NULL,mtime=NOW(6) WHERE id=%s',
                    (*update_params,actor,old['id']))
        item_id=old['id'];item_version=old['current_version']+1
    else:
        cur.execute('INSERT INTO material_items('+WRITE_FIELDS+',created_by_name,last_uploaded_by) VALUES('+','.join(['%s']*len(columns))+',%s,%s)',(*params,actor,actor))
        item_id=cur.lastrowid;item_version=1
    cur.execute('UPDATE material_items SET current_version=%s WHERE id=%s',(item_version,item_id))
    record_item_version(cur,data,item_id,item_version,revision);update_search_projection(cur,state,item_id,item_version,data)
    if not old or old['is_deleted']:update_item_count(cur,state,data['kind'],1)
    cur.execute('INSERT INTO material_upload_history(history_key,item_key,actor_id,actor_name,revision,action,package_ref) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (db.ident(),ident,uid,actor,revision,'update' if old else 'import' if bootstrap else 'upload',db.encode(data['package_ref'])))
    return {'id':ident,'revision':revision,'kind':data['kind'],'title':data['title'],'entity_id':data['entity_id']}


def remove(ident,uid):
    with db.tx() as cur:
        state=locked_state(cur);revision=state['current_revision']+1
        cur.execute('SELECT * FROM material_items WHERE item_key=%s AND is_deleted=0 FOR UPDATE',(ident,));row=cur.fetchone()
        if not row:raise FileNotFoundError('素材不存在或已删除')
        if not can_manage(cur,row,uid):raise PermissionError(permission_message(row,'删除'))
        if row['kind']=='shared':raise MaterialError('共享基础资源需要替换更新，不能直接删除')
        private_ref(db.decode(row['package_ref']))
        cur.execute("SELECT item_id FROM material_field_values WHERE field_id IN ('member_pack_id','referenced_character_id') AND is_deleted=0 AND value_text=%s LIMIT 1",(row['entity_id'],));reference=cur.fetchone()
        if reference:
            cur.execute('SELECT title FROM material_items WHERE id=%s AND is_deleted=0',(reference['item_id'],));other=cur.fetchone()
            if other:raise MaterialError('请先修改或删除引用它的素材：'+other['title'])
        cur.execute('UPDATE material_items SET is_deleted=1,deleted_at=NOW(6),revision=%s,mtime=NOW(6) WHERE id=%s',(revision,row['id']))
        cur.execute('UPDATE material_field_values FORCE INDEX(idx_material_field_active) SET is_deleted=1,mtime=NOW(6) WHERE item_id=%s AND is_deleted=0',(row['id'],))
        update_search_projection(cur,state,row['id'],row['current_version'],None);update_item_count(cur,state,row['kind'],-1)
        record_item_version(cur,decode({**row,'id':row['item_key']}),row['id'],row['current_version'],revision,'delete')
        actor='未知用户';cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0',(uid,));account=cur.fetchone()
        if account:actor=account['username']
        cur.execute('INSERT INTO material_upload_history(history_key,item_key,actor_id,actor_name,revision,action,package_ref) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                    (db.ident(),row['item_key'],uid,actor,revision,'delete',row['package_ref']))
        record_release(cur,revision)
    return {'deleted':True,'revision':revision}


def snapshot(revision=None):
    # Fixed revision and upper PK make batches stable without retaining a long
    # transaction. Immutable version history remains the authority between pages.
    rows=[];after=0;page=value('LIBRARY_SNAPSHOT_BATCH_SIZE')
    with db.tx() as cur:
        if revision is None:
            cur.execute("SELECT current_revision FROM material_release_state WHERE scope_key='global' AND is_deleted=0");row=cur.fetchone();revision=row['current_revision']
        cur.execute('SELECT id FROM material_items FORCE INDEX(PRIMARY) ORDER BY id DESC LIMIT 1')
        last=cur.fetchone();upper=last['id'] if last else 0
    while after<upper:
        with db.tx() as cur:
            cur.execute('SELECT id FROM material_items FORCE INDEX(PRIMARY) WHERE id>%s AND id<=%s ORDER BY id LIMIT %s',(after,upper,page))
            items=cur.fetchall()
            if not items:break
            after=items[-1]['id']
            probe='(SELECT item_id,item_version,action FROM material_release_changes FORCE INDEX(idx_material_change_snapshot) WHERE item_id=%s AND is_deleted=0 AND revision<=%s ORDER BY revision DESC,change_seq DESC LIMIT 1)'
            cur.execute(' UNION ALL '.join([probe]*len(items)),[part for item in items for part in (item['id'],revision)])
            pairs=[(r['item_id'],r['item_version']) for r in cur.fetchall() if r['action']!='delete']
            if pairs:
                cur.execute('SELECT item_id,item_version,descriptor FROM material_item_versions FORCE INDEX(uk_material_item_version) WHERE (item_id,item_version) IN ('+','.join(['(%s,%s)']*len(pairs))+') AND is_deleted=0',[v for p in pairs for v in p])
                versions=cur.fetchall()
                if len(versions)!=len(pairs):raise MaterialError('素材版本变更缺少对应元信息')
                rows.extend({**db.decode(r['descriptor']),'row_id':r['item_id'],'current_version':r['item_version']} for r in versions)
                if len(rows)>value('LIBRARY_MAX_ITEMS'):raise MaterialError('素材版本元信息超过读取大小上限')
        if after<upper:time.sleep(value('LIBRARY_SNAPSHOT_BATCH_PAUSE_MS')/1000)
    return revision,sorted(rows,key=lambda row:(row['kind'],row['slug']))


def _increment_usage(cur,refs,*,active=0,retained=0):
    if refs:
        # Every multi-version transaction updates counters in the same order.
        # Task-ref ids are not a safe order because two tasks can reference the
        # same material versions in different insertion orders.
        refs=sorted(refs)
        changed=cur.executemany('UPDATE material_version_usage SET active_count=active_count+%s,retained_count=retained_count+%s,mtime=NOW(6) '
                                'WHERE item_id=%s AND item_version=%s AND active_count+%s>=0 AND retained_count+%s>=0',
                                [(active,retained,item_id,item_version,active,retained) for item_id,item_version in refs])
        if changed!=len(refs):raise RuntimeError('Material usage projection missing or underflow')


def _insert_task_refs(cur,cid,ref_type,task_id,refs):
    refs=sorted(set((int(item_id),int(version)) for item_id,version in refs))
    if not refs:return []
    if len(refs)>value('CONVERSATION_MATERIAL_REF_LIMIT'):raise MaterialError('单个任务引用素材数量超过上限')
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM material_task_refs WHERE ref_type=%s AND task_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(ref_type,task_id,limit+1));rows=cur.fetchall()
    if len(rows)>limit:raise MaterialError('任务已有素材引用超过上限')
    existing={(r['item_id'],r['item_version']) for r in rows}
    pending=[ref for ref in refs if ref not in existing]
    if len(existing) + len(pending) > limit:
        raise MaterialError('单个任务引用素材数量超过上限')
    if pending:
        cur.executemany('INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version,active) VALUES(%s,%s,%s,%s,%s,1)',
                        [(ref_type,task_id,cid,item_id,version) for item_id,version in pending]);_increment_usage(cur,pending,active=1)
    return pending


def inherit(cur,source_type,source_id,target_type,target_id,conversation_id=None):
    if not value('LIBRARY_SYNC_ENABLED'):return
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT conversation_id,item_id,item_version FROM material_task_refs WHERE ref_type=%s AND task_id=%s AND active=1 AND is_deleted=0 ORDER BY id LIMIT %s',(source_type,source_id,limit+1));rows=cur.fetchall()
    if len(rows)>limit:raise MaterialError('来源任务素材引用超过上限')
    cid=conversation_id or (rows[0]['conversation_id'] if rows else None)
    if cid:_insert_task_refs(cur,cid,target_type,target_id,[(row['item_id'],row['item_version']) for row in rows])


def inherit_new_cards(cur, cid, tid, ids):
    """Only called after inserting all new card identities in this transaction."""
    if not value('LIBRARY_SYNC_ENABLED'):
        return
    if not 2 <= len(ids) <= 4 or len(set(ids)) != len(ids):
        raise ValueError('并行卡片身份无效')
    limit = value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute("SELECT item_id,item_version FROM material_task_refs WHERE ref_type='turn' AND task_id=%s "
                "AND active=1 AND is_deleted=0 ORDER BY id LIMIT %s", (tid, limit+1))
    refs = [(row['item_id'], row['item_version']) for row in cur.fetchall()]
    if len(refs) > limit:
        raise MaterialError('来源任务素材引用超过上限')
    if refs:
        cur.executemany("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version,active) "
                        "VALUES('interaction',%s,%s,%s,%s,1)",
                        [(gate, cid, item, version) for gate in ids for item, version in refs])
        _increment_usage(cur, refs, active=len(ids))


def inherit_conversation(cur,cid,target_type,target_id):
    if not value('LIBRARY_SYNC_ENABLED'):return
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,limit+1));rows=cur.fetchall()
    if len(rows)>limit:raise MaterialError('对话引用素材数量超过上限')
    _insert_task_refs(cur,cid,target_type,target_id,[(row['item_id'],row['item_version']) for row in rows])


def release(cur,ref_type,task_id):
    if not value('LIBRARY_SYNC_ENABLED'):return
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM material_task_refs WHERE ref_type=%s AND task_id=%s AND active=1 AND is_deleted=0 ORDER BY id LIMIT %s FOR UPDATE',(ref_type,task_id,limit+1))
    rows=cur.fetchall()
    if len(rows)>limit:raise RuntimeError('Task material reference projection exceeds configured bound')
    if not rows:return
    cur.execute('UPDATE material_task_refs SET active=0,released_at=NOW(),mtime=NOW() WHERE ref_type=%s AND task_id=%s AND active=1 AND is_deleted=0',(ref_type,task_id))
    _increment_usage(cur,[(row['item_id'],row['item_version']) for row in rows],active=-1)


def release_approvals(cur,cid,approval_ids):
    """Caller holds the conversation lock; batch only its invalidated approvals.

    Range probes use the task business key. Aggregate by the conversation's
    bounded exact versions, then lock references before sorted usage counters.
    """
    if not approval_ids or not value('LIBRARY_SYNC_ENABLED'):return
    if len(approval_ids)>value('APPROVAL_ACTIVE_LIMIT'):raise ValueError('Approval release batch exceeds bound')
    _release_group(cur,cid,'approval',approval_ids)


def release_turns(cur,cid,ids):
    if not ids or not value('LIBRARY_SYNC_ENABLED'):return
    for start in range(0,len(ids),200):
        _release_group(cur,cid,'turn',ids[start:start+200])


def _release_group(cur,cid,ref_type,ids):
    marks=','.join(['%s']*len(ids))
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    where="ref_type=%s AND task_id IN ("+marks+") AND conversation_id=%s AND active=1 AND is_deleted=0"
    args=(ref_type,*sorted(ids),cid)
    cur.execute('SELECT item_id,item_version,COUNT(*) AS n FROM material_task_refs FORCE INDEX(uk_material_task_ref) '
                'WHERE '+where+' GROUP BY item_id,item_version ORDER BY item_id,item_version LIMIT %s',(*args,limit+1))
    rows=cur.fetchall()
    if len(rows)>limit:raise RuntimeError('Approval material versions exceed conversation bound')
    changed=cur.execute('UPDATE material_task_refs SET active=0,released_at=NOW(),mtime=NOW() WHERE '+where,args)
    if changed!=sum(row['n'] for row in rows):raise RuntimeError('Approval material release changed outside conversation fence')
    if rows:
        changed=cur.executemany('UPDATE material_version_usage SET active_count=active_count-%s,mtime=NOW(6) '
                                'WHERE item_id=%s AND item_version=%s AND active_count>=%s',
                                [(row['n'],row['item_id'],row['item_version'],row['n']) for row in rows])
        if changed!=len(rows):raise RuntimeError('Material usage projection missing or underflow')


def _pin_item(cur,cid,ref_type,task_id,item):
    cur.execute('SELECT item_version FROM conversation_material_refs WHERE conversation_id=%s AND item_id=%s AND is_deleted=0 ORDER BY id LIMIT 1 FOR UPDATE',(cid,item['id']));bound=cur.fetchone()
    version=bound['item_version'] if bound else item['current_version']
    cur.execute('SELECT 1 FROM material_revocations WHERE item_id=%s AND (item_version IS NULL OR item_version=%s) AND is_deleted=0 LIMIT 1',(item['id'],version))
    if cur.fetchone():raise MaterialError('该素材版本已被强制下架，请更换素材')
    retained=[]
    if not bound:
        limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
        cur.execute('SELECT id FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,limit))
        if len(cur.fetchall())>=limit:raise MaterialError('对话引用素材数量达到上限')
        cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,%s)',(cid,item['id'],version));retained=[(item['id'],version)]
    inserted=(_insert_task_refs(cur,cid,ref_type,task_id,[(item['id'],version)])
              if ref_type is not None and task_id is not None else [])
    _increment_usage(cur,retained,retained=1)
    return version,bool(retained or inserted)


def pin_current(cur,cid,ref_type,task_id,item_reference):
    """Bind current discovery once; an existing conversation remains on X after Y is published."""
    if not value('LIBRARY_SYNC_ENABLED'):return None
    if not isinstance(item_reference,int):raise MaterialError('素材绑定必须使用检索返回的内部素材标识')
    return _pin_dependencies(cur,cid,ref_type,task_id,item_reference)


def _pin_dependencies(cur, cid, ref_type, task_id, root):
    # Caller holds the conversation lock. Discover by dependency layer, then
    # lock all immutable identities in PK order and verify the snapshot again.
    limit = value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs '
                'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s FOR UPDATE', (cid,limit+1))
    bindings = cur.fetchall()
    if len(bindings) > limit:
        raise MaterialError('对话已有素材引用超过上限')
    bound = {}
    for row in bindings:
        bound.setdefault(row['item_id'],row['item_version'])
    cur.execute('SELECT id,current_version,item_key,kind,slug,entity_id FROM material_items '
                'WHERE id=%s AND is_deleted=0', (root,))
    item = cur.fetchone()
    if not item:
        raise MaterialError('素材已经删除或不存在：'+str(root))
    items = {root:item}
    layer = [root]
    total = 0
    while layer:
        if len(bindings) + len(items.keys() - bound.keys()) > limit:
            raise MaterialError('对话引用素材数量达到上限')
        pairs = [(key,bound.get(key,items[key]['current_version'])) for key in layer]
        cur.execute("SELECT JSON_EXTRACT(descriptor,'$.metadata.referenced_character_ids') AS characters_json, "
                    "JSON_EXTRACT(descriptor,'$.metadata.member_pack_ids') AS members_json "
                    'FROM material_item_versions FORCE INDEX(uk_material_item_version) '
                    'WHERE is_deleted=0 AND (item_id,item_version) IN ('+','.join(['(%s,%s)']*len(pairs))+')',
                    [x for pair in pairs for x in pair])
        rows = cur.fetchall()
        if len(rows) != len(pairs):
            raise MaterialError('素材依赖的精确版本不存在')
        references = {}
        for row in rows:
            links = dict.fromkeys([*(db.decode(row['characters_json']) or []),
                                   *(db.decode(row['members_json']) or [])])
            total += len(links)
            if total > value('LIBRARY_REFERENCE_LIMIT'):
                raise MaterialError('素材依赖数量超过上限')
            references.update(links)
        if not references:
            break
        marks = ','.join(['%s']*len(references))
        cur.execute("SELECT id,current_version,item_key,kind,slug,entity_id FROM material_items "
                    "WHERE is_deleted=0 AND kind IN ('character','squad') AND entity_id IN ("+marks+") "
                    "LIMIT %s", (*references,limit+1))
        children = cur.fetchall()
        if len(children) > limit:
            raise MaterialError('素材依赖数量超过上限')
        found = {child['entity_id'] for child in children}
        for link in references:
            if link not in found:
                raise MaterialError('素材依赖已经删除或不存在：'+link)
        layer = []
        for child in children:
            if child['id'] not in items:
                layer.append(child['id'])
                items[child['id']] = child
    ids = sorted(items)
    marks = ','.join(['%s']*len(ids))
    cur.execute('SELECT id,current_version,item_key,kind,slug,entity_id FROM material_items FORCE INDEX(PRIMARY) '
                'WHERE id IN ('+marks+') AND is_deleted=0 ORDER BY id FOR UPDATE', ids)
    if list(cur.fetchall()) != [items[key] for key in ids]:
        raise MaterialError('素材版本已变化，请重新选择素材')
    refs = [(key,bound.get(key,items[key]['current_version'])) for key in ids]
    cur.execute('SELECT 1 FROM material_revocations WHERE is_deleted=0 AND '
                '((item_id IN ('+marks+') AND item_version IS NULL) OR (item_id,item_version) IN ('
                +','.join(['(%s,%s)']*len(refs))+')) LIMIT 1', (*ids,*(x for pair in refs for x in pair)))
    if cur.fetchone():
        raise MaterialError('该素材版本已被强制下架，请更换素材')
    retained = [pair for pair in refs if pair[0] not in bound]
    if retained:
        cur.executemany('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,%s)',
                        [(cid,*pair) for pair in retained])
    if ref_type is not None and task_id is not None:
        _insert_task_refs(cur,cid,ref_type,task_id,refs)
    _increment_usage(cur,retained,retained=1)
    return {key:val for key,val in item.items() if key!='entity_id'} | {
        'bound_version':bound.get(root,item['current_version'])}


def pin_runtime_dependencies(cur,cid,ref_type=None,task_id=None):
    """Bind required platform packages once per conversation and exact task."""
    if not value('LIBRARY_SYNC_ENABLED'):return []
    cur.execute("SELECT id,current_version,item_key,kind,slug FROM material_items "
                "WHERE kind='shared' AND slug IN ('platform','shared_assets') AND is_deleted=0 ORDER BY slug")
    items=cur.fetchall()
    if {item['slug'] for item in items}!=set(RUNTIME_SHARED_SLUGS) or len(items)!=len(RUNTIME_SHARED_SLUGS):
        from .errors import Failure,OperationError
        raise OperationError(Failure('material_runtime_dependencies_unavailable','系统创作基础素材暂不可用',
            'material_access','使用排查编号检查 platform 与 shared_assets 的已发布版本'))
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s '
                'AND item_id IN (%s,%s) AND is_deleted=0 ORDER BY item_id',(cid,items[0]['id'],items[1]['id']))
    bound=cur.fetchall()
    if len(bound)==len(items):
        if ref_type is not None and task_id is not None:
            _insert_task_refs(cur,cid,ref_type,task_id,[(row['item_id'],row['item_version']) for row in bound])
        versions={row['item_id']:row['item_version'] for row in bound}
        return [versions[item['id']] for item in items]
    cur.execute("SELECT id,current_version,item_key,kind,slug FROM material_items "
                "WHERE id IN (%s,%s) AND is_deleted=0 ORDER BY slug FOR UPDATE",(items[0]['id'],items[1]['id']))
    items=cur.fetchall()
    if {item['slug'] for item in items}!=set(RUNTIME_SHARED_SLUGS):
        from .errors import Failure,OperationError
        raise OperationError(Failure('material_runtime_dependencies_unavailable','系统创作基础素材暂不可用',
            'material_access','使用排查编号检查 platform 与 shared_assets 的已发布版本'))
    return [_pin_item(cur,cid,ref_type,task_id,item)[0] for item in items]


def copy_conversation_refs(cur,source_cid,target_cid):
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(source_cid,limit+1));rows=cur.fetchall()
    if len(rows)>limit:raise MaterialError('来源对话引用素材数量超过复制上限')
    refs=[(row['item_id'],row['item_version']) for row in rows]
    if not refs:return 0
    cur.executemany('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,%s)',[(target_cid,*ref) for ref in refs]);_increment_usage(cur,refs,retained=1)
    return len(refs)


def active_references(cur,*,limit,cursor=None):
    sql=('SELECT id,item_id,item_version,active_count AS n FROM material_version_usage '
         'WHERE is_deleted=0 AND active_count>0')
    args=[]
    if cursor:sql+=' AND (active_count<%s OR (active_count=%s AND id<%s))';args.extend([cursor[0],cursor[0],cursor[1]])
    sql+=' ORDER BY active_count DESC,id DESC LIMIT %s';args.append(limit+1);cur.execute(sql,args);rows=cur.fetchall();more=len(rows)>limit;rows=rows[:limit]
    return ({str(row['item_id'])+':'+str(row['item_version']):row['n'] for row in rows},
            (rows[-1]['n'],rows[-1].get('id')) if more and rows else None)


def has_active_reference(cur,item_id,item_version,*,lock=False):
    if lock:
        # Pin/release also writes this immutable version's usage row. Holding it
        # makes the following committed-reference check stable through GC rename.
        cur.execute('SELECT id FROM material_version_usage WHERE item_id=%s AND item_version=%s AND is_deleted=0 FOR UPDATE',(item_id,item_version))
        if not cur.fetchone():return True  # Missing bookkeeping: do not delete.
    cur.execute('SELECT EXISTS(SELECT 1 FROM material_task_refs WHERE item_id=%s AND item_version=%s '
                'AND active=1 AND is_deleted=0 LIMIT 1) AS active',(item_id,item_version))
    return bool(cur.fetchone()['active'])
