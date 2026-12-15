"""Require explicit source-bound SQL review and hash-verified evidence artifacts."""
import hashlib
import json
from pathlib import Path

from scripts.build_final_sql_review import build

ROOT=Path(__file__).resolve().parents[1]
REQUIRED=('reviewer','expected_index','worst_case_rows','concurrency_and_locks',
          'distributed_contract','business_and_soft_delete','review_conclusion')


def validate(root,reviews,summary):
    current,actual=build(root,reviews)
    if len({row['key'] for row in reviews})!=len(reviews):raise ValueError('Duplicate SQL reviews')
    if {row['key'] for row in current}!={row['key'] for row in reviews}:raise ValueError('SQL inventory changed')
    for row in current:
        ident=row['file']+':'+str(row['line'])
        if row['review_status']!='reviewed':raise ValueError('Pending or stale SQL review: '+ident)
        if not all(isinstance(row.get(field),str) and row[field].strip() for field in REQUIRED):
            raise ValueError('Incomplete explicit SQL review: '+ident)
        if row.get('plan_status') not in {'verified','not_applicable'}:raise ValueError('Unverified SQL plan: '+ident)
        if row.get('plan_status')=='not_applicable' and not row.get('exception'):
            raise ValueError('Missing scoped SQL exception: '+ident)
        if any(finding.get('status')!='resolved' or not finding.get('resolution') for finding in row.get('findings',[])):
            raise ValueError('Unresolved SQL finding: '+ident)
        if not row.get('evidence_records'):raise ValueError('Missing SQL evidence: '+ident)
        for evidence in row['evidence_records']:
            relative=Path(evidence.get('path',''))
            path=(root/relative).resolve()
            if relative.is_absolute() or not path.is_relative_to(root.resolve()) or not path.is_file():
                raise ValueError('Invalid SQL evidence path: '+ident)
            if not evidence.get('kind') or not evidence.get('scope') or hashlib.sha256(path.read_bytes()).hexdigest()!=evidence.get('sha256'):
                raise ValueError('Missing, changed or unscoped SQL evidence: '+ident)
    if summary!=actual or actual['pending']:raise ValueError('SQL review summary is stale')
    return len(current)


def main():
    folder=ROOT/'deploy/db-audit'
    count=validate(ROOT,json.loads((folder/'FINAL_SQL_REVIEW.json').read_text()),
                   json.loads((folder/'FINAL_SQL_REVIEW_SUMMARY.json').read_text()))
    print('PASS:',count,'SQL/DDL reviews have current source and explicit verified evidence')


if __name__=='__main__':main()
