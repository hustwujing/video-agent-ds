"""Refresh SQL review coverage without inventing approvals or execution evidence."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

from scripts.inventory_sql import inventory


FORMAT = 2


def context_hash(context):
    return hashlib.sha256((context or {}).get('source', '').encode()).hexdigest()


def dependency_hash(root):
    digest = hashlib.sha256()
    for path in sorted((root/'shared').glob('*.sql')):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    digest.update((root/'shared/runtime_config.py').read_bytes())
    return digest.hexdigest()


def review(row, context, old, dependencies=''):
    """Carry only explicit evidence for unchanged source; everything else is pending."""
    current = {**row, 'review_format': FORMAT, 'function_sha256': context_hash(context),
               'dependency_sha256': dependencies}
    unchanged = old and old.get('review_format') == FORMAT and all(
        old.get(field) == current[field]
        for field in ('key', 'file_sha256', 'function_sha256', 'dependency_sha256'))
    if unchanged:
        return {**old, **current, 'review_status': old.get('review_status', 'pending')}
    return {**current, 'review_status': 'pending', 'reviewer': '', 'expected_index': '',
            'worst_case_rows': '', 'concurrency_and_locks': '', 'distributed_contract': '',
            'business_and_soft_delete': '', 'review_conclusion': '', 'evidence_records': [],
            'plan_status': 'pending', 'exception': None,
            'findings': old.get('findings', []) if old else [],
            'review_basis': 'source_or_dependencies_changed' if old else 'new_statement'}


def build(root, baseline=()):
    rows, contexts = inventory(root)
    previous = {row['key']: row for row in baseline}
    dependencies = dependency_hash(root)
    reviews = [review(row, contexts.get(row['file']+':'+row['function']),
                      previous.get(row['key']), dependencies) for row in rows]
    summary = {'review_format': FORMAT, 'statements': len(reviews),
               'files': len({row['file'] for row in reviews}), 'functions': len(contexts),
               'ddl': sum(row['call'] == 'schema' for row in reviews),
               'pending': sum(row['review_status'] != 'reviewed' for row in reviews)}
    return reviews, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--baseline', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    baseline = json.loads(args.baseline.read_text()) if args.baseline else []
    reviews, summary = build(root, baseline)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'FINAL_SQL_REVIEW.json').write_text(json.dumps(reviews, ensure_ascii=False, indent=2)+'\n')
    fields = sorted({field for row in reviews for field in row})
    with (args.output/'FINAL_SQL_REVIEW.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        for row in reviews:
            writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
                             for key, value in row.items()})
    (args.output/'FINAL_SQL_REVIEW_SUMMARY.json').write_text(json.dumps(summary, indent=2)+'\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
