"""Owned browser-only IPC and bounded child capture; no remote calls or SQL."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import tempfile
import time
import urllib.parse

from shared.settings import DATA
from shared.storage_budget import require_data_path

LIMIT = 1024 * 1024
ID = re.compile(r'[0-9a-f]{32}')


def sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)


def write_new(path, value, *, limit=LIMIT):
    raw = (json.dumps(value, ensure_ascii=False, indent=2)+'\n').encode()
    if len(raw) > limit: raise ValueError('Browser evidence byte limit')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    sync(path.parent)
    return raw


def read_private(path, limit=LIMIT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > limit:
            raise ValueError('Invalid owned browser evidence')
        raw = stream.read(limit+1)
        if len(raw) > limit: raise ValueError('Browser evidence byte limit')
    return raw


class BrowserRun:
    def __init__(self):
        data = Path(DATA).resolve()
        if not data.is_dir(): raise ValueError('Browser DATA must already exist')
        parent = data/'real-machine-results'
        require_data_path(parent)
        parent.mkdir(exist_ok=True)
        sync(data)
        self.directory = Path(tempfile.mkdtemp(prefix='browser-owned-', dir=parent))
        sync(parent)
        nonce = secrets.token_hex(16)
        base = os.getenv('XIAOBAI_REAL_BROWSER_URL', 'http://127.0.0.1/updream-video-agent-ds/')
        parsed = urllib.parse.urlsplit(base)
        if (len(base)>2048 or parsed.username or parsed.password or parsed.query or parsed.fragment
                or not parsed.path.endswith('/') or not parsed.hostname
                or not (parsed.scheme=='https' or parsed.scheme=='http' and parsed.hostname in ('127.0.0.1','localhost','::1'))):
            raise ValueError('Invalid original browser origin')
        self.intent = {'schema_version':1, 'nonce':nonce, 'directory':str(self.directory), 'base':base,
                       'username':'real-browser-'+nonce, 'password':secrets.token_urlsafe(24),
                       'child_seconds':240, 'stream_bytes':LIMIT, 'journal_bytes':LIMIT}
        self.original = write_new(self.directory/'intent.json', self.intent, limit=16384)

    def environment(self, env):
        return {**env, 'XIAOBAI_BROWSER_JOURNAL_DIR':str(self.directory), 'XIAOBAI_BROWSER_NONCE':self.intent['nonce']}

    def verified(self, stdout):
        if read_private(self.directory/'intent.json',16384)!=self.original:
            raise ValueError('Original browser intent changed')
        raw = read_private(self.directory/'requests.json')
        state = json.loads(raw)
        if (state.get('schema_version')!=1 or state.get('nonce')!=self.intent['nonce']
                or state.get('username')!=self.intent['username']
                or state.get('intent_sha256')!=hashlib.sha256(self.original).hexdigest()
                or state.get('blocked') is not False or state.get('stage')!=5
                or state.get('business_passed') is not True or state.get('session_revoked') is not True
                or not isinstance(state.get('conversation_id'),str) or not ID.fullmatch(state['conversation_id'])
                or not isinstance(state.get('turn_id'),str) or not ID.fullmatch(state['turn_id'])):
            raise ValueError('Original browser completion evidence incomplete')
        records=state.get('requests')
        if not isinstance(records,list) or not 5<=len(records)<=30: raise ValueError('Browser request count bound')
        completed=[]; prior=None; attempt=0
        api=urllib.parse.urljoin(self.intent['base'],'api/');cid=state['conversation_id']
        shapes={'register':('POST',api+'register',201),'create':('POST',api+'conversations',201),
                'message':('POST',api+f'conversations/{cid}/messages',202),
                'delete':('DELETE',api+f'conversations/{cid}',200),'logout':('POST',api+'logout',200)}
        for index,row in enumerate(records):
            op=row.get('operation');body=row.get('body');shape=shapes.get(op)
            if (not shape or row.get('sequence')!=index+1 or not isinstance(body,str) or len(body.encode())>256*1024
                    or row.get('body_sha256')!=hashlib.sha256(body.encode()).hexdigest()
                    or (row.get('method'),row.get('url'))!=shape[:2]):
                raise ValueError('Original browser request receipt mismatch')
            if row.get('receipt_kind')=='headers_only':
                headers=row.get('response_headers')
                if (op!='register' or row.get('status')!=201 or not isinstance(headers,dict)
                        or set(headers)!={'status','content_length','content_type'} or headers['status']!=201
                        or type(headers['content_length']) is not int or not 0<=headers['content_length']<=2*LIMIT
                        or not isinstance(headers['content_type'],str) or len(headers['content_type'])>256
                        or row.get('header_projection_sha256')!=hashlib.sha256(json.dumps(headers,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
                        or 'response_sha256' in row or 'response_bytes' in row):
                    raise ValueError('Invalid headers-only registration receipt')
            elif (type(row.get('response_bytes')) is not int or not 0<row['response_bytes']<=2*LIMIT
                    or not re.fullmatch(r'[0-9a-f]{64}',row.get('response_sha256',''))):
                raise ValueError('Original browser response bytes missing')
            attempt=attempt+1 if prior and prior['operation']==op else 1
            if row.get('attempt')!=attempt or attempt>6 or len(completed)>=len(shapes) or op!=list(shapes)[len(completed)]:
                raise ValueError('Original browser operation order mismatch')
            if attempt>1 and (prior['state']!='admission_rejected' or prior['body']!=body):
                raise ValueError('Original browser request replayed')
            value=json.loads(body) if body else {}
            if op=='register' and (value.get('username')!=self.intent['username'] or value.get('password')!=self.intent['password']):
                raise ValueError('Original browser registration identity mismatch')
            if op=='message' and (not isinstance(value.get('request_id'),str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}',value['request_id'])
                                  or row.get('request_id')!=value['request_id']):
                raise ValueError('Original UI request identity missing')
            if row.get('state')=='admission_rejected':
                if row.get('status')!=503 or row.get('waiting') is not True: raise ValueError('Unconfirmed admission rejection')
            elif row.get('state')=='completed' and row.get('status')==shape[2]:
                if op=='create' and row.get('conversation_id')!=cid: raise ValueError('Original conversation mismatch')
                if op=='message' and row.get('turn_id')!=state['turn_id']: raise ValueError('Original turn mismatch')
                completed.append(op)
            else: raise ValueError('Unconfirmed original browser response')
            prior=row
        if completed!=list(shapes): raise ValueError('Browser original operations incomplete')
        receipts={}
        for line in stdout.splitlines():
            try: value=json.loads(line)
            except ValueError: continue
            if isinstance(value,dict) and value.get('case') in ('live_browser_identity','live_browser_setup','live_browser_user_flow'):
                if value['case'] in receipts: raise ValueError('Duplicate browser result')
                receipts[value['case']]=value
        if len(receipts)!=3: raise ValueError('Missing original browser results')
        for value in receipts.values():
            if value.get('username')!=state['username'] or value.get('nonce')!=state['nonce']:
                raise ValueError('Browser result identity mismatch')
        result=receipts['live_browser_user_flow'];setup=receipts['live_browser_setup']
        if (setup.get('conversation_id')!=cid or result.get('conversation_id')!=cid or result.get('turn_id')!=state['turn_id']
                or result.get('passed') is not True or result.get('session_revoked') is not True
                or result.get('visible_chars')!=state.get('visible_chars')):
            raise ValueError('Browser result does not match original journal')
        return result

    def capture(self, argv, *, env, cwd, timeout=240):
        if not 0<timeout<=240: raise ValueError('Browser child deadline bound')
        streams={};raws={'stdout':bytearray(),'stderr':bytearray()};process=None;started=time.monotonic();failure=None
        try:
            for name in raws:
                fd=os.open(self.directory/(name+'.log'),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                streams[name]=os.fdopen(fd,'wb')
            sync(self.directory)
            process=subprocess.Popen(argv,cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
            write_new(self.directory/'child.json',{'pid':process.pid,'nonce':self.intent['nonce'],'timeout':timeout})
            with selectors.DefaultSelector() as selected:
                selected.register(process.stdout,selectors.EVENT_READ,'stdout');selected.register(process.stderr,selectors.EVENT_READ,'stderr')
                while selected.get_map() or process.poll() is None:
                    remaining=timeout-(time.monotonic()-started)
                    if remaining<=0: raise subprocess.TimeoutExpired(argv,timeout)
                    for key,_ in selected.select(min(.1,remaining)):
                        data=os.read(key.fileobj.fileno(),65536)
                        if not data: selected.unregister(key.fileobj);continue
                        name=key.data;allowed=LIMIT-len(raws[name]);piece=data[:allowed]
                        streams[name].write(piece);streams[name].flush();os.fsync(streams[name].fileno());raws[name].extend(piece)
                        if len(data)>allowed: raise ValueError('Browser child output byte limit')
            return subprocess.CompletedProcess(argv,process.wait(),bytes(raws['stdout']).decode('utf-8',errors='replace'),bytes(raws['stderr']).decode('utf-8',errors='replace'))
        except BaseException as error:
            failure=type(error).__name__
            raise
        finally:
            if process is not None:
                # Reap the exact owned process group even when its leader has already exited.
                try: os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError: pass
                try: process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try: os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError: pass
                    process.wait(timeout=1)
                try: os.killpg(process.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                for stream in (process.stdout,process.stderr):
                    if stream: stream.close()
            for stream in streams.values(): stream.close()
            try:
                write_new(self.directory/'capture.json',{'nonce':self.intent['nonce'],'error_type':failure,
                          'returncode':process.returncode if process else None,'elapsed_seconds':time.monotonic()-started,
                          'streams':{name:{'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()} for name,raw in raws.items()}})
            except BaseException:
                if failure is None: raise
