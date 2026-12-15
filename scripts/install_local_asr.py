#!/usr/bin/env python3
"""Install a hash-locked offline ASR runtime/model into an explicitly selected data root.

No service reload and no database access. Existing model/runtime mismatches fail closed.
Wheelhouse and model source must already be downloaded; runtime never uses the network.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv

ROOT = Path(__file__).resolve().parents[1]


def verify_model(directory, manifest):
    for name, expected in manifest['files'].items():
        path = directory/name
        if path.is_symlink() or not path.is_file() or path.stat().st_size != expected['bytes']:
            raise ValueError(f'Model file missing/size mismatch: {name}')
        digest=hashlib.sha256()
        with path.open('rb') as source:
            for block in iter(lambda:source.read(1024*1024),b''):digest.update(block)
        if digest.hexdigest()!=expected['sha256']:
            raise ValueError(f'Model SHA256 mismatch: {name}')


def install(data_root, wheels, model_source):
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError('ASR wheel lock requires system Python 3.12')
    manifest=json.loads((ROOT/'deploy/asr-model.lock.json').read_text())
    verify_model(model_source,manifest)
    interpreter=data_root/'bin/asr/bin/python'
    if not interpreter.exists():
        interpreter.parent.parent.mkdir(parents=True,exist_ok=True)
        venv.EnvBuilder(with_pip=True).create(interpreter.parent.parent)
    subprocess.run([str(interpreter),'-c','import sys; assert sys.version_info[:2] == (3, 12)'],
                   check=True,timeout=10)
    subprocess.run([str(interpreter),'-m','pip','install','--no-index','--find-links',str(wheels),
                    '--require-hashes','--force-reinstall','--only-binary=:all:','-r',str(ROOT/'deploy/asr-runtime.requirements.txt')],
                   check=True,timeout=180)
    subprocess.run([str(interpreter),'-m','pip','check'],check=True,timeout=30)
    subprocess.run([str(interpreter),'-c','import faster_whisper; assert faster_whisper.__version__ == "1.2.1"'],
                   check=True,timeout=30)
    target=data_root/'models/asr-whisper-large-v3-turbo'
    if target.is_symlink():raise ValueError('Model directory cannot be a symlink')
    if target.exists():verify_model(target,manifest)
    else:
        target.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.asr-install-',dir=target.parent) as temporary:
            candidate=Path(temporary)/'model';candidate.mkdir()
            for name in manifest['files']:
                shutil.copyfile(model_source/name,candidate/name)
            verify_model(candidate,manifest)
            os.rename(candidate,target)
    receipt={'model':manifest,'requirements_sha256':hashlib.sha256((ROOT/'deploy/asr-runtime.requirements.txt').read_bytes()).hexdigest()}
    (data_root/'bin/asr/install-receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
    print(json.dumps({'installed':True,'model_revision':manifest['revision'],'files_verified':len(manifest['files'])}))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root',type=Path,required=True)
    parser.add_argument('--wheelhouse',type=Path,required=True)
    parser.add_argument('--model-source',type=Path,required=True)
    args=parser.parse_args()
    install(args.data_root.resolve(),args.wheelhouse.resolve(strict=True),args.model_source.resolve(strict=True))


if __name__=='__main__':main()
