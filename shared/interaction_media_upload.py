"""Trusted bounded card-object upload child; never accepts model commands."""
import ctypes
import json
import os
from pathlib import Path
import resource
import signal
import sys


def main():
    if len(sys.argv) != 2 or len(sys.argv[1]) > 16384:
        raise ValueError('Invalid upload request')
    request = json.loads(sys.argv[1])
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError('Parent fence unavailable')
    if os.getppid() != request['parent_pid']:
        raise RuntimeError('Parent exited before upload')
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024**2, 64 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    failure = {'reason': 'storage_write_failed'}
    try:
        from boto3.s3.transfer import TransferConfig
        from shared import objects
        path = Path(request['path'])
        if not path.is_file():
            failure = {'reason': 'source_missing'}
            raise ValueError('Preview source missing')
        size = path.stat().st_size
        if size > request['byte_limit']:
            failure = {'reason': 'preview_size_limit', 'actual_bytes': size}
            raise ValueError('Preview size changed')
        objects.TRANSFER = TransferConfig(max_concurrency=1, max_io_queue=1,
                                         io_chunksize=objects.CHUNK, use_threads=False)
        store = objects.ObjectStore(request['profile'], retry_attempts=0)
        store.local = Path(request['local'])
        store.prefix = request['prefix']
        ref = store.put(path)
        if ref['size'] > request['byte_limit']:
            failure = {'reason': 'preview_size_limit', 'actual_bytes': ref['size']}
            raise ValueError('Preview size changed')
        response = {'ok': True, 'ref': ref}
    except Exception as error:
        from shared.error_diagnostics import boundary_error
        response = {'ok': False, 'error_type': type(error).__name__, 'boundary':boundary_error(error), **failure}
    print(json.dumps(response), flush=True)


if __name__ == '__main__':
    main()
