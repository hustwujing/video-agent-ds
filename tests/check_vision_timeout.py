"""Vision requests can outlast the old 25-second deadline; no external model call."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from shared import vision
from shared.settings import DATA
from shared.runtime_config import value, validate


class Gateway(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert body['messages'][0]['content'][1]['type']=='image_url'
        time.sleep(26)
        reply=json.dumps({'choices':[{'message':{'content':'识别成功'}}]}).encode()
        self.send_response(200); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(reply))); self.end_headers();self.wfile.write(reply)


def main():
    validate()
    assert value('VISION_TIMEOUT_SECONDS')==600
    assert value('DSH_TOOL_TIMEOUT_SECONDS')>600+value('DOCUMENT_TIMEOUT_SECONDS')
    server=ThreadingHTTPServer(('127.0.0.1',0),Gateway)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(dir=DATA/"tmp") as temp, patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'test-only'}):
            image=Path(temp)/'preview.jpg'; image.write_bytes(b'timeout-test-fixture')
            def connection(host,timeout):
                assert timeout==600
                return HTTPConnection('127.0.0.1',server.server_port,timeout=timeout)
            start=time.monotonic()
            stages=[]
            def progress(stage,**fields):stages.append(stage)
            with patch('shared.vision.HTTPSConnection',side_effect=connection):
                assert vision.recognize(image,progress=progress)=='识别成功'
            assert stages==['preparing','connecting','uploading','waiting_response','reviewing','completed'],stages
            elapsed=time.monotonic()-start
            assert elapsed>=26
            print('PASS: vision response after %.2fs succeeds with 600s timeout; tool bridge budget covers preprocessing and recognition' % elapsed)
    finally: server.shutdown();server.server_close()


if __name__=='__main__':main()
