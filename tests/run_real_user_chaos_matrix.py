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
import owned_case_cleanup


BASE=os.getenv('XIAOBAI_REAL_API','http://127.0.0.1:3458')
TIMEOUT=int(os.getenv('XIAOBAI_REAL_USER_TIMEOUT','420'))
INTERNAL_MARKERS=('Traceback','KeyError','/data/','Landlock','run-view','cli_execution','程序执行异常')


class Client:
    def __init__(self):
        self.cookies=CookieJar();self.opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.uid=None;self.cid=None;self.last_turn_id=None;self.username=None;self.pending_result=None

    def call(self,method,path,value=None,*,raw=None,expected=(200,201,202)):
        headers={}
        if list(self.cookies):headers['Cookie']='; '.join(cookie.name+'='+cookie.value for cookie in self.cookies)
        if raw is not None:data=raw
        elif value is None:data=None
        else:data=json.dumps(value,ensure_ascii=False).encode();headers['Content-Type']='application/json'
        for attempt in range(6):
            request=urllib.request.Request(BASE+path,data=data,headers=headers,method=method)
            try:
                response=self.opener.open(request,timeout=60);status=response.status;body=response.read();response_headers=response.headers
            except urllib.error.HTTPError as error:
                status=error.code;body=error.read();response_headers=error.headers
            try:payload=json.loads(body) if body else {}
            except ValueError:payload={'raw':body.decode(errors='replace')}
            if status==503 and status not in expected and payload.get('waiting') is True and attempt<5:
                retry=max(1,min(30,int(response_headers.get('Retry-After','1') or 1)))
                time.sleep(retry+attempt*.05)
                continue
            if status not in expected:raise AssertionError(f'{method} {path}: HTTP {status}: {payload}')
            return status,payload

    def start(self,title):
        suffix=db.ident()[:12];username='real-user-'+suffix;password=db.ident();self.username=username
        self.call('POST','/api/register',{'username':username,'password':password})
        with db.tx() as cur:
            cur.execute('SELECT id FROM accounts WHERE username=%s AND is_deleted=0',(username,));self.uid=cur.fetchone()['id']
        _,created=self.call('POST','/api/conversations',{'title':title});self.cid=created['id'];return self

    def message(self,text,request_id,assets=(),expected=(202,)):
        result=self.call('POST',f'/api/conversations/{self.cid}/messages',
                         {'text':text,'request_id':request_id,'asset_ids':list(assets)},expected=expected)
        if result[0]==202:self.last_turn_id=result[1]['turn_id']
        return result

    def upload(self,name,content):
        _,intent=self.call('POST',f'/api/conversations/{self.cid}/assets/uploads',{'name':name,'size':len(content)},expected=(201,))
        request=urllib.request.Request(intent['url'],data=content,headers=intent.get('headers') or {},method='PUT')
        try:
            with urllib.request.urlopen(request,timeout=120) as response:
                if response.status not in (200,201,204):raise AssertionError(f'BOSS upload returned {response.status}')
        except urllib.error.HTTPError as error:
            raise AssertionError(f'BOSS upload returned {error.code}: {error.read()[:500]!r}') from error
        _,asset=self.call('POST',f"/api/conversations/{self.cid}/assets/uploads/{intent['id']}/complete",{},expected=(200,))
        return asset['id']

    def activity(self):return self.call('GET',f'/api/conversations/{self.cid}/activity')[1]

    def wait_idle(self,timeout=TIMEOUT):
        deadline=time.monotonic()+timeout;seen=False;quiet=0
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
        rows=[];after=0
        for _ in range(100):
            page=self.call('GET',f'/api/conversations/{self.cid}/history?after={after}')[1]
            batch=page['events'];rows.extend(batch)
            if not batch or not page.get('more'):break
            after=batch[-1]['seq']
        return rows

    def cleanup(self):
        original_failure=sys.exc_info()[0] is not None
        case={'uid':self.uid,'cid':self.cid,'username':self.username}
        # Include every HTTP status so Client.call cannot retry an admission response.
        result=owned_case_cleanup.finish(case,
            request_delete=lambda:self.call('DELETE',f'/api/conversations/{self.cid}',expected=range(100,600))[0],
            revoke_session=lambda:self.call('POST','/api/logout',expected=range(100,600))[0])
        if self.pending_result is not None:
            self.pending_result.update(cleanup_complete=result['cleanup_complete'])
            if not result['cleanup_complete']:self.pending_result['passed']=False
            print(json.dumps(self.pending_result,ensure_ascii=False),flush=True)
        return owned_case_cleanup.report(result,original_failure=original_failure)


def database_rows(client):
    with db.tx() as cur:
        cur.execute('SELECT id,status,source FROM turns WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id',(client.cid,));turns=cur.fetchall()
        cur.execute('SELECT id,status,kind,result FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id',(client.cid,));jobs=cur.fetchall()
        cur.execute('SELECT active_run,checkpoint FROM conversations WHERE id=%s',(client.cid,));conversation=cur.fetchone()
    for job in jobs:job['result']=db.decode(job['result']) if job.get('result') else None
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
    client.pending_result=result;return result


def one_turn(name,prompt):
    client=Client().start(name)
    try:
        client.message(prompt,'req-'+db.ident()[:16]);client.wait_idle();turns,jobs,_=database_rows(client)
        assert turns and turns[0]['status']=='completed';assert not jobs
        return emit(name,client,turns=len(turns),jobs=0)
    finally:client.cleanup()


def simple_help():return one_turn('user_simple_help','你好，用简单的话说说你能帮我做什么。不要建立方案，不要生成任何素材。')


def conflicting_requirements():return one_turn('user_conflicting_requirements','我要同一条成片必须同时是 9:16 竖屏和 16:9 横屏，既要立即拍摄又绝对不能提交任何生成。请先处理这个冲突。')


def ambiguous_flip_flop():
    client=Client().start('user_ambiguous_flip_flop')
    try:
        for index,text in enumerate(('我想拍海水净化视频，但先别建方案，只聊思路。','继续。','算了，换成手势舞；不对，还是刚才那个；先不要执行，请说清你理解的最终意图。'),1):
            client.message(text,f'flip-{index}-{db.ident()[:12]}');client.wait_idle()
        turns,jobs,_=database_rows(client);assert len([r for r in turns if r['source']=='user'])==3;assert not jobs
        return emit('user_ambiguous_flip_flop',client,turns=len(turns),jobs=0)
    finally:client.cleanup()


def duplicate_click():
    client=Client().start('user_duplicate_click')
    try:
        key='duplicate-'+db.ident()[:12];first=client.message('只回复一句简短的问候，不做其他事。',key)[1]
        second=client.message('只回复一句简短的问候，不做其他事。',key)[1]
        assert first['turn_id']==second['turn_id'];client.wait_idle();turns,_,_=database_rows(client)
        assert len([r for r in turns if r['source']=='user'])==1
        return emit('user_duplicate_click',client,turn_id=first['turn_id'])
    finally:client.cleanup()


def reused_request_id_conflict():
    client=Client().start('user_reused_request_id_conflict')
    try:
        key='conflict-'+db.ident()[:12];client.message('第一条消息，不执行工具。',key)
        status,payload=client.message('同一请求号但内容已改变。',key,expected=(409,))
        assert status==409 and '请求号' in payload.get('detail','');client.wait_idle()
        return emit('user_reused_request_id_conflict',client,http_status=status)
    finally:client.cleanup()


def rapid_burst_capacity():
    client=Client().start('user_rapid_burst_capacity')
    try:
        statuses=[]
        for index in range(3):
            status,_=client.message(f'这是快速连发的第 {index+1} 条，只做文字回复。',f'burst-{index}-{db.ident()[:10]}',expected=(202,429));statuses.append(status)
        assert statuses.count(429)>=1,statuses
        client.wait_idle();turns,_,_=database_rows(client)
        assert all(row['status']=='completed' for row in turns if row['source']=='user')
        return emit('user_rapid_burst_capacity',client,statuses=statuses)
    finally:client.cleanup()


def missing_attachment():
    client=Client().start('user_missing_attachment')
    try:
        status,payload=client.message('请理解这个附件。','missing-'+db.ident()[:12],['f'*32],expected=(404,))
        assert status==404 and '附件' in payload.get('detail','')
        # Give this API-only rejection a user-visible event through a normal follow-up.
        client.message('刚才附件没上传成功，请告诉我怎么做，不要执行工具。','missing-help-'+db.ident()[:10]);client.wait_idle()
        return emit('user_missing_attachment',client,http_status=status)
    finally:client.cleanup()


def corrupt_video():
    client=Client().start('user_corrupt_video')
    try:
        asset=client.upload('broken.mp4',b'not-a-video\x00\x01broken')
        client.message('请理解我上传的这个视频，如果文件有问题就明确告诉我。','broken-'+db.ident()[:12],[asset]);client.wait_idle()
        _,jobs,_=database_rows(client);assert jobs and jobs[0]['kind']=='video_read'
        code=((jobs[0].get('result') or {}).get('error') or {}).get('code');assert code in {'video_probe_failed','media_input_missing'},code
        return emit('user_corrupt_video',client,job_status=jobs[0]['status'],error_code=code)
    finally:client.cleanup()


def wrong_type_attachment():
    client=Client().start('user_wrong_type_attachment')
    try:
        asset=client.upload('notes.txt','这不是视频'.encode())
        client.message('这是我的视频，请直接理解它；如果类型不对请直说。','wrong-type-'+db.ident()[:10],[asset]);client.wait_idle()
        turns,jobs,_=database_rows(client);assert turns[-1]['status']=='completed';assert not any((j.get('result') or {}).get('code')=='execution_failed' for j in jobs)
        return emit('user_wrong_type_attachment',client,jobs=len(jobs))
    finally:client.cleanup()


def cancel_and_resume():
    client=Client().start('user_cancel_and_resume')
    try:
        turn=client.message('请详细设计一个十镜头的复杂广告方案，但不要生成素材。','cancel-'+db.ident()[:12])[1]['turn_id']
        client.call('POST',f'/api/conversations/{client.cid}/turns/{turn}/cancel',expected=(200,));client.wait_idle()
        client.message('刚才已停止。现在只回复“已恢复”，不要执行工具。','resume-'+db.ident()[:12]);client.wait_idle()
        turns,_,_=database_rows(client);statuses=[row['status'] for row in turns if row['source']=='user']
        assert statuses[0]=='cancelled' and statuses[-1]=='completed',statuses
        return emit('user_cancel_and_resume',client,statuses=statuses)
    finally:client.cleanup()


def complex_plan_only():
    client=Client().start('user_complex_plan_only')
    try:
        client.message('使用素材馆的手势控舞方案，角色用胡桃，做 9:16 竖屏。只建立拍摄方案，不要提交生图或生视频。','plan-'+db.ident()[:12]);client.wait_idle()
        _,jobs,conversation=database_rows(client)
        if not conversation.get('active_run'):
            client.message('我确认使用手势控舞和胡桃，请现在建立方案，仍然不要生成。','plan-confirm-'+db.ident()[:10]);client.wait_idle()
            _,jobs,conversation=database_rows(client)
        assert conversation.get('active_run'),conversation;assert not jobs
        return emit('user_complex_plan_only',client,active_run=conversation['active_run'])
    finally:client.cleanup()


def restart_and_resume():
    client=Client().start('user_restart_and_resume')
    try:
        client.message('请记住暗号是“珊瑚”，只回复收到。','restart-before-'+db.ident()[:10]);client.wait_idle()
        subprocess.run(['systemctl','restart','updream-video-ds-dsh-worker.service','updream-video-ds-dsh-worker@2.service','updream-video-ds-dsh-worker@3.service'],check=True,timeout=60)
        active=subprocess.run(['systemctl','is-active','updream-video-ds-dsh-worker.service','updream-video-ds-dsh-worker@2.service','updream-video-ds-dsh-worker@3.service'],check=True,text=True,capture_output=True,timeout=30)
        assert active.stdout.split().count('active')==3,active.stdout
        client.message('刚才的暗号是什么？只回复暗号，不要执行工具。','restart-after-'+db.ident()[:10]);client.wait_idle()
        _,_,conversation=database_rows(client);assert conversation.get('checkpoint')
        text=public_text(client.events());assert '珊瑚' in text,text
        return emit('user_restart_and_resume',client,checkpoint=True)
    finally:client.cleanup()


CASES={fn.__name__:fn for fn in (simple_help,conflicting_requirements,ambiguous_flip_flop,duplicate_click,
    reused_request_id_conflict,rapid_burst_capacity,missing_attachment,corrupt_video,wrong_type_attachment,
    cancel_and_resume,complex_plan_only,restart_and_resume)}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--case',choices=sorted(CASES));parser.add_argument('--output',type=Path);args=parser.parse_args()
    if os.getenv('XIAOBAI_RUN_REAL_USER_CHAOS')!='1':raise RuntimeError('Set XIAOBAI_RUN_REAL_USER_CHAOS=1 for real model/provider cases')
    results=[]
    try:
        names=[args.case] if args.case else list(CASES)
        for name in names:results.append(CASES[name]())
    finally:
        if args.output:
            args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
