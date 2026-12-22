"""Real SQL material API ownership, Milvus recall handoff and soft-delete regression."""

from contextlib import contextmanager
import json
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from api.auth import owner
from shared import db,materials
from shared.api_gate import Gate


class Rollback(Exception):pass


def main():
    uid,other=db.ident(),db.ident();item_key=db.ident();slug='char_library_'+item_key[:8]
    gate=Gate();gate.rates={key:100000 for key in gate.rates};gate.read_burst=100000
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'library-'+uid[:8]))
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(other,'other-'+other[:8]))
            descriptor={'id':item_key,'kind':'character','slug':slug,'entity_id':slug,'title':'素材馆回归角色','description':'分页、权限与检索',
                        'tags':['回归'],'readiness':'ready','metadata':{'pack_id':slug,'canonical_name':'素材馆回归角色','entry_type':'单角色','aliases':['回归角色'],
                        'visual_domain':'测试','retrieval':{'trigger_scenarios':['测试'],'tags':['回归']}},'package_ref':{'storage':'bos','prefix':materials.library_prefix(),'sha256':'0'*64,'size':1},
                        'preview_ref':None,'file_index':[{'path':f'file-{i:03d}.txt','size':i} for i in range(30)],'file_count':30,'size_bytes':435,'owner_id':uid,'revision':1}
            documents=materials.search_documents(descriptor);descriptor['search_documents']=documents
            cur.execute('INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_index,file_count,size_bytes,owner_id,revision,created_by_name,last_uploaded_by) '
                        'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,1,%s,%s)',
                        (item_key,descriptor['kind'],slug,slug,descriptor['title'],descriptor['description'],db.encode(descriptor['tags']),descriptor['readiness'],db.encode(descriptor['metadata']),db.encode(descriptor['package_ref']),db.encode(descriptor['file_index']),30,435,uid,'library-'+uid[:8],'library-'+uid[:8]));item_id=cur.lastrowid
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)',(item_id,db.encode(descriptor),'0'*64))
            cur.execute('INSERT INTO material_version_usage(item_id,item_version) VALUES(%s,1)',(item_id,))
            cur.executemany('INSERT INTO material_item_files(item_id,item_version,file_seq,path,size_bytes) VALUES(%s,1,%s,%s,%s)',[(item_id,i+1,f'file-{i:03d}.txt',i) for i in range(30)])
            for i in range(30):cur.execute("INSERT INTO material_upload_history(history_key,item_key,actor_id,actor_name,revision,action,package_ref) VALUES(%s,%s,%s,'上传者',%s,'update','{}')",(db.ident(),item_key,uid,i+1))
            projection=materials.search_projection(descriptor)[0]
            cur.execute('INSERT INTO material_search_documents(doc_key,item_id,item_version,entity_type,entity_id,doc_hash) VALUES(%s,%s,1,%s,%s,%s)',
                        (projection['doc_key'],item_id,projection['entity_type'],projection['entity_id'],projection['doc_hash']))
            @contextmanager
            def borrowed():yield cur
            app.dependency_overrides[owner]=lambda:uid
            try:
                with patch.dict('os.environ',{'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}),patch('shared.db.tx',borrowed),patch('api.main.request_gate',gate), \
                     patch('shared.material_search.item_candidates',return_value=[item_id]),TestClient(app) as client:
                    listed=client.get('/api/library/items?q=回归角色&page_size=5');assert listed.status_code==200 and listed.json()['items'][0]['id']==item_key
                    detail=client.get('/api/library/items/'+item_key+'?page_size=7').json();assert detail['can_manage'] and len(detail['file_index'])==7 and len(detail['upload_history'])==7
                    assert client.get('/api/library/items/'+item_key+'/files?page=6&page_size=7').json()['items']==[]
                    assert len(client.get('/api/library/items/'+item_key+'/files?page=4&page_size=7').json()['items'])==7
                    app.dependency_overrides[owner]=lambda:other
                    denied=client.delete('/api/library/items/'+item_key);assert denied.status_code==403 and '只能删除自己上传' in denied.json()['detail']
                    app.dependency_overrides[owner]=lambda:uid
                    removed=client.delete('/api/library/items/'+item_key);assert removed.status_code==200
                    cur.execute('SELECT is_deleted,deleted_at FROM material_items WHERE id=%s',(item_id,));row=cur.fetchone();assert row['is_deleted'] and row['deleted_at']
                    cur.execute('SELECT COUNT(*) AS n FROM material_item_versions WHERE item_id=%s',(item_id,));assert cur.fetchone()['n']==1
                    cur.execute('SELECT COUNT(*) AS n FROM material_search_documents WHERE item_id=%s AND is_deleted=0',(item_id,));assert cur.fetchone()['n']==0
            finally:app.dependency_overrides.clear()
            raise Rollback()
    except Rollback:pass
    print('PASS: Milvus recall IDs hydrate MySQL rows, every detail list paginates, ownership is explicit, delete is soft and keeps immutable versions')


if __name__=='__main__':main()
