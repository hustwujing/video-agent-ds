"""Explicitly retry one failed export handoff using its original object identity."""
import argparse
import re
from shared.material_export_delivery import retry


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job-key',required=True)
    args=parser.parse_args()
    if not re.fullmatch('[a-f0-9]{32}',args.job_key):parser.error('job-key must be a 32-character export ID')
    if not retry(args.job_key):raise SystemExit('No failed transfer matched; no state was changed')
    print('Original transfer scheduled; export content and download remain unchanged')


if __name__=='__main__':main()
