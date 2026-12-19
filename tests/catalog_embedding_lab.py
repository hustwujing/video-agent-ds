"""Loopback only. Count exact request identities, inputs and returned vectors."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch


@contextmanager
def gateway(*, maximum=6):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_POST(self):
            self.connection.settimeout(3)
            size = int(self.headers['Content-Length'])
            if not 0<size<=512*1024 or self.path!='/v1/embeddings' or self.headers['Authorization']!='Bearer lab':
                self.send_error(400)
                return
            data=json.loads(self.rfile.read(size))
            calls.append((self.headers.get('Idempotency-Key'),data['input']))
            if data['input']==['断开']:
                self.close_connection=True
                return
            rows=[{'index':i,'embedding':[3.,4.,0.,0.] if text in ('墨砚','天鹅座','新版本') else [0.,0.,3.,4.]}
                  for i,text in enumerate(data['input'])]
            body=json.dumps({'data':rows[::-1],'model':data['model']}).encode()
            self.send_response(200)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('x-request-id','server-'+str(len(calls)))
            self.end_headers()
            self.wfile.write(body)

    with TemporaryDirectory() as folder, HTTPServer(('127.0.0.1',0), Handler) as server:
        path=Path(folder)/'key'
        path.write_text('lab')
        thread=Thread(target=server.serve_forever,args=(.05,))
        thread.start()
        try:
            with patch.dict(os.environ,{
                    'XIAOBAI_LIBRARY_EMBEDDING_URL':f'http://127.0.0.1:{server.server_port}/v1/embeddings',
                    'XIAOBAI_LIBRARY_EMBEDDING_MODEL':'lab-v1','XIAOBAI_LIBRARY_EMBEDDING_DIMENSIONS':'4',
                    'XIAOBAI_LIBRARY_EMBEDDING_MAX_INPUTS':str(maximum),
                    'XIAOBAI_LIBRARY_EMBEDDING_KEY_FILE':str(path)}):
                yield calls
        finally:
            server.shutdown()
            thread.join(5)
            if thread.is_alive():
                raise AssertionError('Embedding fixture did not terminate')
