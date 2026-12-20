"""No-mock user-entry cases for ordinary, unexpected and changing requests."""

import argparse
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from shared import db
from shared.runtime_config import value as runtime_value
import owned_case_cleanup
from user_case_journal import UserJournal, MAX_BODY, MAX_REQUEST, wall_deadline, validate_receipt


BASE=os.getenv('XIAOBAI_REAL_API','http://127.0.0.1:3458')
TIMEOUT=int(os.getenv('XIAOBAI_REAL_USER_TIMEOUT','420'))
CASE_SECONDS=1800
if not 1 <= TIMEOUT <= 1800:raise ValueError('User wait timeout must be 1..1800 seconds')
INTERNAL_MARKERS=('Traceback','KeyError','/data/','Landlock','run-view','cli_execution','程序执行异常')


class Client:
    def __init__(self):
        self.cookies=CookieJar();self.opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.uid=None;self.cid=None;self.last_turn_id=None;self.username=None;self.pending_result=None
        self.flow=None
        self.rejection=None
        self.last_response_ids=None
        self.journal=None;self.deadline=time.monotonic()+CASE_SECONDS;self.cleanup_deadline=None

    def remaining(self):
        remaining=(self.cleanup_deadline or self.deadline)-time.monotonic()
        if remaining<=0:raise TimeoutError('Original user case deadline expired; retain journal')
        return remaining

    def ensure_journal(self):
        if self.journal is None:self.journal=UserJournal(timeout=CASE_SECONDS)
        return self.journal

    def call(self,method,path,value=None,*,raw=None,expected=(200,201,202)):
        if not path.startswith('/api/') or len(path)>1024 or '#' in path:
            raise ValueError('Only bounded same-origin API paths are accepted')
        parsed=urllib.parse.urlsplit(BASE)
        if (parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ('','/')
                or (parsed.scheme=='http' and parsed.hostname not in ('127.0.0.1','localhost','::1'))):
            raise ValueError('Unsafe acceptance API origin')
        headers={}
        if list(self.cookies):headers['Cookie']='; '.join(cookie.name+'='+cookie.value for cookie in self.cookies)
        if raw is not None:data=raw
        elif value is None:data=None
        else:data=json.dumps(value,ensure_ascii=False).encode();headers['Content-Type']='application/json'
        if len(data or b'')>MAX_REQUEST:raise ValueError('API request exceeds acceptance byte bound')
        self.remaining()
        mutation=method not in ('GET','HEAD')
        record=self.ensure_journal().begin(method,path,data) if mutation else None
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs):return None
        opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies),NoRedirect())
        try:
            for attempt in range(6):
                if record:self.journal.attempted(record)
                request=urllib.request.Request(BASE.rstrip('/')+path,data=data,headers=headers,method=method)
                with wall_deadline(min(60,self.remaining())):
                    try:response=opener.open(request,timeout=min(60,self.remaining()))
                    except urllib.error.HTTPError as error:response=error
                    with response:
                        status=response.code;body=response.read(MAX_BODY+1);response_headers=response.headers
                    if len(body)>MAX_BODY:raise ValueError('API response exceeds two MiB')
                    payload=json.loads(body) if body else {}
                    if not isinstance(payload,dict):raise ValueError('API response is not an object')
                validate_receipt(method,path,status,payload)
                waiting=status==503 and payload.get('waiting') is True
                if waiting and status not in expected and attempt<5:
                    retry=max(1,min(30,int(response_headers.get('Retry-After','1') or 1)))+attempt*.05
                    if retry>=self.remaining():
                        if record:self.journal.resolved(record,status,payload,rejected=True)
                        raise TimeoutError('Admission wait exceeds original case deadline')
                    time.sleep(retry);continue
                known=200<=status<300 or 400<=status<500 or waiting
                if record:
                    if known:self.journal.resolved(record,status,payload,rejected=status>=400)
                    else:raise RuntimeError('Original API side effect is unconfirmed; HTTP '+str(status))
                if status not in expected:raise AssertionError(f'{method} {path}: HTTP {status}')
                if method=='POST' and path.endswith('/messages') and status in (404,409,429):
                    self.rejection={'trace':response_headers.get('X-Trace-ID'),
                                    'request':response_headers.get('X-Request-ID'),
                                    'retry':response_headers.get('Retry-After'),'status':status}
                self.last_response_ids=dict(trace_id=response_headers.get('X-Trace-ID'),
                                            request_id=response_headers.get('X-Request-ID'))
                return status,payload
        except BaseException as error:
            if record and self.journal.blocked:self.journal.unknown(record,error)
            raise

    def start(self,title):
        suffix=db.ident()[:12];username='real-user-'+suffix;password=db.ident();self.username=username
        journal=self.ensure_journal();journal.identity(username=username,password=password)
        self.call('POST','/api/register',{'username':username,'password':password})
        with db.tx() as cur:
            cur.execute('SELECT id FROM accounts WHERE username=%s AND is_deleted=0 LIMIT 1',(username,));row=cur.fetchone()
            if not row:raise RuntimeError('Original registered account is not visible')
            self.uid=row['id']
        journal.identity(uid=self.uid)
        _,created=self.call('POST','/api/conversations',{'title':title});self.cid=created['id']
        journal.identity(cid=self.cid);return self

    def message(self,text,request_id,assets=(),expected=(202,)):
        result=self.call('POST',f'/api/conversations/{self.cid}/messages',
                         {'text':text,'request_id':request_id,'asset_ids':list(assets)},expected=expected)
        if result[0]==202:
            self.last_turn_id=result[1]['turn_id'];self.ensure_journal().identity(last_turn_id=self.last_turn_id)
        return result

    def upload(self,name,content):
        import hashlib
        if len(content)>64*1024*1024:raise ValueError('Owned fixture upload exceeds 64 MiB')
        _,intent=self.call('POST',f'/api/conversations/{self.cid}/assets/uploads',{'name':name,'size':len(content)},expected=(201,))
        metadata={'upload_id':intent['id'],'name':name,'bytes':len(content),'sha256':hashlib.sha256(content).hexdigest(),
                  'target_sha256':hashlib.sha256(intent['url'].encode()).hexdigest()}
        record=self.ensure_journal().begin('PUT','owned-upload:'+str(intent['id']),b'',metadata=metadata)
        try:
            self.journal.attempted(record)
            request=urllib.request.Request(intent['url'],data=content,headers=intent.get('headers') or {},method='PUT')
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self,*args,**kwargs):return None
            with wall_deadline(min(120,self.remaining())):
                with urllib.request.build_opener(NoRedirect()).open(request,timeout=min(120,self.remaining())) as response:
                    if response.status not in (200,201,204):raise RuntimeError('Owned upload response was not successful')
                    if len(response.read(16385))>16384:raise ValueError('Owned upload response exceeds 16 KiB')
                    self.journal.resolved(record,response.status,{'id':intent['id']})
        except BaseException as error:
            self.journal.unknown(record,error);raise
        _,asset=self.call('POST',f"/api/conversations/{self.cid}/assets/uploads/{intent['id']}/complete",{},expected=(200,))
        return asset['id']

    def activity(self):return self.call('GET',f'/api/conversations/{self.cid}/activity')[1]

    def wait_idle(self,timeout=TIMEOUT):
        if not 0<timeout<=1800:raise ValueError('Invalid bounded idle wait')
        deadline=min(self.deadline,time.monotonic()+timeout);seen=False;quiet=0
        while time.monotonic()<deadline:
            state=self.activity();seen=seen or state['running'] or state['queued']
            terminal=False
            if not state['running'] and not state['queued'] and self.last_turn_id:
                turn=self.call('GET',f'/api/conversations/{self.cid}/turns/{self.last_turn_id}')[1]
                terminal=turn['status'] in {'completed','failed','cancelled','interrupted'}
            settled=terminal if self.last_turn_id else seen
            if settled and not state['running'] and not state['queued']:
                quiet+=1
                if quiet>=2:return state
            else:quiet=0
            time.sleep(1)
        raise TimeoutError(f'conversation did not become idle: {self.cid}')

    def events(self):
        rows=[];after=0;total_bytes=0
        for _ in range(100):
            page=self.call('GET',f'/api/conversations/{self.cid}/history?after={after}')[1]
            batch=page['events'];total_bytes+=len(json.dumps(batch,ensure_ascii=False).encode())
            if total_bytes>8*1024*1024:raise ValueError('History exceeds eight MiB')
            rows.extend(batch)
            if len(rows)>4096:raise ValueError('History exceeds 4096 original events')
            if not page.get('more'):return rows
            if not batch:raise ValueError('History continuation has no cursor')
            if batch[-1]['seq']<=after:raise ValueError('History cursor failed to advance')
            after=batch[-1]['seq']
        raise ValueError('History page budget exceeded')

    def cleanup(self):
        original_failure=sys.exc_info()[0] is not None
        case={'uid':self.uid,'cid':self.cid,'username':self.username}
        self.cleanup_deadline=time.monotonic()+300
        try:
            if self.journal and self.journal.blocked:
                result={'cleanup_complete':False,'reason':'original_request_unknown','conversation_id':self.cid}
            else:
                with wall_deadline(300):
                    result=owned_case_cleanup.finish(case,
                        request_delete=lambda:self.call('DELETE',f'/api/conversations/{self.cid}',expected=range(100,600))[0],
                        revoke_session=lambda:self.call('POST','/api/logout',expected=range(100,600))[0],
                        timeout=min(300,self.remaining()))
            if self.journal:self.journal.cleanup(result)
        except Exception as error:
            result={'cleanup_complete':False,'reason':'cleanup_unknown','conversation_id':self.cid,'error_type':type(error).__name__}
        finally:self.cleanup_deadline=None
        if self.pending_result is not None:
            self.pending_result.update(cleanup_complete=result['cleanup_complete'])
            if not result['cleanup_complete']:self.pending_result['passed']=False
            if self.flow and result['cleanup_complete'] and not original_failure:
                self.flow.finish_flow(self.pending_result)
            print(json.dumps(self.pending_result,ensure_ascii=False),flush=True)
        return owned_case_cleanup.report(result,original_failure=original_failure)


def database_rows(client):
    with db.tx() as cur:
        cur.execute('SELECT id,status,source FROM turns FORCE INDEX(ix_turn_conversation) WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 65',(client.cid,));turns=cur.fetchall()
        cur.execute('SELECT pk_id,id,status,kind,OCTET_LENGTH(result) AS result_bytes,'
                    'CASE WHEN OCTET_LENGTH(result)<=262144 THEN result ELSE NULL END AS result '
                    'FROM media_jobs FORCE INDEX(ix_media_conversation) WHERE conversation_id=%s AND is_deleted=0 '
                    'ORDER BY run_id,status,id LIMIT 33',(client.cid,));jobs=list(cur.fetchall())
        cur.execute('SELECT active_run,checkpoint FROM conversations WHERE id=%s LIMIT 1',(client.cid,));conversation=cur.fetchone()
    if len(turns)>64 or len(jobs)>32:raise ValueError('Original case task count exceeds bound')
    jobs.sort(key=lambda row:row['pk_id'])
    for job in jobs:
        if (job.pop('result_bytes') or 0)>262144:raise ValueError('Original job result exceeds 256 KiB')
        job.pop('pk_id');job['result']=db.decode(job['result']) if job.get('result') else None
    return turns,jobs,conversation


def public_text(events):
    text='\n'.join(str(row.get('payload',{}).get('text') or '') for row in events if row['kind'] in {'assistant.message','turn.failed','job.failed'})
    assert text.strip(),'user received no visible response'
    assert not any(marker in text for marker in INTERNAL_MARKERS),text
    return text


def emit(name,client,**evidence):
    events=client.events();text=public_text(events)
    result={'case':name,'passed':True,'conversation_id':client.cid,'event_count':len(events),
            'visible_chars':len(text),**evidence}
    if client.flow:
        rows,jobs,_=database_rows(client)
        client.flow.record(client.cid,rows,jobs,len(text))
    client.pending_result=result;return result


def one_turn(name,prompt,*,capture=None,flow=None):
    client=Client().start(name)
    client.flow=flow
    refs={}
    try:
        client.message(prompt,'req-'+db.ident()[:16])
        if capture:
            refs['submission']=capture.phase(client,'submission',submit_count=1)
        client.wait_idle()
        turns,jobs,conversation=database_rows(client)
        assert turns and turns[0]['status']=='completed';assert not jobs
        if capture:
            if (len(turns)!=1 or turns[0]['id']!=client.last_turn_id or jobs or not conversation
                    or conversation['active_run'] or turns[0]['status']!='completed'):
                raise AssertionError('Unexpected turn identity, active run or media job')
            refs['execution']=capture.phase(client,'execution',result_count=len(turns),resource_count=len(jobs))
        result=emit(name,client,turns=len(turns),jobs=0)
        if capture:
            client.pending_result=None
            refs['delivery']=capture.phase(client,'delivery',result_count=result['visible_chars'])
    finally:
        cleaned=client.cleanup()
    if capture:
        result['cleanup_complete']=cleaned
        if cleaned:
            refs['cleanup']=capture.phase(client,'cleanup',matched_count=1)
        capture.finish_help(client,result,refs)
        print(json.dumps(result,ensure_ascii=False),flush=True)
    return result


def simple_help(*,capture=None):
    return one_turn('user_simple_help','你好，用简单的话说说你能帮我做什么。不要建立方案，不要生成任何素材。',capture=capture)


def conflicting_requirements(*,capture=None):
    return one_turn('user_conflicting_requirements','我要同一条成片必须同时是 9:16 竖屏和 16:9 横屏，既要立即拍摄又绝对不能提交任何生成。请先处理这个冲突。',flow=capture)


def ambiguous_flip_flop(*,capture=None):
    client=Client().start('user_ambiguous_flip_flop')
    client.flow=capture
    try:
        for index,text in enumerate(('我想拍海水净化视频，但先别建方案，只聊思路。','继续。','算了，换成手势舞；不对，还是刚才那个；先不要执行，请说清你理解的最终意图。'),1):
            client.message(text,f'flip-{index}-{db.ident()[:12]}');client.wait_idle()
        turns,jobs,_=database_rows(client);assert len([r for r in turns if r['source']=='user'])==3;assert not jobs
        return emit('user_ambiguous_flip_flop',client,turns=len(turns),jobs=0)
    finally:client.cleanup()


def duplicate_click(*,capture=None):
    client=Client().start('user_duplicate_click')
    client.flow=capture
    try:
        key='duplicate-'+db.ident()[:12];first=client.message('只回复一句简短的问候，不做其他事。',key)[1]
        second=client.message('只回复一句简短的问候，不做其他事。',key)[1]
        assert first['turn_id']==second['turn_id'];client.wait_idle();turns,_,_=database_rows(client)
        assert len([r for r in turns if r['source']=='user'])==1
        return emit('user_duplicate_click',client,turn_id=first['turn_id'])
    finally:client.cleanup()


def submission_delays(count):
    # Keep the initial burst, then let the API replenish one submission per interval.
    # The account queue, not the shared API rate bucket, is the subject of this case.
    from shared.api_gate import Gate
    gate = Gate()
    rate = gate.rates['submit']
    if rate < 1 or not 1 <= count <= 101:
        raise ValueError('Invalid submission capacity or burst length')
    # Empty creation uses ordinary writes. All submit tokens are available to messages.
    return [0 if i < gate.submit_burst else 1 / rate for i in range(count)]


def rejection_case(name, capture):
    from scripts.message_rejections import CASES as rejections
    expected, point = rejections[name]
    limit = runtime_value('QUEUE_OWNER_LIMIT') if expected == 429 else 1
    delays = submission_delays(limit + 1) if expected == 429 else ()
    client = Client().start(name)
    statuses, accepted, refs = [], [], {}

    def send(*args, **kwargs):
        status, payload = client.message(*args, **kwargs)
        statuses.append(status)
        if status == 202:
            accepted.append(client.last_turn_id)
        return status, payload

    try:
        if point == 'reused_request_id':
            key = 'conflict-' + db.ident()[:12]
            send('第一条消息，不执行工具。', key)
            _, rejection = send('同一请求号但内容已改变。', key, expected=(409,))
        elif point == 'missing_attachment':
            _, rejection = send('请理解这个附件。', 'missing-' + db.ident()[:12], ['f'*32], expected=(404,))
            send('刚才附件没上传成功，请告诉我怎么做，不要执行工具。', 'missing-help-' + db.ident()[:10])
        else:
            for index, delay in enumerate(delays):
                if delay:
                    time.sleep(delay)
                status, rejection = send(f'这是快速连发的第 {index+1} 条，只做文字回复，不要执行工具。',
                                         f'burst-{index}-{db.ident()[:10]}', expected=(202,429))
                if status == 429:
                    break
        if accepted:
            client.wait_idle()
        wanted = [404, 202] if expected == 404 else [202]*limit + [expected]
        if statuses != wanted or len(set(accepted)) != limit or not client.rejection:
            raise AssertionError(f'Unexpected admission sequence: {statuses}')
        detail = rejection.get('detail', '')
        if {409:'请求号', 404:'附件', 429:'账号'}[expected] not in detail:
            raise AssertionError('Unexpected rejection reason')
        if expected == 429 and ('等待' not in detail or rejection.get('waiting') is not True
                                or int(client.rejection['retry'] or 0) <= 0):
            raise AssertionError('Missing account backpressure instructions')
        if capture:
            refs['submission'] = capture.submission(client, client.rejection, len(accepted))
        with db.tx() as cur:
            cur.execute('SELECT id,status,source FROM turns FORCE INDEX(ix_turn_conversation) '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 102', (client.cid,))
            rows = cur.fetchall()
            cur.execute('SELECT id FROM media_jobs FORCE INDEX(ix_media_conversation) '
                        'WHERE conversation_id=%s LIMIT 1', (client.cid,))
            if (cur.fetchone() or [row['id'] for row in rows] != accepted
                    or any(row['source'] != 'user' or row['status'] != 'completed' for row in rows)):
                raise AssertionError('Accepted turns did not complete exactly once or produced media jobs')
        if capture:
            refs['execution'] = capture.phase(client, 'execution', result_count=len(rows), resource_count=0)
        result = emit(name, client, statuses=statuses, accepted_count=len(accepted))
        if capture:
            client.pending_result = None
            refs['delivery'] = capture.phase(client, 'delivery', result_count=result['visible_chars'])
    finally:
        cleaned = client.cleanup()
    if capture:
        result['cleanup_complete'] = cleaned
        if cleaned:
            refs['cleanup'] = capture.phase(client, 'cleanup', matched_count=1)
        capture.finish_rejection(client, result, refs, accepted)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


def reused_request_id_conflict(*, capture=None):
    return rejection_case('user_reused_request_id_conflict', capture)


def rapid_burst_capacity(*, capture=None):
    return rejection_case('user_rapid_burst_capacity', capture)


def missing_attachment(*, capture=None):
    return rejection_case('user_missing_attachment', capture)


def corrupt_video(*, capture=None):
    from scripts import corrupt_video_evidence as probe
    client = Client().start(probe.SELECTOR)
    refs = {}
    try:
        asset = client.upload('broken.mp4', b'not-a-video\x00\x01broken')
        client.message('请理解我上传的这个视频，如果文件有问题就明确告诉我。','broken-'+db.ident()[:12],[asset])
        if capture:
            refs['submission'] = capture.phase(client, 'submission', submit_count=1)
        client.wait_idle()
        turns, jobs, _ = database_rows(client)
        if (len(jobs) != 1 or jobs[0]['kind'] != 'video_read' or jobs[0]['status'] != 'failed'
                or ((jobs[0].get('result') or {}).get('error') or {}).get('code') != 'video_probe_failed'
                or [t['source'] for t in turns] != ['user','media'] or turns[0]['id'] != client.last_turn_id
                or any(t['status'] != 'completed' for t in turns)):
            raise AssertionError('Expected one failed probe followed by a completed media continuation')
        callback = turns[1]['id']
        if capture:
            refs['execution'] = capture._emit(client.cid, 'case.assertion', phase='execution',
                operation=probe.POINT, outcome='passed', result_count=0, job_id=jobs[0]['id'],
                origin_turn_id=client.last_turn_id, turn_id=callback)
        text = public_text(client.events())
        if '视频' not in text or not any(word in text for word in ('损坏','格式','无法','失败','不能','读取不了','打不开','重传','重新上传')):
            raise AssertionError('Missing user-facing explanation of corrupt video')
        result = emit(probe.SELECTOR, client, job_status=jobs[0]['status'], probe_code='video_probe_failed')
        if capture:
            client.pending_result = None
            refs['delivery'] = capture.phase(client, 'delivery', result_count=len(text))
    finally:
        cleaned = client.cleanup()
    if capture:
        result['cleanup_complete'] = cleaned
        if cleaned:
            refs['cleanup'] = capture.phase(client, 'cleanup', matched_count=1)
        capture.finish_probe(client, result, refs, callback)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


def wrong_type_attachment(*,capture=None):
    client=Client().start('user_wrong_type_attachment')
    client.flow=capture
    try:
        asset=client.upload('notes.txt','这不是视频'.encode())
        client.message('这是我的视频，请直接理解它；如果类型不对请直说。','wrong-type-'+db.ident()[:10],[asset]);client.wait_idle()
        turns,jobs,_=database_rows(client);assert turns[-1]['status']=='completed';assert not any((j.get('result') or {}).get('code')=='execution_failed' for j in jobs)
        return emit('user_wrong_type_attachment',client,jobs=len(jobs))
    finally:client.cleanup()


def cancel_and_resume(*,capture=None):
    client=Client().start('user_cancel_and_resume')
    client.flow=capture
    try:
        turn=client.message('请详细设计一个十镜头的复杂广告方案，但不要生成素材。','cancel-'+db.ident()[:12])[1]['turn_id']
        client.call('POST',f'/api/conversations/{client.cid}/turns/{turn}/cancel',expected=(200,));client.wait_idle()
        client.message('刚才已停止。现在只回复“已恢复”，不要执行工具。','resume-'+db.ident()[:12]);client.wait_idle()
        turns,_,_=database_rows(client);statuses=[row['status'] for row in turns if row['source']=='user']
        assert statuses[0]=='cancelled' and statuses[-1]=='completed',statuses
        return emit('user_cancel_and_resume',client,statuses=statuses)
    finally:client.cleanup()


def complex_plan_only(*,capture=None):
    client=Client().start('user_complex_plan_only')
    client.flow=capture
    try:
        from real_catalog_reply import catalog_reply
        client.message('使用素材馆的手势控舞方案，角色用胡桃默认造型，做 9:16 竖屏。请先给我库内角色图片多选卡，'
                       '我点选后只建立拍摄方案，不要提交生图或生视频。','plan-'+db.ident()[:12])
        client.wait_idle()
        catalog_reply(client)
        _,jobs,conversation=database_rows(client)
        if not conversation.get('active_run'):
            client.message('我确认使用手势控舞和胡桃，请现在建立方案，仍然不要生成。','plan-confirm-'+db.ident()[:10]);client.wait_idle()
            _,jobs,conversation=database_rows(client)
        assert conversation.get('active_run'),conversation;assert not jobs
        return emit('user_complex_plan_only',client,active_run=conversation['active_run'])
    finally:client.cleanup()


DSH_SERVICES = ('updream-video-ds-dsh-worker.service', 'updream-video-ds-dsh-worker@2.service',
                'updream-video-ds-dsh-worker@3.service')


def director_instances():
    import re
    instances = {}
    for unit in DSH_SERVICES:
        value = subprocess.run(['systemctl','show','--property=InvocationID','--value',unit],
                               check=True,text=True,capture_output=True,timeout=10).stdout.strip()
        if not re.fullmatch('[a-f0-9]{32}',value) or not int(value,16) or value in instances.values():
            raise ValueError('Missing or repeated director invocation')
        instances[unit] = value
    return instances


def verify_resume(before, after, first, second, turns, events):
    if (set(before) != set(DSH_SERVICES) or set(after) != set(before)
            or len(set(before.values()) | set(after.values())) != 2 * len(DSH_SERVICES)):
        raise ValueError('Director restart incomplete')
    if not first or not second or first == second or [r['id'] for r in turns] != [first,second]:
        raise ValueError('Unexpected original turns across director restart')
    replies = [row for row in events if row['kind'] == 'assistant.message' and row.get('turn_id') == second]
    if not replies or '珊瑚' not in public_text(replies):
        raise ValueError('Missing remembered phrase in the post-restart reply')


def restart_and_resume(*, capture=None):
    client=Client().start('user_restart_and_resume')
    client.flow=capture
    try:
        client.message('请记住暗号是“珊瑚”，只回复收到。','restart-before-'+db.ident()[:10]);client.wait_idle()
        first=client.last_turn_id
        before=director_instances()
        record=client.ensure_journal().begin('SERVICE_RESTART','owned-director-services',b'')
        record['before']=before
        client.journal.attempted(record)
        subprocess.run(['systemctl','restart',*DSH_SERVICES],check=True,timeout=60)
        active=subprocess.run(['systemctl','is-active',*DSH_SERVICES],check=True,text=True,capture_output=True,timeout=30)
        assert active.stdout.split().count('active')==3,active.stdout
        record['after']=director_instances()
        client.journal.resolved(record,200,{'status':'active'})
        client.message('刚才的暗号是什么？只回复暗号，不要执行工具。','restart-after-'+db.ident()[:10]);client.wait_idle()
        turns,jobs,conversation=database_rows(client)
        if jobs or not conversation.get('checkpoint'):
            raise ValueError('Missing checkpoint or unexpected media work')
        verify_resume(before,record['after'],first,client.last_turn_id,turns,client.events())
        return emit('user_restart_and_resume',client,checkpoint=True)
    finally:client.cleanup()


CASES={fn.__name__:fn for fn in (simple_help,conflicting_requirements,ambiguous_flip_flop,duplicate_click,
    reused_request_id_conflict,rapid_burst_capacity,missing_attachment,corrupt_video,wrong_type_attachment,
    cancel_and_resume,complex_plan_only,restart_and_resume)}


def main():
    global CASE_SECONDS
    parser=argparse.ArgumentParser();parser.add_argument('--case',choices=sorted(CASES));parser.add_argument('--output',type=Path)
    parser.add_argument('--process-log',action='append',default=[])
    parser.add_argument('--timeout',type=int,default=1200);parser.add_argument('--allow-service-restart',action='store_true');args=parser.parse_args()
    if not 60<=args.timeout<=1800:raise ValueError('Whole user invocation timeout must be 60..1800')
    CASE_SECONDS=args.timeout
    names=[args.case] if args.case else list(CASES)
    if 'restart_and_resume' in names and not args.allow_service_restart:raise ValueError('Director restart requires an explicit exclusive window')
    if args.output and args.output.exists():raise ValueError('Original result must not be overwritten')
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('Set XIAOBAI_RUN_REAL_USER_CHAOS=1 for real model/provider cases')
    capture=None
    if args.process_log:
        from scripts.message_rejections import CASES as rejections
        from user_rejection_capture import RejectionCapture
        selector = 'user_' + (args.case or '')
        from user_corrupt_video_capture import CorruptVideoCapture
        from director_flow_capture import DirectorCapture, ROUTES
        supported = {'simple_help', 'corrupt_video'}
        if (args.case not in supported and selector not in rejections and selector not in ROUTES) or not args.output:
            parser.error('Direct answer log capture requires a supported single case and a new --output')
        from real_edit_acceptance import log_argument
        from user_help_acceptance import HelpCapture
        capture_type = {'simple_help': HelpCapture, 'corrupt_video': CorruptVideoCapture}.get(args.case, RejectionCapture)
        if selector in ROUTES:
            capture_type=DirectorCapture
        capture=capture_type([log_argument(raw) for raw in args.process_log],
                            args.output.with_suffix('.process'),selector)
        capture.preflight()
    results=[]
    try:
        with wall_deadline(args.timeout):
            for name in names:
                results.append(CASES[name](capture=capture) if capture else CASES[name]())
    finally:
        if capture and not capture.finished:
            original_failure=sys.exc_info()[0] is not None
            try:
                capture.capture.finish(directory=capture.directory)
            except Exception as error:
                if not original_failure:raise
                print(json.dumps({'event':'real_case.capture_failed','error_type':type(error).__name__}),flush=True)
        if args.output:
            original_failure=sys.exc_info()[0] is not None
            try:
                args.output.parent.mkdir(parents=True,exist_ok=True)
                fd=os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'w') as out:
                    out.write(json.dumps(results,ensure_ascii=False,indent=2)+'\n');out.flush();os.fsync(out.fileno())
                UserJournal._sync(args.output.parent)
            except Exception as error:
                if not original_failure:raise
                print(json.dumps({'event':'real_case.result_persist_failed','error_type':type(error).__name__}),flush=True)


if __name__=='__main__':main()
