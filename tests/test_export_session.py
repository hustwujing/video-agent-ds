"""Isolated export contracts. No database, service launch or object access."""
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from botocore.exceptions import ClientError
from scripts import export_session as session
from shared import runtime_config
from shared.objects import digest
from export_library_fixture import PACKAGES, Library, absent, package, verify_manifest
from export_library_lab import database_name, environment, ingress
from material_export_acceptance import ExportEvidence, Journal, write_new
from run_real_material_exports import options, run


class ExportIsolation(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        scope = patch.object(session, 'ROOT', self.root)
        scope.start()
        self.addCleanup(scope.stop)

    def test_scope_explicit_for_deployed_library_and_four_owned_logs_for_all(self):
        command = ['--scope', 'all', '--output', str(self.root / 'test.json')]
        for args, expected in [(command, True), (command + ['--deployed-library'], False),
                               (['--scope=all'] + command[2:], True),
                               (['--scope', 'selected'] + command[2:], False)]:
            self.assertEqual(session.isolated(dict(command=session.COMMAND, args=args)), expected)
            self.assertEqual(options(args).isolated, expected)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            options(command + ['--process-log', 'api=wrong'])
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            options(['--scope', 'selected', '--deployed-library'] + command[2:])
        with self.assertRaises(ValueError):
            run('all', self.root / 'test.json', [])

    def test_log_identity_exclusive_and_rejects_reuse_links_and_substitutions(self):
        work, paths = session.prepare()
        env = {session.SESSION: work.name}
        started, logs = session.start(env)
        self.assertEqual((work, paths), (started, list(logs.values())))
        with self.assertRaises(FileExistsError):
            session.start(env)
        with self.assertRaises(ValueError):
            session.start({session.SESSION: '../deployed'})
        journal = Journal(self.root / 'test.json', 'all', execution_id=work.name)
        with self.assertRaises(ValueError):
            ExportEvidence('live_material_export_all', journal, list(reversed(logs.items())), isolated=True)
        for kind in ('link', 'written', 'readable', 'hardlink'):
            work, paths = session.prepare()
            if kind == 'link':
                paths[0].unlink()
                paths[0].symlink_to(paths[1])
            elif kind == 'written':
                paths[0].write_bytes(b'older')
            elif kind == 'readable':
                paths[0].chmod(0o644)
            else:
                os.link(paths[0], work / 'other')
            with self.assertRaises(ValueError):
                session.start({session.SESSION: work.name})

    def test_teardown_requires_original_receipt_and_all_service_logs(self):
        for original, complete in ((True, True), (False, True), (True, False)):
            work, paths = session.prepare()
            self.assertFalse(session.completed(work))
            write_new(work / 'database.result.json', dict(execution_id=work.name if original else 'other',
                      account_removed=True, database_removed=complete))
            for path in paths:
                self.assertFalse(session.completed(work))
                path.write_text('proof')
            self.assertEqual(session.completed(work), original and complete)

    def test_hermetic_environment_and_routing(self):
        a, _ = session.prepare()
        b, _ = session.prepare()
        inherited = dict(XIAOBAI_BOS_PREFIX='example', XIAOBAI_BOS_BUCKET='test',
                         XIAOBAI_LIBRARY_BOS_PREFIX='example/old', XIAOBAI_DB_HOST='old',
                         XIAOBAI_DB_USER='old', XIAOBAI_DB_NAME='old', XIAOBAI_DATA='old',
                         XIAOBAI_REDIS_URL='old', XIAOBAI_REAL_FRONTEND='old',
                         XIAOBAI_INGRESS_FRONTEND_ROOT='old', XIAOBAI_DB_PASSWORD='old')
        left, right = environment(a, inherited), environment(b, inherited)
        for key in ('XIAOBAI_BOS_PREFIX', 'XIAOBAI_LIBRARY_BOS_PREFIX', 'XIAOBAI_DB_NAME',
                    'XIAOBAI_DB_USER', 'XIAOBAI_DB_PASSWORD', 'XIAOBAI_REDIS_PREFIX'):
            self.assertNotEqual(left[key], right[key])
        self.assertFalse(any('old' in v for v in left.values()))
        self.assertEqual(left['XIAOBAI_DB_NAME'], database_name(a))
        self.assertLessEqual(len('updream-offline:' + database_name(a)), 64)
        self.assertNotIn('XIAOBAI_REAL_FRONTEND', left)
        with patch.dict(os.environ, left, clear=True):
            runtime_config.validate()
            self.assertEqual(runtime_config.value('LIBRARY_EXPORT_BATCH_SIZE'), 2)
            self.assertEqual(runtime_config.value('BOS_RETRIES'), 0)
            argv = ingress(a, 12341, 12342)
            cfg = Path(argv[-1]).read_text()
            self.assertIn('listen 127.0.0.1:12342;', cfg)
            self.assertIn('server 127.0.0.1:12341 max_conns=', cfg)
            self.assertNotIn('127.0.0.1:3458', cfg)
            self.assertNotIn('$request_uri', cfg.partition('log_format export')[2].partition(';')[0])
            fixture = Library(a)
            with patch.dict(os.environ, right), self.assertRaises(ValueError):
                fixture.guard()

    def test_all_snapshots_reject_old_omitted_or_mislabeled_packages(self):
        items = {}
        for rev, (kind, slug) in enumerate(PACKAGES, 1):
            path = self.root / f'{rev}.zip'
            result = package(path, kind, slug, rev)
            with zipfile.ZipFile(path) as zf:
                self.assertIsNone(zf.testzip())
                self.assertIn('files/中文目录/说明.txt', zf.namelist())
            items[slug] = dict(kind=kind, title=result['title'], version=1 + int(rev == 7), **digest(path))
        entries = [dict(row, id=key) for key, row in items.items()]
        heading = dict(scope='all', format='updream.material-export/v1', revision=7, total=6)
        job = dict(scope='all', processed=6, byte_count=sum(row['size'] for row in entries))
        verify_manifest(items, heading, entries, job)
        for bad in [entries[:-1], [*entries[1:], entries[1]], [dict(entries[0], version=1), *entries[1:]],
                    [dict(entries[0], sha256='a' * 64), *entries[1:]]]:
            with self.assertRaises(ValueError):
                verify_manifest(items, heading, bad, job)
        for field in (dict(scope='selected'), dict(total=5), dict(revision=6)):
            with self.assertRaises(ValueError):
                verify_manifest(items, {**heading, **field}, entries, job)

    def test_require_exact_boss_absence_not_denied_or_bucket_missing(self):
        class Probe:
            bucket = 'isolated'
            @property
            def client(self):
                return self
            def head_object(self, **args):
                self.args = args
                if self.status != 200:
                    raise ClientError({'ResponseMetadata': {'HTTPStatusCode':self.status},
                                       'Error': {'Code':self.code}}, 'HeadObject')
        probe = Probe()
        probe.status, probe.code = 404, 'NoSuchKey'
        absent(probe, 'one')
        self.assertEqual(probe.args, {'Bucket': 'isolated', 'Key': 'one'})
        for probe.status, probe.code in ((200, ''), (404, 'NoSuchBucket'), (403, 'AccessDenied'), (500, '500')):
            with self.assertRaises((ValueError, ClientError)):
                absent(probe, 'one')


if __name__ == '__main__':
    unittest.main()
