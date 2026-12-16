"""Real SQL, uncommitted fixtures: every browsable collection stays paginated."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from unittest.mock import patch
from fastapi.testclient import TestClient
from api.main import app
from api.auth import owner
from shared import db,workspace_projection,telemetry
from shared.api_gate import Gate
from scripts.real_machine_hooks import DirectToolEvidence


class Rollback(Exception):pass


def run_checks(evidence,identities,requests):
    original_tx=db.tx
    borrowed_context=ContextVar('pagination_borrowed_cursor',default=False)
    uid,cid,tid,material=identities
    gate=Gate();gate.rates={key:100000 for key in gate.rates};gate.read_burst=100000
    checks=[]
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'pagination-'+uid[:10]))
            conversation_ids=[]
            for _ in range(67):
                ident=db.ident();conversation_ids.append(ident)
                cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,created_at) VALUES(%s,%s,'分页测试',%s,'2026-01-01')",(ident,uid,ident))
            cid=conversation_ids[0]
            workspace={f'runs/run{i:03d}/run_state.json':{'size':i,'sha256':str(i)} for i in range(67)}
            workspace.update({f'文件夹/素材{i:03d}.txt':{'size':i,'sha256':str(i)} for i in range(67)})
            cur.execute('UPDATE conversations SET workspace=%s,next_seq=452 WHERE id=%s',(db.encode(workspace),cid))
            workspace_projection.replace(cur,cid,workspace)
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'user','{}','completed',c.owner_id FROM conversations c WHERE c.id=%s",(tid,cid,tid,cid))
            events=[(cid,1,tid,'turn.queued',db.encode({'source':'user','text':'长会话的原问题'}))]
            events.extend((cid,seq,tid,'turn.progress',db.encode({'stage':'working','message':'进度'+str(seq)})) for seq in range(2,451))
            events.append((cid,451,tid,'assistant.message',db.encode({'text':'最新回答'})))
            cur.executemany('INSERT INTO conversation_events(conversation_id,seq,turn_id,kind,payload) VALUES(%s,%s,%s,%s,%s)',events)
            for number in range(67):
                cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,%s,%s)',(db.ident(),cid,f'asset{number:03d}','text/plain',db.encode({'size':number,'sha256':str(number)})))
            cur.execute('INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,preview_ref,file_index,file_count,size_bytes,owner_id,revision,created_by_name,last_uploaded_by) '
                        "VALUES(%s,'character',%s,%s,'分页角色','','[]','ready','{}','{}',NULL,%s,67,67,%s,1,'分页用户','分页用户')",
                        (material,material,material,db.encode([{'path':f'file{i:03d}','size':i} for i in range(67)]),uid));material_row=cur.lastrowid
            cur.executemany('INSERT INTO material_item_files(item_id,item_version,file_seq,path,size_bytes) VALUES(%s,1,%s,%s,%s)',
                            [(material_row,i+1,f'file{i:03d}',i) for i in range(67)])
            for number in range(67):
                cur.execute("INSERT INTO material_upload_history(history_key,item_key,actor_id,actor_name,revision,action,package_ref) VALUES(%s,%s,%s,'分页用户',%s,'upload','{}')",(db.ident(),material,uid,number))
                cur.execute("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,'分页用户',%s,'completed')",(db.ident(),uid,f'upload{number:03d}.zip'))
                cur.execute("INSERT INTO material_sync_status(node,service,pid,state,revision) VALUES(%s,'dsh-worker',%s,'ready',1)",(f'pagination-{uid}-{number:03d}',10000+number))
            @contextmanager
            def borrowed():
                if borrowed_context.get():yield cur
                else:
                    # API background refresh keeps its own isolated connection.
                    with original_tx() as background:yield background
            @contextmanager
            def catalog_admitted():yield
            app.dependency_overrides[owner]=lambda:uid
            context_token=borrowed_context.set(True)
            try:
                catalog_rows=[{'entity_type':'character','id':'char-'+str(i),'title':'角色'+str(i)} for i in range(8)]
                preset_rows=[{'preset_id':'preset-'+str(i),'name':'预设'+str(i),'recommended_for':[],'_material_document_id':i+1} for i in range(8)]
                with patch.dict('os.environ',{'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}),patch('shared.db.tx',borrowed),patch('api.main.request_gate',gate), \
                     patch('shared.catalog_gate.gate.acquire',side_effect=catalog_admitted), \
                     patch('shared.catalog_service.search',side_effect=lambda query,entity_types,filters,top_k,offset,include_previews=False:{'results':catalog_rows[offset:offset+top_k],'total':len(catalog_rows)}), \
                     patch('shared.catalog_service.presets',side_effect=lambda category=None,after_id=0,limit=None:[dict(row) for row in preset_rows if row['_material_document_id']>after_id][:(limit or len(preset_rows))]),TestClient(app) as client:
                    collecting=False
                    def request(path):
                        response=client.get('/api/'+path)
                        requests.append((response.headers['x-request-id'],response.headers['x-trace-id'],response.status_code,response.request.method))
                        return response
                    def read(path):
                        response=request(path);assert response.status_code==200,(path,response.status_code,response.text[:500]);return response.json()
                    def get(path):
                        if collecting:return read(path)
                        return evidence.call('api.get',lambda:read(path),
                            lambda result:{'result_category':'page_returned','result_count':len(result)})
                    def collect(path,key='items',cursor_path=None):
                        nonlocal collecting
                        collecting=True
                        try:
                            return evidence.call('api.collect_pages',lambda:collect_pages(path,key,cursor_path),
                                lambda result:{'result_category':'collection_returned','result_count':len(result)})
                        finally:collecting=False
                    def collect_pages(path,key='items',cursor_path=None):
                        items=[];cursor='';pages=0
                        while True:
                            suffix=('&' if '?' in path else '?')+'page_size=17'+(('&'+(cursor_path or 'cursor')+'='+cursor) if cursor else '')
                            result=get(path+suffix)
                            assert len(result[key])<=17
                            items.extend(result[key]);info=result.get('pagination',result);cursor=info.get('next_cursor')
                            if not info['has_more']:break
                            pages+=1;assert cursor and pages<100
                        return items
                    conversations=collect('conversations?paged=1')
                    assert [row['id'] for row in conversations]==sorted(conversation_ids,reverse=True)
                    assert get('conversations/'+cid)['id']==cid
                    first=get('conversations?paged=1&page_size=17&cursor=')
                    removed=next(row['id'] for row in first['items'] if row['id']!=cid)
                    new=db.ident()
                    cur.execute('DELETE FROM conversations WHERE id=%s',(removed,))
                    cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'新插入',%s)",(new,uid,new))
                    next_page=get('conversations?paged=1&page_size=17&cursor='+first['next_cursor'])
                    assert [row['id'] for row in next_page['items']]==sorted(conversation_ids,reverse=True)[17:34],'cursor shifted after an insertion/deletion on a preceding page'
                    cur.execute('DELETE FROM conversations WHERE id=%s',(new,))
                    cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,created_at) VALUES(%s,%s,'分页测试',%s,'2026-01-01')",(removed,uid,removed))
                    checks.append('conversations with stable timestamp ties and direct old lookup')
                    runs=collect(f'conversations/{cid}/runs?paged=1');assert len(runs)==67 and len({row['run_id'] for row in runs})==67
                    assets=[];files=[];asset_cursor=workspace_cursor='';assets_done=workspace_done=False;pages=0
                    while True:
                        query=f'conversations/{cid}/files?paged=1&page_size=17'
                        if asset_cursor:query+='&asset_cursor='+asset_cursor
                        if workspace_cursor:query+='&workspace_cursor='+workspace_cursor
                        if assets_done:query+='&assets_done=1'
                        if workspace_done:query+='&workspace_done=1'
                        result=get(query)
                        assert len(result['assets'])<=17 and len(result['workspace'])<=17
                        assets.extend(result['assets']);files.extend(result['workspace'])
                        if not result['has_more']:break
                        asset_cursor=result.get('next_asset_cursor') or '';workspace_cursor=result.get('next_workspace_cursor') or ''
                        assets_done=result['assets_done'];workspace_done=result['workspace_done']
                        pages+=1;assert pages<100
                    assert len(assets)==67 and len(files)==134
                    checks.append('run IDs and workspace projection cursors without JSON expansion')
                    latest=get(f'conversations/{cid}/history?tail=1');assert len(latest['events'])==200 and latest['last_seq']==451
                    assert latest['context'][0]['seq']==1 and latest['context'][0]['payload']['_turn_status']=='completed'
                    seen={row['seq'] for row in latest['events']};before=latest['first_seq']
                    while latest['more_before']:
                        latest=get(f'conversations/{cid}/history?before={before}');assert len(latest['events'])<=200
                        values={row['seq'] for row in latest['events']};assert not seen.intersection(values)
                        seen.update(values);before=latest['first_seq']
                    assert seen==set(range(1,452))
                    checks.append('latest and backwards event windows with terminal context, no omissions')
                    detail=get('library/items/'+material+'?page_size=17');assert len(detail['file_index'])==17 and len(detail['upload_history'])==17
                    assert len(collect(f'library/items/{material}/files'))==67
                    history=collect(f'library/items/{material}/history');assert len(history)==67 and len({row['revision'] for row in history})==67
                    assert len(collect('library/uploads?mine=true'))==67
                    nodes=collect('library/sync-status',key='nodes');assert len([row for row in nodes if row['node'].startswith('pagination-'+uid)])==67
                    assert len(get('library/examples?page_size=2')['items'])<=2
                    checks.append('material file/history/upload/node/example pages')
                    def rejected(path,expected,reason):
                        def invoke():
                            with telemetry.bind(error_code='pagination_rejected',error_phase='pagination',
                                                reason=reason,injection_point=reason):
                                return request(path)
                        response=evidence.call('api.get_rejected',invoke,
                            lambda result:{'result_category':'negative_response','result_revision':result.status_code,'result_count':1})
                        assert response.status_code==expected,(reason,response.status_code)
                        telemetry.event('pagination.rejection_asserted',case='all_cursor_sql_collections',
                            request_id=response.headers['x-request-id'],trace_id=response.headers['x-trace-id'],
                            actual_status=response.status_code,expected_status=expected,reason=reason,
                            result_count=1,expected_count=1)
                    for path,reason in (
                        ('conversations?paged=1&page_size=1001','page_size_over_limit'),
                        ('conversations?paged=1&cursor=broken','invalid_conversation_cursor'),
                        (f'conversations/{cid}/files?paged=1&workspace_cursor=broken','invalid_workspace_cursor')):
                        rejected(path,422,reason)
                    for path,reason in ((f'conversations/{db.ident()}/files?paged=1','absent_conversation_files'),
                                        (f'conversations/{db.ident()}/runs?paged=1','absent_conversation_runs')):
                        rejected(path,404,reason)
                    # Catalog and preset subprocesses use local static files; no model calls.
                    a=get('studio/catalog?page_size=2');b=get('studio/catalog?page_size=2&cursor='+a['next_cursor'])
                    assert len(a['results'])==2 and len(b['results'])==2 and a['results']!=b['results']
                    a=get('studio/presets?paged=1&page_size=2');b=get('studio/presets?paged=1&page_size=2&cursor='+a['next_cursor'])
                    assert len(a['items'])==2 and len(b['items'])==2 and a['items']!=b['items']
                    checks.append('catalog/preset output bounded before subprocess transport; invalid and foreign pages rejected')
            finally:
                borrowed_context.reset(context_token)
                app.dependency_overrides.pop(owner,None)
            raise Rollback()
    except Rollback:pass
    return checks,cid


def main():
    identities=tuple(db.ident() for _ in range(4));uid,_,tid,material=identities
    requests=[]
    with DirectToolEvidence('all_cursor_sql_collections',{'turn_id':tid}) as evidence:
        checks,cid=run_checks(evidence,identities,requests)
        def routes():
            observed=[row for row in evidence.collector.observations if row['event']=='http.server.end']
            assert len(observed)==len(requests)>0
            assert all(method=='GET' for _,_,_,method in requests)
            assert {call['name'] for call in evidence.calls}=={'api.get','api.collect_pages','api.get_rejected'}
            return {'result_count':len(requests),'expected_count':len(observed)}
        evidence.assertion('dedicated_tools_first',routes)
        def duplicates():
            assert len({request for request,_,_,_ in requests})==len(requests)
            assert sum(status==422 for _,_,status,_ in requests)==3
            assert sum(status==404 for _,_,status,_ in requests)==2
            with db.tx() as cur:
                cur.execute('SELECT request_key FROM provider_attempts LIMIT 1')
                assert cur.fetchone() is None
            return {'submit_count':0,'result_count':len(requests),'expected_count':len(requests)}
        evidence.assertion('no_duplicate_side_effects',duplicates)
        def identity():
            with db.tx() as cur:
                for table,key,value in (('accounts','id',uid),('conversations','id',cid),('turns','id',tid),('material_items','item_key',material)):
                    cur.execute('SELECT '+key+' FROM '+table+' WHERE '+key+'=%s LIMIT 1',(value,))
                    assert cur.fetchone() is None,(table,'fixture did not roll back')
            errors=[row for row in evidence.collector.observations if row.get('error_code')=='pagination_rejected']
            expected={(request,trace,status) for request,trace,status,_ in requests if status>=400}
            actual={(row['identities']['request_id'],row['identities']['trace_id'],row['data']['status']) for row in errors}
            assert actual==expected and len(errors)==5
            return {'matched_count':len(actual),'expected_count':5,'resource_count':0}
        evidence.assertion('original_identity_preserved',identity)
    print('PASS: '+ '; '.join(checks)+'; all fixtures rolled back')


if __name__=='__main__':main()
