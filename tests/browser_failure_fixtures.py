"""Generate public HTTP and media events. Storage, SQL and provider transports are isolated."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import materials, main
from shared import catalog_gate, db, interactions, material_search, media, generation_public, telemetry
from shared.errors import ACCEPTED_FAILURES
from shared.media_errors import restore
from shared.media_routes import AcceptedRequest
from test_direct_media_adapters import adapter, intents, fake, PROMPT


def http_fixtures():
    app=FastAPI()
    app.include_router(materials.router)
    app.dependency_overrides[materials.owner]=lambda:'owned'
    app.add_exception_handler(HTTPException,main.http_failure)
    base = Path(__file__).resolve().parents[1] / '.data'
    base.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=base) as temporary, patch.object(materials,'DATA',Path(temporary)), \
            TestClient(app) as client, patch.object(db,'tx',side_effect=AssertionError('unexpected SQL')), \
            patch.object(materials,'upload_record',return_value='a'*32), \
            patch.object(materials,'upload_result') as record, patch.object(materials,'require_space'), \
            patch.object(materials.materials,'prepare_upload',side_effect=RuntimeError('PRIVATE')) as prepare, \
            patch.object(catalog_gate.gate,'acquire',return_value=nullcontext()), \
            patch.object(material_search,'ready_state',return_value=dict(active_collection='owned',
                         state='ready',schema_version=material_search.SCHEMA_VERSION)), \
            patch.object(material_search,'hybrid_candidates',side_effect=lambda *args:material_search._rows(None)):
        (materials.DATA/'tmp').mkdir()
        upload=client.post('/api/library/uploads?filename=owned.zip',content=b'fixture')
        prepare.assert_called_once()
        assert record.call_args.args[1]=='failed'
        search=client.get('/api/library/items?q=owned')
        assert search.json()['error']['code']=='material_search_receipt_invalid'
        assert upload.json()['error']['side_effect_state']=='unknown'
        assert upload.headers['x-upload-id']=='a'*32
        return {name:dict(status=r.status_code,json=r.json(),
                          headers={k:v for k,v in r.headers.items() if k in ('retry-after','x-upload-id')})
                for name,r in [('upload',upload),('search',search)]}


def publish(job_id, phase, public, diagnostic=None):
    job=dict(id=job_id,conversation_id='owned',turn_id='turn',kind='run_generation',run_id=None)
    with patch.object(media.workflow,'timing',return_value={'observed_at':1}), \
            patch.object(media.workflow,'stored',return_value={}), patch.object(db,'event') as event, \
            patch.object(interactions,'refresh_result',return_value=None),patch.object(interactions,'transfer_refresh'), \
            patch.object(db,'enqueue') as enqueue,patch.object(db,'wake_media_after_commit'):
        media.publish(MagicMock(),job,'failed',dict(phase=phase,error=public),[],provider_diagnostic=diagnostic)
        assert db.encode(enqueue.call_args.args[4].get('untrusted_diagnostic')) == db.encode(diagnostic)
        kind, payload = event.call_args.args[2:4]
        projected = generation_public.event(kind, payload)
        assert projected['result']['error'] == public
        assert not any(word in db.encode(projected) for word in ('PRIVATE', 'owned-task', 'untrusted_diagnostic'))
        return dict(kind=kind, payload=projected, turn_id='turn')


async def generate(case):
    name = 'openai-image' if case == 'full' else 'ark-video'
    api = adapter(name)
    api = replace(api, scope=replace(api.scope, job=case, request='request-' + case))
    if case == 'accepted':
        original = AcceptedRequest(api.route, api.scope.request, 'owned-task')
        transport = fake(dict(id='owned-task', status='failed',
                              error=dict(code='content_policy_violation', message='PRIVATE')))
        result = await api.query(original, transport, prompt=PROMPT)
        request = transport.send.await_args.args[1]
        assert (request.method, request.path) == ('GET', '/contents/generations/tasks/owned-task')
    else:
        # The same HTTP status is insufficient evidence of rejection on an asynchronous route.
        transport = fake(dict(error=dict(code='RateLimitReached', message='PRIVATE')), 429)
        result = await api.submit(next(intents(name)), transport)
        assert transport.send.await_args.args[1].method == 'POST'
    assert result.state == {'full':'rejected','unknown':'unknown','accepted':'failed'}[case]
    result.incident.log()
    replay = restore(db.decode(db.encode(result.incident.private_record())), api.scope)
    assert replay.public() == result.incident.public()
    diagnostic = replay.for_agent(api.scope)['untrusted_diagnostic']
    reason = diagnostic['causes'][0]
    assert not diagnostic['allow_resubmit'] and reason['reason'] == 'PRIVATE'
    assert reason['code'] == ('content_policy_violation' if case == 'accepted' else 'RateLimitReached')
    assert replay.failure().side_effect_state == {'full':'none','unknown':'unknown','accepted':'accepted'}[case]
    transport.send.assert_awaited_once()
    return publish(case, api.route.adapter.role, replay.public(), diagnostic)


def generation_events():
    events = [asyncio.run(generate(case)) for case in ('full','unknown','accepted')]
    # UI-only projection. No direct audio or music provider is configured.
    for phase in ('audio','music'):
        events.append(publish(phase + '-accepted', phase, ACCEPTED_FAILURES['CONTENT_POLICY'].public()))
    return events


def failed_turns():
    import runpy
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
        result['events']=generation_events()
        result['turns']=list(failed_turns())
        names=[c.args[0] for c in log.call_args_list]
        errors = [c.kwargs for c in log.call_args_list if c.args[0] == 'media.provider.error']
        assert len(errors) == 3 and names.count('job.result.prepared') == 5
        for row, event in zip(errors, result['events'][:3], strict=True):
            assert row['public_error'] == event['payload']['result']['error']
            assert row['diagnostic']['reference'] == row['public_error']['reference']
            assert row['diagnostic']['causes'][0]['reason'] == 'PRIVATE'
        assert 'catalog.search_failed' in names and 'library.upload.failed' in names
        print(json.dumps(result,ensure_ascii=False))
