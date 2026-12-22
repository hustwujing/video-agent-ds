"""Offline checks only. Never execute a child or open a database connection."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from credit_private_mysql import isolated, package


class PrivateServerGuards(unittest.TestCase):
    def setUp(self):
        worktree = Path(__file__).resolve().parents[1]
        tmp = worktree / '.data/tmp'
        tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=tmp)))
        self.database = 'xiaobai_claim_check_credits_' + '1' * 16
        base = self.root / 'portable/usr'
        self.binary = base / 'sbin/mysqld'
        self.binary.parent.mkdir(parents=True)
        self.binary.touch(mode=0o700)
        (base / 'lib/x86_64-linux-gnu').mkdir(parents=True)
        (base / 'share/mysql/english').mkdir(parents=True)
        (base / 'share/mysql/english/errmsg.sys').touch()
        self.enterContext(patch.dict(os.environ, XIAOBAI_TEST_MYSQLD=str(self.binary)))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('no child in offline tests')))
        self.enterContext(patch('pymysql.connect', side_effect=AssertionError('no SQL in offline tests')))

    def test_never_accept_system_or_ambiguous_packages(self):
        for raw in ('', 'mysqld', 'usr/sbin/mysqld', '/usr/sbin/mysqld'):
            with self.assertRaises(ValueError):
                package(raw)
        with self.assertRaises(ValueError), isolated(self.root, 'mysql'):
            self.fail('accepted an existing database')
        self.binary.chmod(0o720)
        with self.assertRaises(ValueError):
            package(self.binary)

    def test_no_network_or_inherited_configuration(self):
        with isolated(self.root, self.database) as server:
            args = server.argv(False)
            self.assertEqual(args[1], '--no-defaults')
            self.assertEqual(server.argv(True), args + ['--initialize-insecure'])
            self.assertEqual('--user=root' in args, os.geteuid() == 0)
            self.assertTrue({'--skip-networking', '--mysqlx=OFF', '--persisted-globals-load=OFF',
                             '--secure-file-priv=NULL', f'--socket={server.socket}',
                             f'--datadir={server.root}/data', f'--basedir={self.binary.parents[1]}'} <= set(args))
            self.assertEqual(set(server.environment()), {'LANG', 'HOME', 'TMPDIR', 'LD_LIBRARY_PATH'})
            self.assertEqual(server.environment()['LD_LIBRARY_PATH'], str(self.binary.parents[1] / 'lib/x86_64-linux-gnu'))

    def test_short_socket_unique_to_owned_root_and_no_reuse(self):
        with isolated(self.root, self.database) as a, isolated(self.root, self.database) as b:
            self.assertNotEqual(a.socket, b.socket)
            self.assertLess(len(a.socket.encode()), 100)
            self.assertEqual(Path(a.socket).parent.resolve(strict=True), a.root)
            Path(a.socket).touch()
            with self.assertRaises(RuntimeError):
                a.initialize()
            self.assertFalse(Path(b.socket).exists())
        self.assertFalse(a.root.exists())
        self.assertFalse(b.root.exists())
        self.assertTrue(self.binary.exists())

    def test_incomplete_child_evidence_blocks_pass_even_after_clean_exit(self):
        class Exited:
            pid = 1

            def wait(self, *, timeout):
                return 0

        with isolated(self.root, self.database) as server:
            server.log = server.root / 'child.log'
            for raw in (b'', b'unknown line', b'[ERROR] [MY-000000] bad', b'X' * 1_048_577):
                server.log.write_bytes(raw)
                server.proc = Exited()
                with self.assertRaises(AssertionError):
                    server._finish(1)
                self.assertEqual(server.logs, [])


if __name__ == '__main__':
    unittest.main()
