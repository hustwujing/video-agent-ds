"""Owned loopback HTTP proves binary download authentication and byte bounds."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run_real_user_chaos_matrix as client_module
import user_case_journal as journal_module

import run_real_upload_edit as acceptance
import run_real_v4_workflows as v4_acceptance


class UploadDownload(unittest.TestCase):
    def test_secure_session_is_explicit_on_loopback_and_binary_download_is_bounded(self):
        content = b'\x00\xfforiginal binary\x00'
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path == '/login':
                    self.send_response(200)
                    self.send_header('Set-Cookie', 'owned_session=fixture; Secure; HttpOnly; Path=/')
                    self.end_headers(); return
                if self.path == '/redirect':
                    self.send_response(302); self.send_header('Location', '/inspect-cookie')
                    self.end_headers(); return
                if self.path == '/inspect-cookie':
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'leaked' if self.headers.get('Cookie') else b'clean'); return
                if self.headers.get('Cookie') != 'owned_session=fixture':
                    self.send_response(401); self.end_headers(); return
                body = (b'{"authenticated":true}' if self.path == '/api/check' else
                        b'x' * (1024**2 + 1) if self.path.endswith('/large') else content)
                self.send_response(200); self.send_header('Content-Length', str(len(body)))
                self.end_headers(); self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True); thread.start()
        previous = acceptance.BASE
        previous_v4 = v4_acceptance.BASE
        try:
            acceptance.BASE = f'http://127.0.0.1:{server.server_port}'
            client = acceptance.Client(); client.cid = 'owned'
            with client.opener.open(acceptance.BASE + '/login', timeout=5) as response: response.read()
            self.assertTrue(all(cookie.secure for cookie in client.cookies))
            with self.assertRaises(urllib.error.HTTPError) as caught:
                client.opener.open(acceptance.BASE + '/api/conversations/owned/assets/file', timeout=5)
            self.assertEqual(caught.exception.code, 401)
            self.assertEqual(acceptance.download(client, 'file'), content)
            with self.assertRaisesRegex(RuntimeError, 'byte bound'):
                acceptance.download(client, 'large')
            v4_acceptance.BASE = acceptance.BASE
            with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data') as directory, \
                    patch.object(v4_acceptance, 'DATA', Path(directory)), \
                    patch.object(journal_module, 'DATA', Path(directory)), \
                    patch.object(client_module, 'BASE', acceptance.BASE):
                flow = v4_acceptance.Workflow('owned', Path(directory)/'result.json')
                flow.client = client
                self.assertEqual(flow.call('GET', '/api/check'), {'authenticated': True})
                target = acceptance.BASE + '/api/conversations/owned/assets/file'
                with client.opener.open(flow.request('GET', target), timeout=5) as response:
                    self.assertEqual(response.read(), content)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(target, timeout=5)
                self.assertEqual(caught.exception.code, 401)
                for foreign in ('https://example.invalid/file', 'http://127.0.0.1:1/file'):
                    with patch.object(client.opener, 'open') as remote:
                        with self.assertRaisesRegex(ValueError, 'original API origin'):
                            flow.request('GET', foreign)
                        remote.assert_not_called()
                with client.opener.open(flow.request('GET', acceptance.BASE+'/redirect'), timeout=5) as response:
                    self.assertEqual(response.read(), b'clean')
                independent = v4_acceptance.Workflow('independent', Path(directory)/'other.json')
                self.assertIsNone(independent.request('GET', target).get_header('Cookie'))
        finally:
            acceptance.BASE = previous
            v4_acceptance.BASE = previous_v4
            server.shutdown(); server.server_close(); thread.join(timeout=5)


if __name__ == '__main__': unittest.main(verbosity=2)
