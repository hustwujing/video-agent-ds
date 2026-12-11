"""Synchronize tracked application code without touching node-local runtime state."""

import argparse
import hashlib
from pathlib import Path
import subprocess


ROOT=Path(__file__).resolve().parents[1]
DEFAULT_TARGET=Path('/data3/wujing02/updream-video-agent-ds')
PROTECTED=('.git','.data','.venv','.w')


def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        while chunk:=stream.read(1024*1024):value.update(chunk)
    return value.hexdigest()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--target',type=Path,default=DEFAULT_TARGET);parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    source=ROOT.resolve();target=args.target.resolve()
    if source==target or not (ROOT/'.git').exists():raise RuntimeError('source must be the independent Git worktree')
    if not (target/'.data').is_dir() or not (target/'.venv/bin/python').is_file():raise RuntimeError('target runtime state is missing')
    watched=[target/'.venv/bin/python',*[target/'.data'/name for name in ('runtime.env','mysql.env','storage.env')]]
    before={str(path):(path.stat().st_ino,digest(path)) for path in watched if path.is_file()}
    command=['rsync','-a','--delete',*[f'--exclude=/{name}' for name in PROTECTED]]
    if args.dry_run:command.append('--dry-run')
    command.extend([str(ROOT)+'/',str(target)+'/'])
    subprocess.run(command,check=True)
    after={str(path):(path.stat().st_ino,digest(path)) for path in watched if path.is_file()}
    if before!=after:raise RuntimeError('deployment synchronization changed protected runtime/config files')
    print('deployment code synchronized; protected runtime state unchanged')


if __name__=='__main__':main()
