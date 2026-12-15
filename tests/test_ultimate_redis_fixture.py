"""Ordinary component checks: no capacity workload, SQL, or cloud request."""
import socket
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock, patch

import redis
from run_ultimate_100k import ROOT, wait_owned_redis


class OwnedRedisReadiness(TestCase):
    def child(self, statuses=None):
        process = Mock(pid=123)
        process.poll.side_effect = statuses or [None, None]
        return process

    def client(self, pid=123, cluster=0, ping=True):
        client = Mock()
        client.ping.return_value = ping
        client.info.side_effect = lambda section: {'process_id': pid} if section == 'server' else {'cluster_enabled': cluster}
        return client

    def test_foreign_pid_rejected_without_shutdown_or_retry(self):
        process, client = self.child(), self.client(pid=456)
        with self.assertRaisesRegex(AssertionError, 'original child'):
            wait_owned_redis(process, client)
        self.assertEqual(client.ping.call_count, 1)
        client.shutdown.assert_not_called()
        process.terminate.assert_not_called()

    def test_exit_before_or_during_readiness_is_not_accepted(self):
        for statuses in ([1], [None, 1]):
            with self.subTest(statuses=statuses), self.assertRaisesRegex(AssertionError, 'exited'):
                wait_owned_redis(self.child(statuses), self.client())

    def test_missing_noninteger_identity_and_cluster_mode_rejected(self):
        for pid, cluster in ((None, 0), (True, 0), ('123', 0), (123, None), (123, 1)):
            with self.subTest(pid=pid, cluster=cluster), self.assertRaises(AssertionError):
                wait_owned_redis(self.child(), self.client(pid, cluster))

    def test_false_ping_and_socket_error_obey_total_deadline(self):
        for error in (False, redis.TimeoutError('owned timeout')):
            process, client = self.child(), self.client(ping=False)
            if isinstance(error, Exception):
                client.ping.side_effect = error
            with self.subTest(error=type(error).__name__), patch('run_ultimate_100k.time.monotonic', side_effect=[0, .01, 11]), patch('run_ultimate_100k.time.sleep'), self.assertRaisesRegex(AssertionError, 'timed out'):
                wait_owned_redis(process, client, seconds=10)
            self.assertEqual(client.ping.call_count, 1)

    def test_actual_owned_local_process_identity(self):
        temporary_root = ROOT / '.data/source-migration/tmp'
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temporary_root, prefix='ultimate-redis-component-') as temporary:
            folder = Path(temporary)
            with socket.socket() as reserved:
                reserved.bind(('127.0.0.1', 0))
                port = reserved.getsockname()[1]
            with (folder / 'redis.log').open('wb') as output:
                process = subprocess.Popen(['redis-server', '--bind', '127.0.0.1', '--port', str(port),
                    '--save', '', '--appendonly', 'no', '--maxmemory', '16mb', '--maxmemory-policy', 'noeviction',
                    '--dir', str(folder)], stdout=output, stderr=subprocess.STDOUT)
                client = redis.Redis(host='127.0.0.1', port=port, socket_connect_timeout=.5, socket_timeout=.5)
                try:
                    result = wait_owned_redis(process, client, seconds=5)
                    self.assertEqual(result, {'pid': process.pid, 'cluster_enabled': 0})
                    self.assertTrue(client.ping())
                finally:
                    client.close()
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                self.assertIsNotNone(process.returncode)


if __name__ == '__main__':
    main(verbosity=2)
