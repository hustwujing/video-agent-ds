"""Publish small editable example packs, derived from verified private packages."""
import json
from pathlib import Path
import tempfile
import zipfile
from shared import db,materials
from shared.settings import DATA


EXAMPLES = (('blueprint','dafeiyu_pet_comedy','视频模板包示例'),('character','char_doubao','角色素材包示例'),
            ('squad','squad_dounai_duo','角色小队包示例'),('shared','shared_assets','共享素材包示例'),('platform','platform','模型适配规则示例'))


def main():
    for kind,slug,title in EXAMPLES:
        with db.tx() as cur:
            source_kind = 'shared' if kind == 'platform' else kind
            cur.execute('SELECT * FROM material_items WHERE kind=%s AND slug=%s AND is_deleted=0',(source_kind,slug))
            raw=cur.fetchone()
        if not raw:raise RuntimeError('Missing example source '+slug)
        row=materials.decode(raw)
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as t:
            root=Path(t);source=root/'source.zip';materials.store().get(materials.private_ref(row['package_ref']),source)
            materials.unpack(source,root/'unpacked');folder=root/'unpacked/files'
            if row['kind']!='shared':
                metadata=json.loads((folder/'manifest.json').read_text())
                identifier='bp_material_example' if kind=='blueprint' else 'squad_material_example' if kind=='squad' else 'char_material_example'
                metadata['blueprint_id' if kind=='blueprint' else 'pack_id']=identifier
                metadata['title' if kind=='blueprint' else 'canonical_name']=title
                metadata['aliases']=[title];metadata['asset_readiness']='placeholder'
                if kind=='blueprint':
                    metadata['referenced_character_ids']=[]
                    for slot in metadata.get('slots',[]):slot['default_character_ref']=None
                if kind=='squad':metadata['member_pack_ids']=[]
                (folder/'manifest.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+'\n')
                package_slug=identifier
            else:package_slug=slug
            guide=(f'# {title}\n\n这是可编辑的结构示例。请先阅读 manifest.json 与配套文件。\n\n'
                   '1. 模板修改 blueprint_id，角色或小队修改 pack_id，并同步修改 library.json 中的 slug；使用字母、数字、下划线或短横线，避免覆盖已有素材。\n'
                   '2. 修改 title 或 canonical_name、aliases、retrieval 等元信息；JSON 中必须使用双引号，不允许注释或尾随逗号。\n'
                   '3. files 引用的说明、分镜、时间轴、提示词文件须完整保留；图片、音频等相对路径与包内文件一一对应。\n'
                   '4. 小队先上传各成员角色，再将 member_pack_ids 填成实际角色 ID；当前示例成员列表留空，需按实际填写。\n'
                   '5. 共享资源是整组替换，请保留 editing_presets、styles、audio_sfx、subtitles 的文件结构。\n'
                   '6. 修改完成后将 library.json 和 files/ 一起压缩为 ZIP；每个包只放一个模板或角色，可同时选择多个 ZIP 上传。\n\n'
                   '普通图片、视频或音频可在创作工作台直接上传，不需要按模板包入库。示例中的原始图片和音频仅用于说明组织方式，请替换为自己的素材。\n')
            (folder/'填写说明.md').write_text(guide)
            output=root/'example.zip'
            packed=materials.package_folder(folder,output,kind='shared' if row['kind']=='shared' else None,slug=package_slug)
            if packed['kind'] != source_kind:
                raise RuntimeError('Example manifest kind mismatch: '+slug)
            ref=materials.private_ref(materials.store().put(output))
            with db.tx() as cur:
                cur.execute('INSERT INTO material_examples(kind,title,description,filename,object_ref) VALUES(%s,%s,%s,%s,%s) '
                            'ON DUPLICATE KEY UPDATE title=VALUES(title),description=VALUES(description),filename=VALUES(filename),object_ref=VALUES(object_ref),is_deleted=0,mtime=NOW(6)',
                            (kind,title,'包含元信息、目录结构、配套文件与填写说明，可下载后修改',kind+'-example.zip',db.encode(ref)))
            print('Published',kind,flush=True)


if __name__=='__main__':main()
