"""Fail when any current SQL/DDL lacks a review tied to the frozen source hash."""
import json
from pathlib import Path
import re

from scripts.inventory_sql import inventory


ROOT=Path(__file__).resolve().parents[1]
SOFT_DELETE_TABLES=(
    'accounts','conversations','turns','conversation_events','approvals','media_jobs','assets','asset_uploads',
    'tool_receipts','login_sessions','provider_attempts','edit_runtime_profiles','sandbox_agent_jobs',
    'sandbox_agent_updates','media_admission','owner_dispatch','sse_connections',
)
SOFT_DELETE_EXCEPTIONS={
    ('shared/provider.py','unresolved_for_conversation'): 'external requests remain unresolved after UI archival',
    ('shared/provider.py','remember'): 'late acceptance enriches the original request, including archived receipts; never restores business rows',
    ('shared/provider.py','submit_and_wait'): 'external inflight and request-rate budgets include archived durable requests',
    ('shared/admission.py','check'): 'external inflight admission includes archived durable requests',
    ('api/main.py','logout'): 'bounded login-session hard delete',
    ('api/main.py','conversations'): 'dynamic condition contains c.is_deleted=0',
    ('api/main.py','complete_asset_upload'): 'consumed upload-ticket hard delete',
    ('api/studio.py','list_files'): 'both dynamic asset/workspace conditions include is_deleted=0',
    ('shared/accounts.py','cleanup_sessions'): 'bounded expired-session hard delete',
    ('shared/sse_limit.py','Limiter.reap'): 'bounded expired-SSE reservation hard delete',
    ('shared/sse_limit.py','Reservation.close'): 'explicit SSE reservation release',
}


def main():
    current,_=inventory(ROOT);reviewed=json.loads((ROOT/'deploy/db-audit/FINAL_SQL_REVIEW.json').read_text())
    by_key={row['key']:row for row in reviewed};required={'expected_index','worst_case_rows','concurrency_and_locks','distributed_contract',
        'authority_and_projection','pagination_and_memory','leases_and_retries','external_side_effects','business_and_soft_delete',
        'review_conclusion','remediation','evidence','remaining_inference'}
    assert len(current)==len(reviewed),(len(current),len(reviewed))
    for row in current:
        review=by_key.get(row['key']);assert review,row['id']
        assert review['review_status']=='reviewed' and review['file_sha256']==row['file_sha256'],row['id']
        assert required<=set(review) and all(review[field] for field in required),row['id']
        assert review.get('findings')==[] and review.get('plan_status') in {'reviewed','not_applicable'},row['id']
        expression=str(row['query_expression'])
        touches=any(re.search(r'\b'+table+r'\b',expression,re.I) for table in SOFT_DELETE_TABLES)
        online=not row['file'].startswith('scripts/migrate_') and row['call']!='schema'
        reads_or_mutates=bool(re.search(r'["\'](?:SELECT|UPDATE|DELETE)\b',expression,re.I))
        if online and touches and reads_or_mutates and 'is_deleted' not in expression:
            assert (row['file'],row['function']) in SOFT_DELETE_EXCEPTIONS,(row['id'],row['file'],row['function'])
    summary=json.loads((ROOT/'deploy/db-audit/FINAL_SQL_REVIEW_SUMMARY.json').read_text())
    assert summary['pending']==0 and summary['statements']==len(current)
    print('PASS:',len(current),'SQL/DDL units have current hashes, surrounding-logic review and no pending records')


if __name__=='__main__':main()
