"""Run independent credit work inside the real ingress burst on the same MySQL server."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

from scripts.run_real_machine_cases import run_unit


GROUPS = (
    ('check_credit_ledger', 'LedgerTests', ('test_hot_owner_release_turnover',)),
    ('check_credit_expiry', 'Expiry', ('test_large_queued_batch_one_transaction',
                                      'test_orphan_or_conflicting_delivery_does_not_starve_terminal_or_archived_jobs',
                                      'test_disconnect_before_and_after_commit')),
    ('check_credit_machine', 'CreditMachine', ('test_cancel_before_send', 'test_commit_reply_lost_at_caller')),
)


def run_credit_load(work, previous, start):
    manifest = Path(__file__).with_name('real_machine_cases.json')
    cases = {(row['suite_command'], row['selector']): row
             for row in json.loads(manifest.read_text())['cases']}
    env = {key: previous[key] for key in ('PATH', 'LANG', 'TMPDIR', 'XIAOBAI_DB_PORT',
                                        'MYSQL_ROOT_PASSWORD') if key in previous}
    env.update(PYTHONPATH=str(manifest.parents[1]), PYTHONDONTWRITEBYTECODE='1',
               XIAOBAI_DATA=str(work), XIAOBAI_REDIS_URL='')
    tasks = []
    for module, cls, names in GROUPS:
        command = 'tests/' + module + '.py'
        subset = [cases[command, name] for name in names]
        tasks.append(dict(command=command, args=[*(cls + '.' + name for name in names), '-v'],
                          execution_class='parallel', cases=subset, case_ids=[c['id'] for c in subset]))
    time.sleep(max(0, start + 0.4 - time.time()))
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        jobs = [pool.submit(run_unit, unit['command'], unit, env, timeout=45, output_limit=1048576,
                            evidence_root=work/'ledger-evidence') for unit in tasks]
        return [job.result(timeout=55)[1] for job in jobs]


def verify_overlap(results, first, last):
    """The entire child run must fit inside observed ingress, including setup and teardown."""
    rows = []
    for result in results:
        if (not result['release_ready'] or len(result['selector_outcomes']) != len(result['case_ids'])
                or not all(result['selector_outcomes'].values())
                or not first <= result['started_epoch'] < result['finished_epoch'] <= last):
            raise AssertionError('Credit work failed, evidence incomplete or outside measured ingress window')
        rows.append(dict(cases=result['case_ids'], start=result['started_epoch'] - first,
                         end=result['finished_epoch'] - first, evidence=result['evidence_directory']))
    if len(rows) != len(GROUPS):
        raise AssertionError('Missing concurrent credit workload')
    return rows
