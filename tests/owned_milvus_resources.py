"""Bounded private identity journal for this fixture's exact Milvus objects.

No listing, prefix deletion, retry or global cleanup. Unknown/failed cleanup stays
an explicit error; a caller may independently inspect the original journal.
"""
import json
import os
from pathlib import Path
import re
import uuid
import time


class OwnedMilvusResources:
    def __init__(self, directory, collection, alias):
        if not re.fullmatch(r'xiaobai_case_[0-9a-f]{32}', collection):
            raise ValueError('Invalid exact fixture collection')
        if not re.fullmatch(r'xiaobai_case_alias_[0-9a-f]{32}', alias):
            raise ValueError('Invalid exact fixture alias')
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / (uuid.uuid4().hex + '.jsonl')
        self.collection, self.alias = collection, alias
        self.authorized = False
        self.alias_attempted = False
        self.count = 0
        self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:self.record('reserved')
        except BaseException:
            os.close(self.fd)
            raise

    def record(self, phase, **data):
        if self.count >= 32:
            raise RuntimeError('Owned Milvus journal record limit')
        row = {'collection': self.collection, 'alias': self.alias,
               'endpoint': 'http://127.0.0.1:19530', 'database': 'default',
               'sequence': self.count + 1, 'phase': phase, 'pid':os.getpid(), 'time_ns':time.time_ns(), **data}
        raw = (json.dumps(row, sort_keys=True) + '\n').encode()
        if len(raw) > 2048 or os.fstat(self.fd).st_size + len(raw) > 65536:
            raise RuntimeError('Owned Milvus journal byte limit')
        if os.write(self.fd, raw) != len(raw):
            raise RuntimeError('Owned Milvus journal short write')
        os.fsync(self.fd)
        self.count += 1

    def preflight(self, has_collection, describe_alias, is_absent):
        exists=has_collection(self.collection)
        if type(exists) is not bool:raise ValueError('Collection presence is not a boolean')
        if exists:
            raise AssertionError('Exact collection existed before fixture')
        try:
            describe_alias(self.alias)
        except Exception as error:
            if not is_absent(error, self.alias):
                raise
        else:
            raise AssertionError('Exact alias existed before fixture')
        self.record('create_intent')  # Durable before the external create.
        self.authorized = True

    def alias_intent(self):
        if not self.authorized:
            raise AssertionError('Alias mutation without owned create intent')
        self.record('alias_intent')
        self.alias_attempted = True

    def cleanup(self, has_collection, describe_alias, drop_alias, drop_collection, is_absent):
        if not self.authorized:
            self.record('not_authorized_no_cleanup')
            return
        errors = []
        if self.alias_attempted:
            try:
                try:
                    row = describe_alias(self.alias)
                except Exception as error:
                    if not is_absent(error, self.alias):
                        raise
                else:
                    if row.get('collection_name') != self.collection:
                        raise AssertionError('Owned alias no longer references original collection')
                    self.record('drop_alias_intent')
                    drop_alias(self.alias)
                    self.record('drop_alias_returned')
            except Exception as error:
                append_failure(errors,error,lambda:self.record('alias_cleanup_error',exception_class=type(error).__name__))
        try:
            exists=has_collection(self.collection)
            if type(exists) is not bool:raise ValueError('Collection presence is not a boolean')
            if exists:
                self.record('drop_collection_intent')
                drop_collection(self.collection)
                self.record('drop_collection_returned')
        except Exception as error:
            append_failure(errors,error,lambda:self.record('collection_cleanup_error',exception_class=type(error).__name__))
        if errors:
            raise BaseExceptionGroup('Exact owned Milvus cleanup failed', errors)

    def close(self):
        os.close(self.fd)


def cleanup_client():
    """Independent client, never reconstructed from restored environment/cache."""
    from pymilvus import MilvusClient
    return MilvusClient(uri='http://127.0.0.1:19530',db_name='default',timeout=5)


def append_failure(errors, error, record=None):
    """Preserve the operation error even if writing its failure receipt also fails."""
    errors.append(error)
    if record is not None:
        try:record()
        except BaseException as record_error:errors.append(record_error)


def audit_journals(directory):
    """Read only this suite's bounded original files; never cleanup by prefix."""
    directory = Path(directory)
    paths = []
    if directory.exists():
        for entry in directory.iterdir():
            paths.append(entry)
            if len(paths)>1:raise RuntimeError('Unexpected extra Milvus fixture journal')
    if len(paths) != 1:
        raise RuntimeError('Expected exactly one original Milvus fixture journal')
    path = paths[0]
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('Invalid original Milvus journal path')
    with path.open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise RuntimeError('Milvus journal byte limit')
    rows = [json.loads(line) for line in raw.splitlines()]
    if not 2 <= len(rows) <= 32 or rows[0]['phase'] != 'reserved':
        raise RuntimeError('Incomplete Milvus identity journal')
    identity = (rows[0]['collection'], rows[0]['alias'])
    for index, row in enumerate(rows, 1):
        if (row['collection'], row['alias']) != identity or row['sequence'] != index:
            raise RuntimeError('Milvus journal identity or sequence changed')
        if row['endpoint'] != 'http://127.0.0.1:19530' or row['database'] != 'default':
            raise RuntimeError('Milvus journal external identity changed')
    phases = [row['phase'] for row in rows]
    if 'create_intent' not in phases:
        if phases != ['reserved', 'not_authorized_no_cleanup']:
            raise RuntimeError('Milvus preflight closure incomplete')
        state = 'no_mutation_authorized'
    else:
        if phases[-1] != 'absence_verified' or any('error' in phase or phase == 'absence_unverified' for phase in phases):
            raise RuntimeError('Milvus resource closure unverified')
        if rows[-1].get('collection_exists') is not False or rows[-1].get('alias_absent_code') != 1600:
            raise RuntimeError('Milvus absence receipt invalid')
        state = 'exact_original_objects_absent'
    import hashlib
    return {'path':str(path),'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw),
            'collection':identity[0],'alias':identity[1],'state':state,'records':len(rows)}
