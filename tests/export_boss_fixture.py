"""Bounded owned loopback S3 protocol fixture, including multipart failure points."""
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit, unquote
from unittest.mock import patch
from xml.sax.saxutils import escape


@contextmanager
def boss_fixture(*, corrupt=False, lost_complete=False, lost_create=False, block=False):
    state={'objects':{},'uploads':{},'creates':0,'aborts':0,'entered':Event(),'release':Event(),
           'corrupt':corrupt,'lost_complete':lost_complete,'lost_create':lost_create,'block':block,'queries':[]}
    class Handler(BaseHTTPRequestHandler):
        protocol_version='HTTP/1.1'
        def log_message(self,*_):pass
        def route(self):
            parsed=urlsplit(self.path)
            return unquote(parsed.path.split('/',2)[-1]),parse_qs(parsed.query,keep_blank_values=True)
        def reply(self,code,body=b'',headers=None):
            if isinstance(body,str):body=body.encode()
            self.send_response(code)
            self.send_header('Content-Length',str(len(body)))
            for key,value in (headers or {}).items():self.send_header(key,str(value))
            self.end_headers()
            if self.command!='HEAD':
                try:self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass
        def do_GET(self):
            key,q=self.route()
            if 'uploads' in q:
                state['queries'].append(q)
                prefix=q.get('prefix',[''])[0];maximum=int(q.get('max-uploads',['0'])[0])
                if not prefix or maximum!=2:return self.reply(400,'<Error><Code>InvalidRequest</Code></Error>')
                matching=[(uid,row) for uid,row in state['uploads'].items() if row['key'].startswith(prefix)]
                entries=''.join('<Upload><Key>'+escape(row['key'])+'</Key><UploadId>'+uid+'</UploadId></Upload>' for uid,row in matching[:2])
                return self.reply(200,'<ListMultipartUploadsResult><IsTruncated>'+str(len(matching)>2).lower()+'</IsTruncated>'+entries+'</ListMultipartUploadsResult>')
            data=state['objects'].get(key)
            if data is None:return self.reply(404,'<Error><Code>NoSuchKey</Code></Error>')
            headers={'ETag':'"'+hashlib.md5(data).hexdigest()+'"'}
            if self.headers.get('Range'):
                left,right=self.headers['Range'].split('=')[1].split('-');start,stop=int(left),int(right)
                headers['Content-Range']=f'bytes {start}-{stop}/{len(data)}'
                return self.reply(206,data[start:stop+1],headers)
            return self.reply(200,data,headers)
        do_HEAD=do_GET
        def do_POST(self):
            key,q=self.route();self.rfile.read(int(self.headers.get('Content-Length',0)))
            if 'uploads' in q:
                state['creates']+=1;uid='upload-'+str(state['creates']);state['uploads'][uid]={'key':key,'parts':{}}
                if state['lost_create']:
                    state['lost_create']=False
                    return self.reply(500,'<Error><Code>InternalError</Code></Error>')
                return self.reply(200,'<InitiateMultipartUploadResult><UploadId>'+uid+'</UploadId></InitiateMultipartUploadResult>')
            uid=q['uploadId'][0];row=state['uploads'].pop(uid,None)
            if not row:return self.reply(404,'<Error><Code>NoSuchUpload</Code></Error>')
            data=b''.join(row['parts'][part] for part in sorted(row['parts']))
            if state['corrupt']:data=bytes([data[0]^1])+data[1:]
            state['objects'][key]=data
            if state['lost_complete']:
                state['lost_complete']=False
                return self.reply(500,'<Error><Code>InternalError</Code></Error>')
            return self.reply(200,'<CompleteMultipartUploadResult><ETag>"complete"</ETag></CompleteMultipartUploadResult>')
        def do_PUT(self):
            key,q=self.route();data=self.rfile.read(int(self.headers['Content-Length']))
            state['entered'].set()
            if state['block']:state['release'].wait(15)
            state['uploads'][q['uploadId'][0]]['parts'][int(q['partNumber'][0])]=data
            return self.reply(200,headers={'ETag':'"'+hashlib.md5(data).hexdigest()+'"'})
        def do_DELETE(self):
            key,q=self.route();uid=q.get('uploadId',[None])[0]
            if uid:state['uploads'].pop(uid,None);state['aborts']+=1
            else:state['objects'].pop(key,None)
            return self.reply(204)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    env={'XIAOBAI_BOS_BUCKET':'owned-exports','XIAOBAI_BOS_ENDPOINT':f'http://127.0.0.1:{server.server_port}',
         'XIAOBAI_BOS_ACCESS_KEY_ID':'owned-test','XIAOBAI_BOS_SECRET_ACCESS_KEY':'owned-test',
         'XIAOBAI_BOS_PREFIX':'owned-export-fixture','XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://boss.example.test','XIAOBAI_BOS_RETRIES':'0'}
    try:
        with patch.dict(os.environ,env):yield state
    finally:
        state['release'].set();server.shutdown();server.server_close();thread.join(timeout=5)
