"""Loopback API process for disposable SQL tests with a temporary file fixture."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import uvicorn
from tests.distributed_lab import owned_files


def main():
    args = sys.argv[1:]
    if (not os.getenv('XIAOBAI_DB_NAME', '').startswith('xiaobai_claim_check_')
            or len(args) not in (6, 8) or args[:4] != ['api.main:app', '--host', '127.0.0.1', '--port']
            or not args[4].isdigit() or not 0 < int(args[4]) < 65536
            or args[5] != '--no-access-log' or args[6:] not in ([], ['--limit-concurrency','64'])):
        raise RuntimeError('Expected a loopback test API with an owned database')
    shared = os.getenv('XIAOBAI_TEST_OBJECT_ROOT')
    if shared:
        root = Path(shared)
        base = (Path(__file__).resolve().parents[1]/'.data').resolve(strict=True)
        if (root != root.resolve(strict=True) or not root.is_relative_to(base)
                or root in (base, base/'tmp') or root != Path(os.environ['XIAOBAI_DATA'])):
            raise RuntimeError('Expected an isolated shared test directory')
        with owned_files(root, api=True):
            uvicorn.main()
    else:
        with TemporaryDirectory(dir=Path(os.environ['XIAOBAI_DATA'])/'tmp') as work, owned_files(work, api=True):
            uvicorn.main()


if __name__ == '__main__':
    main()
