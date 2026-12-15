"""Actual local process/file evidence; no cloud, model or production SQL calls."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from shared.settings import DATA
from owned_edit_artifacts import ArtifactArchive, MAX_FILE, needs_original_artifact_recovery


class OriginalCaseEvidence(unittest.TestCase):
    def setUp(self):
        temporary_root = DATA / 'tmp'
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='case-evidence-', dir=temporary_root)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_original_media_bytes_and_upload_identities_are_immutable(self):
        archive = ArtifactArchive(self.root / 'artifacts')
        archive.save('input', 'source.mp4', b'original source')
        archive.bind_input('source.mp4', 'owned-cid', 'input-asset')
        archive.save('output', 'result.mp4', b'invalid original output',
                     conversation_id='owned-cid', asset_id='output-asset', job_id='original-job')
        manifest_path = archive.path / 'manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        self.assertEqual(archive.summary()['manifest_sha256'], hashlib.sha256(manifest_path.read_bytes()).hexdigest())
        for row in manifest['records']:
            raw = (archive.path / row['file']).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])
            self.assertEqual(len(raw), row['bytes'])
            self.assertEqual(stat.S_IMODE((archive.path / row['file']).stat().st_mode), 0o600)
        self.assertEqual(manifest['records'][0]['asset_id'], 'input-asset')
        self.assertEqual(manifest['records'][1]['job_id'], 'original-job')
        with self.assertRaises(ValueError):
            archive.bind_input('source.mp4', 'other', 'other')
        with self.assertRaises(ValueError):
            archive.save('output', 'result.mp4', b'replacement')

    def test_download_saved_before_real_media_validation_rejects_invalid_file(self):
        import run_real_upload_edit as editing
        archive = ArtifactArchive(self.root / 'failed-media')
        archive.save('input', 'source.mp4', b'original source')
        client = SimpleNamespace(cid='owned-cid')
        jobs = [{'id': 'original-job', 'kind': 'agent_edit', 'status': 'completed'}]
        connection = MagicMock()
        cur = connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.side_effect = [
            [{'id': 'original-job', 'payload': {'harness': 'codex', 'result_mode': 'files'}}],
            [{'id': 'output-asset', 'name': 'original-result.mp4', 'object_ref': {
                'size': len(b'original invalid MP4'), 'sha256': hashlib.sha256(b'original invalid MP4').hexdigest()}}],
            [{'state': 'retired'}], [{'kind': 'job.completed', 'payload': {
                'job_id': 'original-job', 'kind': 'agent_edit', 'status': 'completed',
                'assets': [{'id': 'output-asset', 'name': 'original-result.mp4'}]}}],
            [{'job_id': 'original-job', 'last_issue': {}}],
        ]
        with patch.object(editing, 'rows', return_value=([{'status': 'completed'}], jobs, [])), \
                patch.object(editing.db, 'connect', return_value=connection), \
                patch.object(editing, 'download', return_value=b'original invalid MP4') as download:
            with self.assertRaises(subprocess.CalledProcessError):
                editing.verify(client, {}, 'video', 'codex', None, archive)
        self.assertEqual(download.call_count, 1)
        manifest = json.loads((archive.path / 'manifest.json').read_bytes())
        output = manifest['records'][-1]
        self.assertEqual((archive.path / output['file']).read_bytes(), b'original invalid MP4')
        self.assertEqual(output['job_id'], 'original-job')
        self.assertEqual(output['asset_id'], 'output-asset')
        self.assertTrue(archive.outputs_complete)
        self.assertFalse(needs_original_artifact_recovery(jobs, archive))

    def test_output_mapping_rejects_another_job_and_ambiguous_suffix(self):
        from run_real_upload_edit import original_outputs
        assets = [{'id': 'original', 'name': 'one-result.mp4', 'object_ref': {}},
                  {'id': 'unrelated', 'name': 'two-result.mp4', 'object_ref': {}}]
        payload = {'job_id': 'job', 'kind': 'agent_edit', 'status': 'completed', 'assets': assets[:1]}
        event = {'kind': 'job.completed', 'payload': payload}
        self.assertEqual(original_outputs(assets, [event], 'job', ('result.mp4',))['result.mp4']['id'], 'original')
        with self.assertRaises(RuntimeError):
            original_outputs(assets, [event], 'other-job', ('result.mp4',))
        with self.assertRaises(RuntimeError):
            original_outputs(assets, [{**event, 'payload': {**payload, 'assets': assets}}], 'job', ('result.mp4',))
        with self.assertRaises(RuntimeError):
            original_outputs(assets[1:], [event], 'job', ('result.mp4',))

    def test_output_write_manifest_and_download_failures_retain_remote_originals(self):
        jobs = [{'kind': 'agent_edit', 'status': 'completed'}]
        for fault in ('download', 'file_write', 'manifest'):
            with self.subTest(fault=fault):
                archive = ArtifactArchive(self.root / fault)
                archive.save('input', 'source.mp4', b'original source')
                if fault == 'download':
                    # No local output exists after the original HTTP read fails.
                    self.assertFalse(archive.outputs_complete)
                elif fault == 'file_write':
                    with patch('owned_edit_artifacts.os.fsync', side_effect=OSError('injected_full_disk')):
                        with self.assertRaises(OSError):
                            archive.save('output', 'result.mp4', b'original output', asset_id='asset', job_id='job')
                else:
                    with patch.object(archive, '_write_manifest', side_effect=OSError('injected_manifest_failure')):
                        with self.assertRaises(OSError):
                            archive.save('output', 'result.mp4', b'original output', asset_id='asset', job_id='job')
                    with self.assertRaises(ValueError):
                        archive.confirm_outputs(['result.mp4'])
                self.assertTrue(needs_original_artifact_recovery(jobs, archive))
                self.assertFalse(archive.summary()['outputs_complete'])

    def test_artifact_budget_and_path_rejection_preserve_originals(self):
        archive = ArtifactArchive(self.root / 'artifacts')
        for invalid in ('../escape', 'a/b', '.', 'a\\b'):
            with self.assertRaises(ValueError):
                archive.save('input', invalid, b'x')
        with self.assertRaises(ValueError):
            archive.save('input', 'huge', b'x' * (MAX_FILE + 1))
        for i in range(8):
            archive.save('input', f'fixture-{i}', b'original')
        with self.assertRaises(ValueError):
            archive.save('input', 'ninth', b'x')
        with self.assertRaises(FileExistsError):
            ArtifactArchive(archive.path)
        self.assertEqual(len(archive.records), 8)


if __name__ == '__main__':
    unittest.main()
