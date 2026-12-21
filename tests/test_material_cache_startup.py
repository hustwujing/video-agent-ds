"""An SQLite file can exist before its package inventory is readable."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from shared import material_cache as cache
from shared.settings import DATA


class ConcurrentStartup(TestCase):
    def test_second_reader_waits_for_schema(self):
        started, release, entered = Event(), Event(), Event()
        initialize = cache._initialize

        def delayed():
            cache.path().touch()
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return initialize()

        def read():
            entered.set()
            cache.ensure_initialized()
            with cache.closing(cache.connect()) as connection:
                return connection.execute('SELECT COUNT(*) FROM package_cache').fetchone()[0]

        with TemporaryDirectory(dir=DATA/'tmp') as root, patch.object(cache, 'cache_root', return_value=Path(root)), \
                patch.object(cache, '_initialize', side_effect=delayed) as init, ThreadPoolExecutor(2) as pool:
            first = pool.submit(cache.ensure_initialized)
            try:
                self.assertTrue(started.wait(2))
                second = pool.submit(read)
                self.assertTrue(entered.wait(2))
                with self.assertRaises(TimeoutError):
                    second.result(.1)
            finally:
                release.set()
            self.assertEqual(first.result(2), cache.path())
            self.assertEqual(second.result(2), 0)
            self.assertEqual(init.call_count, 1)
