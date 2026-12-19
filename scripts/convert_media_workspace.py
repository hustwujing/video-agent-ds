"""Offline conversion of provably unstarted research jobs; never guess running inputs."""
from hashlib import sha256

from shared import db, maintenance, media_workspace


PAGE_SIZE = 4


def pages():
    after = 0
    while True:
        with db.tx() as cur:
            # Offline scan only. Runtime admission uses conversation/status.
            cur.execute("SELECT pk_id,id,conversation_id,kind,payload,draft_workspace,status,phase,started_at,lease "
                        "FROM media_jobs WHERE pk_id>%s AND is_deleted=0 AND status IN ('queued','running') "
                        "AND kind IN ('reference_analyze','reference_discover','image_search') "
                        'ORDER BY pk_id LIMIT %s', (after, PAGE_SIZE))
            rows = cur.fetchall()
            pending = [row for row in rows if '_workspace' not in (db.decode(row['payload']) or {})]
            attempts = []
            if pending:
                ids = [row['id'] for row in pending]
                # We only need to establish absence. A single original call
                # rejects the whole maintenance operation, regardless of state.
                cur.execute('SELECT job_id FROM discovery_model_attempts WHERE job_id IN ('
                            + ','.join(['%s'] * len(ids)) + ') LIMIT 1', ids)
                attempts = cur.fetchall()
        if attempts:
            raise RuntimeError('Original research model evidence exists; keep writers stopped and reconcile original jobs')
        if not rows:return
        for row in rows:
            payload = db.decode(row['payload']) or {}
            if row['kind'] == 'reference_analyze' and '_analysis' not in payload:
                raise RuntimeError('Legacy reference analysis must drain before migration; never guess frozen source or model')
            if '_workspace' in payload:
                media_workspace.original(payload['_workspace'], row['id'], row['conversation_id'])
            elif (row['status'] != 'queued' or row['phase'] != 'queued'
                  or row['started_at'] is not None or row['lease'] is not None):
                raise RuntimeError('Started legacy research job has no proven base; drain original jobs before migration')
            else:
                media_workspace.capture(row['id'], row['conversation_id'], db.decode(row['draft_workspace']) or {})
        yield rows
        after = rows[-1]['pk_id']


def preflight():
    maintenance.require_offline()
    for _ in pages():pass


def convert():
    maintenance.require_offline()
    # Validate every page before modifying any payload; writes remain stopped.
    preflight()
    converted, digest = 0, sha256()
    for rows in pages():
        pending = [row for row in rows if '_workspace' not in (db.decode(row['payload']) or {})]
        if not pending:continue
        updates, originals = [], {}
        for row in pending:
            payload = db.decode(row['payload']) or {}
            originals[row['id']] = db.fingerprint(payload)
            payload['_workspace'] = media_workspace.capture(row['id'], row['conversation_id'],
                                                            db.decode(row['draft_workspace']) or {})
            updates.append((db.encode(payload), row['id'], row['payload']))
        with db.tx() as cur:
            cur.executemany("UPDATE media_jobs SET payload=%s,mtime=mtime WHERE id=%s AND payload=CAST(%s AS JSON) "
                            "AND status='queued' AND phase='queued' AND started_at IS NULL AND lease IS NULL AND is_deleted=0", updates)
            if cur.rowcount != len(updates):raise RuntimeError('Original queued media job changed during maintenance')
            ids = list(originals)
            cur.execute('SELECT id,conversation_id,payload FROM media_jobs WHERE id IN ('
                        + ','.join(['%s'] * len(ids)) + ') ORDER BY pk_id', ids)
            verified = cur.fetchall()
            if len(verified) != len(ids):raise RuntimeError('Converted media identity missing')
            for row in verified:
                payload = db.decode(row['payload'])
                media_workspace.original(payload.pop('_workspace'), row['id'], row['conversation_id'])
                fingerprint = db.fingerprint(payload)
                if fingerprint != originals[row['id']]:raise RuntimeError('Original media parameters changed')
                digest.update((row['id'] + fingerprint).encode())
        converted += len(updates)
    return {'converted': converted, 'original_payload_digest': digest.hexdigest()}
