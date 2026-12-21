"""Generate public HTTP and media events. Storage, SQL and paid CLI are isolated."""
import json
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from api import materials, main
from shared import catalog_gate, db, interactions, material_search, media, provider, telemetry
from shared.errors import media_failure


def http_fixtures():
    app=FastAPI()
    app.include_router(materials.router)
    app.dependency_overrides[materials.owner]=lambda:'owned'
    app.add_exception_handler(HTTPException,main.http_failure)
    with TestClient(app) as client, patch.object(db,'tx',side_effect=AssertionError('unexpected SQL')), \
            patch.object(materials,'upload_record',return_value='a'*32), \
            patch.object(materials,'upload_result') as record, patch.object(materials,'require_space'), \
            patch.object(materials.materials,'prepare_upload',side_effect=RuntimeError('PRIVATE')), \
            patch.object(catalog_gate.gate,'acquire',return_value=nullcontext()), \
            patch.object(material_search,'ready_state',return_value=dict(active_collection='owned',
                         state='ready',schema_version=material_search.SCHEMA_VERSION)), \
            patch.object(material_search,'hybrid_candidates',side_effect=lambda *args:material_search._rows(None)):
        upload=client.post('/api/library/uploads?filename=owned.zip',content=b'fixture')
        assert record.call_args.args[1]=='failed'
        search=client.get('/api/library/items?q=owned')
        assert search.json()['error']['code']=='material_search_receipt_invalid'
        assert upload.json()['error']['side_effect_state']=='unknown'
        assert upload.headers['x-upload-id']=='a'*32
        return {name:dict(status=r.status_code,json=r.json(),
                          headers={k:v for k,v in r.headers.items() if k in ('retry-after','x-upload-id')})
                for name,r in [('upload',upload),('search',search)]}


def generate(case, kind='video'):
    accepted=case=='accepted'
    reply={'ok':False,'error':{'code':'UPSTREAM_ERROR','http_status':429,'message':'PRIVATE',
                               'details':{'backend_code':'VIDEO_QUEUE_FULL'} if case=='full' else {}}}
    previous=None
    if accepted:
        previous=dict(state='accepted',task_id='owned-task',project_id=None,receipt='{}')
        reply=dict(ok=True,data=dict(task_id='owned-task',status='failed',error_code='CONTENT_POLICY'))
    runner=MagicMock(return_value=reply)
    job=dict(id=case if kind=='video' else kind+'-'+case,conversation_id='owned',turn_id='turn',kind='run_generation',run_id=None)
    def invoke(row):
        return provider._submit_or_collect(job,'key',kind,'one',
            ['updream','generate','--wait','--idempotency-key','key'],None,runner,row,None,{})
    with patch.object(provider,'persist_receipt') as saved, patch.object(media,'progress'):
        failure=media_failure(invoke(previous),'run_generation')
        receipt=saved.call_args.kwargs
        replay=dict(state=receipt['state'],error_code=receipt['error'],task_id='owned-task' if accepted else None)
        assert media_failure(invoke(replay),'run_generation')==failure
        runner.assert_called_once()
        if accepted:runner.assert_called_once_with(['updream','task','get','owned-task'])
        assert failure.side_effect_state=={'full':'none','unknown':'unknown','accepted':'accepted'}[case]
    with patch.object(media.workflow,'timing',return_value={'observed_at':1}), \
            patch.object(media.workflow,'stored',return_value={}), patch.object(db,'event') as event, \
            patch.object(interactions,'refresh_result',return_value=None),patch.object(interactions,'transfer_refresh'), \
            patch.object(db,'enqueue'),patch.object(db,'wake_media_after_commit'):
        media.publish(MagicMock(),job,'failed',{'error':failure.public()},[])
        return dict(kind=event.call_args.args[2],payload=event.call_args.args[3],turn_id='turn')


def failed_turns():
    import runpy
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit
    from shared import turns, storyboard_transport as transport
    from shared.errors import OperationError
    worker = Path(__file__).resolve().parents[1] / 'dsh-worker'
    sys.path.insert(0, str(worker))
    director = runpy.run_path(str(worker / 'main.py'))
    for role in ('director', 'script_writer', 'storyboard'):
        try:
            if role == 'director':
                director['require_terminal_success'](None)
            else:
                client = MagicMock()
                response = client.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.getheader.return_value = 'application/json'
                response.read1.side_effect = [b'{"choices":[{"finish_reason":"stop","message":{"content":""}}]}', b'']
                with patch.object(transport, 'HTTPSConnection', return_value=client), \
                        patch.object(transport, 'interruptible', return_value=nullcontext([None])), \
                        patch.object(transport, '_remaining'), patch.object(transport, 'ledger'):
                    transport.complete([], request_id='1'*32, role=role,
                                       configuration=('test', urlsplit('https://model.invalid'), 'dummy'))
        except OperationError as exc:
            failure = exc.failure
        else:
            raise AssertionError('invalid response accepted')
        if role == 'director':
            assert failure.code == 'director_terminal_invalid'
        else:
            client.request.assert_called_once()
            assert failure.code.endswith('_output_incomplete') and failure.side_effect_state == 'completed'
        # Inject the classified failure at settlement. No live director, SQL or model.
        cursor = MagicMock()
        cursor.fetchone.return_value = {'cancel_requested': False}
        with patch.object(turns,'tx',return_value=nullcontext(cursor)), patch.object(turns,'fence'), \
                patch.object(turns,'event') as event, patch.object(turns,'wake_next'), \
                patch('shared.director_queue.advance'), patch('shared.director_inbox.finish_attached'), \
                patch('shared.materials.release'), patch.object(interactions,'finish_refresh_turn'):
            turns.finish(dict(id='owned',lease='fixture',owner_id='fixture'), dict(id=role),
                         failure={'text':failure.message,'error':failure.public(role)})
            assert event.call_args.args[2] == 'turn.failed'
            yield dict(kind='turn.failed',payload=event.call_args.args[3],turn_id=role)


if __name__=='__main__':
    with patch.object(telemetry,'event') as log,telemetry.bind(trace_id='b'*32):
        result=http_fixtures()
        result['events']=[generate(case) for case in ('full','unknown','accepted')]
        result['events'].extend(generate('accepted', kind) for kind in ('audio','music'))
        result['turns']=list(failed_turns())
        names=[c.args[0] for c in log.call_args_list]
        assert names.count('provider.submit.start')==2 and names.count('job.result.prepared')==5
        assert 'catalog.search_failed' in names and 'library.upload.failed' in names
        print(json.dumps(result,ensure_ascii=False))
