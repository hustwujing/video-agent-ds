"""Run the 51 added Python real-machine cases in one owned database suite."""
import os
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if not os.getenv('MYSQL_ROOT_PASSWORD'):raise RuntimeError('MYSQL_ROOT_PASSWORD is required')
raise SystemExit(subprocess.call([sys.executable,str(ROOT/'tests/check_real_machine_expansion.py')],cwd=ROOT,env={**os.environ,'PYTHONPATH':str(ROOT)}))
