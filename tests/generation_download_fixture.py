"""Only the connection target is substituted. Exercise actual HTTP reads and file writes."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import time
from unittest.mock import patch

from shared import transfers


@contextmanager
def artifact(body, *, mode='ok'):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            try:
                if mode == 'headers':
                    self.wfile.write(b'HTTP/1.1 200 OK\r\nX-Test: ')
                    for _ in range(100):
                        self.wfile.write(b'x')
                        time.sleep(.02)
                    return
                self.send_response(200)
                if mode != 'unknown_length':
                    self.send_header('Content-Length', str(len(body) + int(mode == 'short')))
                self.end_headers()
                if mode == 'slow':
                    for i in range(len(body)):
                        self.wfile.write(body[i:i+1])
                        time.sleep(.02)
                else:
                    self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                pass

    @contextmanager
    def connect(url, deadline):
        assert url == address
        with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=transfers.remaining(deadline))) as client:
            yield client, '/original'

    address = 'https://controlled.invalid/original?token=fixture-private'
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server, patch.object(transfers, 'connection', connect):
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        try:
            yield address
        finally:
            server.shutdown()
            thread.join(timeout=1)
