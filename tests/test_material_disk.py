"""Exercise the actual service script before any access to the container daemon."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MaterialDisk(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        (self.home/'scripts').mkdir()
        self.command = self.home/'scripts/milvus-local'
        shutil.copy(ROOT/'scripts/milvus-local', self.command)
        (self.home/'shared').symlink_to(ROOT/'shared')
        (self.home/'.venv').symlink_to(ROOT/'.venv')
        fake = self.home/'engine'
        fake.write_text('#!/bin/sh\necho "$1" >>"$XIAOBAI_DATA/calls"\nexit 17\n')
        fake.chmod(0o700)
        self.env = dict(PATH=os.environ['PATH'], PYTHONDONTWRITEBYTECODE='1',
                        XIAOBAI_DATA=str(self.home), XIAOBAI_DOCKER_BIN=str(fake),
                        XIAOBAI_STORAGE_REQUIRE_DATA_DISK='0')
        self.config = self.home/'milvus-standalone/disk-v1/user.yaml'

    def invoke(self, action, **settings):
        result = subprocess.run(['bash', str(self.command), action], cwd=self.home, timeout=15,
                                env={**self.env, **settings}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        return result.stderr

    def test_disk_only_and_drift_rejected(self):
        self.invoke('start')
        self.assertEqual(self.config.read_text().split(), [
            'common:', 'storageType:', 'local', 'localStorage:', 'path:', '/var/lib/milvus/data',
            'woodpecker:', 'storage:', 'type:', 'local'])
        self.assertEqual((self.home/'calls').read_text(), 'network\n')
        self.config.write_text('different')
        self.assertIn('Unexpected index disk configuration', self.invoke('start'))
        self.assertEqual(self.config.read_text(), 'different')
        self.assertEqual((self.home/'calls').read_text(), 'network\n')

    def test_invalid_ports_and_linked_volume(self):
        self.assertIn('Invalid index', self.invoke('start', XIAOBAI_MILVUS_LOCAL_PORT='19091'))
        self.config.parent.mkdir(parents=True, exist_ok=True)
        (self.config.parent/'milvus').symlink_to(self.home)
        self.assertIn('Invalid index', self.invoke('start'))
        self.assertFalse((self.home/'calls').exists())

    def test_relative_index_files_use_the_data_volume(self):
        source = self.command.read_text()
        self.assertIn('--workdir /var/lib/milvus/data -e MILVUSCONF=/milvus/configs', source)
        self.assertIn('container["Config"]["WorkingDir"] != "/var/lib/milvus/data"', source)
        self.assertIn('-v "$data_root/milvus:/var/lib/milvus"', source)
        self.assertIn('client.query(collection_name=alias', source)

    def test_unavailable_engine_does_not_report_stopped(self):
        self.invoke('stop')
        self.assertEqual((self.home/'calls').read_text(), 'ps\n')
