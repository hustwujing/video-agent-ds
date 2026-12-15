"""Preserve exact synthetic inputs and downloaded outputs before test cleanup."""
import hashlib
import json
import os
from pathlib import Path

from shared.storage_budget import require_data_path, require_space

MAX_FILE = 1024**2
MAX_FILES = 8
MAX_TOTAL = MAX_FILE * MAX_FILES


class ArtifactArchive:
    def __init__(self, path):
        self.path = Path(path).absolute()
        if self.path.resolve() != self.path:
            raise ValueError('Artifact archive cannot follow symlinks')
        require_data_path(self.path)
        require_space(self.path.parent, MAX_TOTAL)
        self.path.mkdir(mode=0o700)
        self.records = []
        self.total = 0
        self.manifest_sha256 = None
        self.outputs_complete = False

    def save(self, role, name, raw, *, conversation_id='', asset_id='', job_id=''):
        if role not in {'input', 'output'} or not isinstance(raw, bytes):
            raise ValueError('Invalid artifact role or bytes')
        if (not name or len(name.encode()) > 256 or Path(name).name != name
                or name in {'.', '..'} or '\\' in name):
            raise ValueError('Invalid synthetic artifact name')
        if len(raw) > MAX_FILE or len(self.records) >= MAX_FILES or self.total + len(raw) > MAX_TOTAL:
            raise ValueError('Artifact evidence exceeds byte or count budget')
        if any(row['role'] == role and row['name'] == name for row in self.records):
            raise ValueError('Duplicate artifact evidence')
        filename = f'{role}-{len(self.records):02d}.bin'
        target = self.path / filename
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        record = {'role': role, 'name': name, 'file': filename, 'bytes': len(raw),
                  'sha256': hashlib.sha256(raw).hexdigest(), 'conversation_id': conversation_id,
                  'asset_id': asset_id, 'job_id': job_id}
        self.records.append(record)
        self.total += len(raw)
        self._write_manifest()
        return record

    def bind_input(self, name, conversation_id, asset_id):
        records = [row for row in self.records if row['role'] == 'input' and row['name'] == name]
        if len(records) != 1 or records[0]['asset_id'] or not conversation_id or not asset_id:
            raise ValueError('Original input upload identity cannot be replaced')
        records[0].update(conversation_id=conversation_id, asset_id=asset_id)
        self._write_manifest()

    def confirm_outputs(self, names):
        outputs = [row for row in self.records if row['role'] == 'output']
        if not names or len(outputs) != len(names) or {row['name'] for row in outputs} != set(names):
            raise ValueError('Original output evidence is incomplete')
        # A failed manifest write must never permit remote original cleanup.
        manifest = (self.path / 'manifest.json').read_bytes()
        if hashlib.sha256(manifest).hexdigest() != self.manifest_sha256:
            raise ValueError('Original artifact manifest changed')
        if json.loads(manifest)['records'] != self.records:
            raise ValueError('Original output identity was not persisted')
        self.outputs_complete = True

    def _write_manifest(self):
        encoded = (json.dumps({'scope': 'owned_synthetic_edit_original_bytes',
                              'records': self.records, 'total_bytes': self.total},
                             ensure_ascii=False, indent=2) + '\n').encode()
        staging = self.path / 'manifest.pending'
        with os.fdopen(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, self.path / 'manifest.json')
        self.manifest_sha256 = hashlib.sha256(encoded).hexdigest()

    def summary(self):
        return {'path': str(self.path), 'files': len(self.records), 'bytes': self.total,
                'manifest_sha256': self.manifest_sha256, 'outputs_complete': self.outputs_complete}


def needs_original_artifact_recovery(jobs, archive):
    return (not archive.outputs_complete and
            any(row['kind'] == 'agent_edit' and row['status'] == 'completed' for row in jobs))
