"""Run exactly one controlled loopback Chromium credit case, preserving its output."""
import argparse
import os
import sys
import tempfile

from run_v6_browser_contracts import ROOT, OUTPUT_LIMIT, capture, static_server
from visibility_fault_catalog import CASES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', required=True, choices=[name for _, cls, name, _ in CASES if not cls])
    args = parser.parse_args()
    env = {key: os.environ[key] for key in ('PATH', 'NODE_PATH', 'CHROME_PATH', 'LANG') if key in os.environ}
    temporary_parent = ROOT.parent / '.data'
    temporary_parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='cv-', dir=temporary_parent) as temporary, static_server() as base:
        env.update(HOME=temporary, TMPDIR=temporary, TEST_BASE=base)
        result = capture(['node', str(ROOT / 'tests' / 'check_credit_client.cjs'), args.case],
                         env, timeout=90, output_limit=OUTPUT_LIMIT)
        sys.stdout.write(result['output'])
        sys.stdout.flush()
        if not result['output_complete'] or len(result['output'].encode()) != result['output_bytes']:
            raise RuntimeError('Incomplete Chromium process output')
        if result['returncode']:
            raise RuntimeError('Chromium credit case failed')


if __name__ == '__main__':
    main()
