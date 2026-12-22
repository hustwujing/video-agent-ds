"""Exclusive real-machine restart check. Never retries a restart or a paid request."""
import re
import time

from scripts.observe_services import collect_services
from shared import db, process
from shared.runtime_config import value


def media_units():
    count = value('MEDIA_WORKER_COUNT')
    if not 1 <= count <= 64:
        raise ValueError('The bounded restart test requires 1 to 64 Media Workers')
    stem = 'updream-video-ds-media-worker'
    return [stem + ('' if i == 1 else '@' + str(i)) + '.service' for i in range(1, count + 1)]


def snapshot():
    units = media_units()
    result = process.run(['systemctl', 'list-units', 'updream-video-ds-media-worker*.service',
                          '--state=active,activating,deactivating', '--plain', '--no-legend', '--no-pager'],
                         timeout=10, output_limit=65536, on_stderr=lambda _: None)
    active = [line.split()[0] for line in result.stdout.decode().splitlines() if line.strip()]
    if result.returncode or sorted(active) != sorted(units):
        raise RuntimeError('Active Media Worker units differ from deployment configuration')
    rows = collect_services(units)
    if len(rows) != len(units) or any(row['ActiveState'] != 'active' or row['SubState'] != 'running'
            or int(row['MainPID']) <= 0 or not re.fullmatch('[a-f0-9]{32}', row.get('InvocationID',''))
            for row in rows):
        raise RuntimeError('Missing running Media Worker identity')
    return {row['Id']:{key:row[key] for key in ('MainPID','InvocationID','NRestarts')} for row in rows}


def check_replacement(before, after):
    if not before or before.keys() != after.keys():
        raise RuntimeError('Media Worker deployment changed during restart')
    for name, old in before.items():
        current = after[name]
        if old['InvocationID'] == current['InvocationID'] or old['MainPID'] == current['MainPID']:
            raise RuntimeError(f'Incomplete restart for {name}: activation or main process unchanged')
        # An explicit systemctl restart resets the previous activation's automatic
        # restart count. A nonzero new count is suspect even if both counts match.
        previous = old.get('NRestarts')
        if not isinstance(previous, str) or not re.fullmatch(r'[0-9]{1,10}', previous):
            raise RuntimeError(f'Invalid automatic restart baseline for {name}')
        if current.get('NRestarts') != '0':
            raise RuntimeError(f'Unexpected automatic restart or missing counter for {name}')


def active_job(cid, jid, *, provider=False):
    """Read an overflow sentinel on the status index, then the original job and request only."""
    with db.tx() as cur:
        cur.execute("SELECT id FROM media_jobs FORCE INDEX(ix_media_claim) "
                    "WHERE status IN ('queued','running') LIMIT 2")
        if [row['id'] for row in cur.fetchall()] != [jid]:
            raise RuntimeError('Exclusive restart window unavailable or original job already finished')
        cur.execute('SELECT status,phase,lease IS NULL AS released,sandbox_id FROM media_jobs '
                    'WHERE id=%s AND conversation_id=%s AND is_deleted=0 AND cancel_requested IS NULL LIMIT 1', (jid,cid))
        job = cur.fetchone()
        if provider and job and job['status'] == 'queued':
            return None
        if not job or job['status'] != 'running':
            raise RuntimeError('Original media job is not running')
        if not provider:
            if not job['sandbox_id']:
                raise RuntimeError('Original sandbox is not running')
            return {'sandbox_id':job['sandbox_id']}
        cur.execute('SELECT request_key,task_id,state FROM provider_attempts FORCE INDEX(uk_provider_request) '
                    'WHERE job_id=%s AND conversation_id=%s AND is_deleted=0 LIMIT 2', (jid,cid))
        rows = cur.fetchall()
        if len(rows) > 1 or (rows and rows[0]['state'] not in ('accepted','submitting')):
            raise RuntimeError('Expected exactly one still-pending original provider task')
        if (not rows or rows[0]['state'] != 'accepted' or not rows[0]['task_id']
                or job['phase'] != 'await_provider' or not job['released']):
            return None
        return dict(rows[0])


def record_intent(jid, journal, save, *, before=None, accepted=None):
    if journal.get('restart_intent'):
        raise RuntimeError('Original restart outcome unknown; do not repeat it')
    intent = {'job_id':jid, 'services':list(before) if before else media_units(),
              'before':before, 'original':accepted}
    journal['restart_intent'] = intent
    save()
    return intent


def restart_once(cid, jid, journal, save, *, sandbox_id=None, timeout=180):
    if journal.get('restart_intent'):
        raise RuntimeError('Original restart outcome unknown; do not repeat it')
    before = snapshot()
    deadline = time.monotonic() + timeout
    for _ in range(180):
        if time.monotonic() >= deadline:
            raise TimeoutError('No original pending restart window')
        accepted = active_job(cid, jid, provider=sandbox_id is None)
        if accepted:
            break
        time.sleep(1)
    else:
        raise TimeoutError('No original pending restart window')
    if sandbox_id is not None and accepted['sandbox_id'] != sandbox_id:
        raise RuntimeError('Original sandbox identity changed')
    intent = record_intent(jid, journal, save, before=before, accepted=accepted)
    if active_job(cid, jid, provider=sandbox_id is None) != accepted:
        raise RuntimeError('Original job left the verified recovery window')
    result = process.run(['systemctl','restart',*before], timeout=60, output_limit=65536, on_stderr=lambda _: None)
    if result.returncode:
        raise RuntimeError('Restart not confirmed; do not repeat it')
    intent['after'] = snapshot()
    save()
    check_replacement(before, intent['after'])
    if sandbox_id is None:
        # Seeing the exact same accepted task after all old processes exited
        # rules out a job which happened to finish just before the restart.
        if active_job(cid, jid, provider=True) != accepted:
            raise RuntimeError('Post-restart pending receipt not observed; reconcile original without replay')
        intent['pending_after_restart'] = True
        save()
    return accepted
