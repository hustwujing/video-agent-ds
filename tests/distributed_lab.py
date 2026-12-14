"""Owned loopback services and child-process controls for fault integration tests."""
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import select
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit


class TCPProxy:
    """Cut only this test client's TCP path, including established sockets."""
    def __init__(self,host,port):
        self.target=(host,port);self.cut=threading.Event();self.closed=threading.Event()
        self.lock=threading.Lock();self.connections=set()
        self.server=socket.socket();self.server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        self.server.bind(('127.0.0.1',0));self.server.listen();self.server.settimeout(.2)
        self.port=self.server.getsockname()[1]
        self.thread=threading.Thread(target=self.accept,daemon=True);self.thread.start()

    def accept(self):
        while not self.closed.is_set():
            try:client,_=self.server.accept()
            except socket.timeout:continue
            except OSError:return
            threading.Thread(target=self.relay,args=(client,),daemon=True).start()

    def relay(self,client):
        upstream=None
        try:
            if self.cut.is_set():return
            upstream=socket.create_connection(self.target,timeout=2)
            with self.lock:self.connections.update((client,upstream))
            while not self.closed.is_set() and not self.cut.is_set():
                ready,_,_=select.select([client,upstream],[],[],.2)
                for source in ready:
                    data=source.recv(65536)
                    if not data:return
                    (upstream if source is client else client).sendall(data)
        except (OSError,ValueError):pass
        finally:
            with self.lock:
                self.connections.discard(client)
                if upstream:self.connections.discard(upstream)
            client.close()
            if upstream:upstream.close()

    def partition(self):
        self.cut.set()
        with self.lock:
            for connection in tuple(self.connections):
                try:connection.shutdown(socket.SHUT_RDWR)
                except OSError:pass
                connection.close()

    def heal(self):self.cut.clear()

    def close(self):
        self.closed.set();self.partition();self.server.close();self.thread.join(timeout=2)


class HTTPServices:
    """Actual HTTP transport with a tiny S3 test backend and metered fake provider."""
    def __init__(self):
        self.blobs={};self.requests=[];self.posts=0;self.polls=0
        self.pending_provider=False
        self.lock=threading.Lock();self.accepted=threading.Event();self.release=threading.Event();self.release.set()
        owner=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args):pass
            def reply(self,status,data=b'',**headers):
                self.send_response(status);self.send_header('Content-Length',str(len(data)))
                for key,val in headers.items():self.send_header(key,str(val))
                self.end_headers()
                if self.command!='HEAD' and data:
                    try:self.wfile.write(data)
                    except (BrokenPipeError,ConnectionResetError):pass
            def body(self):
                size=int(self.headers.get('Content-Length',0))
                if size>8*1024**2:raise ValueError('Test request too large')
                return self.rfile.read(size)
            def do_PUT(self):
                data=self.body();key=urlsplit(self.path).path
                with owner.lock:owner.blobs[key]=data
                self.reply(200,ETag='"'+hashlib.md5(data).hexdigest()+'"')
            def do_HEAD(self):self.object()
            def object(self):
                key=urlsplit(self.path).path
                with owner.lock:data=owner.blobs.get(key)
                if data is None:self.reply(404);return
                requested = self.headers.get('Range')
                if requested and self.command == 'GET':
                    import re
                    match = re.fullmatch(r'bytes=(\d+)-(\d+)', requested)
                    if not match:self.reply(416);return
                    start, stop = map(int, match.groups()); size = len(data)
                    if not 0 <= start <= stop < size:self.reply(416);return
                    self.reply(206,data[start:stop+1],ETag='"'+hashlib.md5(data).hexdigest()+'"',
                               **{'Content-Range':f'bytes {start}-{stop}/{size}'})
                    return
                self.reply(200,data,ETag='"'+hashlib.md5(data).hexdigest()+'"',**{'Content-Type':'application/octet-stream','Last-Modified':'Wed, 01 Jan 2025 00:00:00 GMT'})
            def do_POST(self):
                if self.path!='/submit':self.reply(404);return
                request=json.loads(self.body())
                with owner.lock:
                    owner.posts+=1;owner.requests.append(request)
                owner.accepted.set()
                if not owner.release.wait(20):self.reply(504);return
                task_id=request['key'] if owner.pending_provider else 'lab-original-task'
                self.reply(200,json.dumps({'ok':True,'data':{'task_id':task_id,'node_id':'lab'}}).encode(),**{'Content-Type':'application/json'})
            def do_GET(self):
                if self.path.startswith('/task/'):
                    with owner.lock:owner.polls+=1
                    task_id=self.path.rsplit('/',1)[-1] if owner.pending_provider else 'lab-original-task'
                    status='running' if owner.pending_provider else 'completed'
                    self.reply(200,json.dumps({'ok':True,'data':{'task_id':task_id,'task':{'id':task_id,'status':status}}}).encode(),**{'Content-Type':'application/json'})
                else:self.object()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler);self.server.daemon_threads=True
        self.url='http://127.0.0.1:'+str(self.server.server_port)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()

    def close(self):
        self.release.set();self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)


class Child:
    def __init__(self,script,environment,mode,*args):
        self.messages=queue.Queue();self.lines=[]
        self.process=subprocess.Popen([os.environ.get('DISTRIBUTED_TEST_PYTHON',__import__('sys').executable),str(script),'--worker',mode,*map(str,args)],
            env=environment,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
        self.thread=threading.Thread(target=self.read,daemon=True);self.thread.start()

    def read(self):
        for line in self.process.stdout:
            if len(self.lines)<200:self.lines.append(line[-4000:])
            try:value=json.loads(line)
            except ValueError:continue
            if value.get('test_event'):self.messages.put(value)

    def receive(self,event,timeout=20):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            try:message=self.messages.get(timeout=min(.2,max(.01,deadline-time.monotonic())))
            except queue.Empty:
                if self.process.poll() is not None:raise AssertionError('Child exited before '+event+': '+''.join(self.lines)[-3000:])
                continue
            if message['test_event']==event:return message
            if message['test_event']=='error':raise AssertionError('Child error: '+str(message))
        raise AssertionError('Timed out waiting for '+event+': '+''.join(self.lines)[-3000:])

    def send(self,command):
        self.process.stdin.write(command+'\n');self.process.stdin.flush()

    def kill(self):
        if self.process.poll() is None:self.process.kill()
        self.process.wait(timeout=5);self.thread.join(timeout=2)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:self.kill()
        self.thread.join(timeout=2)
        for stream in (self.process.stdin,self.process.stdout):
            try:stream.close()
            except (OSError,BrokenPipeError):pass
