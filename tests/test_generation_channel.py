"""Real inherited sockets and owned object storage. Never call a provider."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from shared import generation_channel as channel, process, provider
from shared.generation_inputs import _body, _identity


class GenerationChannel(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'tmp').mkdir()
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}))
        self.store = channel.ObjectStore()
        self.store.local = self.root / 'objects'
        self.enterContext(patch.object(channel, 'DATA', self.root))
        self.enterContext(patch('shared.objects.DATA', self.root))
        self.job = dict(id='b'*32, kind='run_generation', generation_domain='image')
        self.env = {'PATH':os.environ['PATH'], 'PYTHONPATH':str(Path(__file__).resolve().parents[1]),
                    'TMPDIR':str(self.root / 'tmp'), 'XIAOBAI_MEDIA_JOB_ID':self.job['id'],
                    'XIAOBAI_SERVICE':'edit-cli'}
        self.key = provider.request_key(self.job['id'], 'image', 'base', 'primary')
        self.identity = _identity(self.job['id'], self.key, 'image', 'base', 'primary')

    def child(self, script, timeout=12):
        with channel.archive_channel(self.job, self.env, None) as options:
            return process.run([sys.executable, '-c', script], timeout=timeout, env=self.env,
                               on_stderr=lambda _:None, output_limit=65536, **options)

    def test_concurrent_images_over_one_private_channel(self):
        result = self.child("""
import os
from concurrent.futures import ThreadPoolExecutor
from shared import generation_inputs, provider
def image(item):
    jid = os.environ['XIAOBAI_MEDIA_JOB_ID']
    key = provider.request_key(jid, 'image', item, 'primary')
    identity = (jid, key, 'image', item, 'primary')
    command = ['--model','test','--prompt',item * 19000]
    ref = generation_inputs.freeze(command, *identity)
    return generation_inputs.restore(ref, *identity)['prompt'] == item * 19000
with ThreadPoolExecutor(3) as pool:
    assert all(pool.map(image, ['青','橙','白']))
""")
        self.assertEqual(result.returncode, 0, result.stderr[-1024:])
        self.assertEqual(sum(p.is_file() for p in self.store.local.rglob('*')), 3)
        self.assertNotIn(channel.FD_ENV, self.env)
        self.assertFalse(list((self.root / 'tmp').iterdir()))

    def test_wrong_job_item_route_and_storage_namespace_are_denied(self):
        data = _body(['--model','test'], self.identity, None)
        def transfer(message):
            return channel._transfer(self.job, message, monotonic()+10, None)
        ref = json.loads(transfer(b'P'+data)[1:])
        for wrong in [dict(job_id='a'*32), dict(item_id='other'), dict(media_kind='video'), dict(tier='other')]:
            with self.assertRaises(ValueError):
                transfer(b'P'+json.dumps({**json.loads(data), **wrong}).encode())
        other = provider.request_key(self.job['id'], 'image', 'other', 'primary')
        for wrong in [dict(ref=dict(ref,prefix='other')), dict(item_id='other',request_key=other)]:
            with self.assertRaises(ValueError):
                transfer(b'G'+json.dumps({**self.identity,'ref':ref,**wrong}).encode())
        self.assertFalse(list((self.root / 'tmp').iterdir()))

    def test_truncated_frame_and_cli_exit_do_not_wait_for_another_client(self):
        with self.assertRaises(TimeoutError):
            self.child("""import os,time
os.write(int(os.environ['XIAOBAI_GENERATION_ARCHIVE_FD']), b'x')
time.sleep(10)
""", timeout=0.6)
        self.assertEqual(self.child('pass').returncode, 0)
        with channel.archive_channel({'kind':'post_assemble'}, self.env, None) as options:
            self.assertEqual(options, {})
            self.assertNotIn(channel.FD_ENV, self.env)

    def test_frame_bound_checked_before_reading_body(self):
        left, right = socket.socketpair()
        with left, right:
            left.sendall((channel.MAX_BYTES+2).to_bytes(4, 'big'))
            with self.assertRaises(ValueError):
                channel._receive(right, monotonic()+1)
