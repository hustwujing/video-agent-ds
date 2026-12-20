"""Run isolated classes of the extended MySQL and local dependency checks."""
import os
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if not os.getenv('MYSQL_ROOT_PASSWORD'):raise RuntimeError('MYSQL_ROOT_PASSWORD is required')
if len(sys.argv) > 2 or (len(sys.argv) == 2 and not (sys.argv[1].isidentifier() and sys.argv[1].endswith('Cases'))):
    raise ValueError('Expected one expansion test class')
raise SystemExit(subprocess.call([sys.executable, str(ROOT / 'tests/check_real_machine_expansion.py'), *sys.argv[1:]],
                                 cwd=ROOT, env={**os.environ, 'PYTHONPATH': str(ROOT)}, timeout=600))
