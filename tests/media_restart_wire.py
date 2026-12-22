"""Bind paid restart receipts to original lines emitted by the real media child processes."""
from hashlib import sha256
from io import BytesIO
import json
import os

from media_restart_proof import check_replacement
from scripts.process_evidence_files import regular_open
from scripts.real_machine_acceptance import MAX_SCAN_BYTES


def restart_inventory(pool, intent):
    after = pool.snapshot()
    check_replacement(intent['before'], intent['after'])
    for key, snapshot in [('before', pool.before), ('after', after)]:
        if {int(r['MainPID']) for r in intent[key].values()} != {r['supervisor_pid'] for r in snapshot['supervisors']}:
            raise ValueError('Original media service inventory changed outside the restart')
    return dict(before=pool.before, after=after, complete=True)


def _wire_rows(directory, collector, source, jid, key):
    """Use the captured bytes, never reopen the mutable service log."""
    capture = collector.sources[source]
    snapshot = capture['raw_snapshot']
    if not capture['complete'] or not snapshot['complete']:
        raise ValueError('Incomplete media source')
    with os.fdopen(regular_open(directory / (source + '.raw.log')), 'rb') as stream:
        data = stream.read(MAX_SCAN_BYTES + 1)
    if len(data) > MAX_SCAN_BYTES or sha256(data).hexdigest() != snapshot['sha256']:
        raise ValueError('Media process snapshot changed')
    expected = [r for r in collector.observations
                if r['event'] in ('media.direct.observed', 'media.direct.finishing')
                and (r['identities'].get('job_id') == jid or r['identities'].get('request_key') == key)]
    rows = []
    for line, raw in enumerate(BytesIO(data), 1):
        if len(rows) == len(expected):
            break
        obs = expected[len(rows)]
        if line != obs['line']:
            continue
        if (obs['source_id'] != source or not raw.endswith(b'\n')
                or obs['sha256'] != sha256(raw).hexdigest() or obs['signals']):
            raise ValueError('Media observation has no clean original log line')
        rows.append(json.loads(raw))
    if len(rows) != len(expected) or len(rows) < 3:
        raise ValueError('Missing original media lifecycle')
    return rows, [r['sha256'] for r in expected]


def replacement_query(directory, collector, source, inventory, intent, *, cid, tid, jid, receipt, attempt_id):
    """A single GET suffices only when the replacement actually observed terminal success."""
    task, key = receipt['task_id'], receipt['request_key']
    original = intent['original']
    if (intent['job_id'] != jid or intent.get('pending_after_restart') is not True
            or original['state'] != 'accepted' or original['task_id'] != task or original['request_key'] != key
            or not task or not key or receipt['media_kind'] != 'video'
            or receipt['state'] != 'completed' or receipt['conversation_id'] != cid
            or type(attempt_id) is not int or attempt_id <= 0):
        raise ValueError('Original pending provider task changed')
    old, new = ({row['pid'] for row in inventory[phase]['supervisors']} for phase in ('before', 'after'))
    if (not inventory['complete'] or old & new or len(old) != len(intent['before'])
            or len(new) != len(intent['after'])):
        raise ValueError('Ambiguous worker replacement')
    rows, refs = _wire_rows(directory, collector, source, jid, key)
    task_hash = sha256(task.encode()).hexdigest()
    identity = dict(service='media-worker', conversation_id=cid, turn_id=tid, job_id=jid)
    wire = dict(event='media.direct.observed', route='ark-video', attempt=str(attempt_id),
                upstream_id_sha256=task_hash, request_key=key)
    replacement = []
    for index, row in enumerate(rows):
        pid = row.get('pid')
        if type(pid) is not int or any(row.get(k) != v for k, v in identity.items()):
            raise ValueError('Wrong original service, worker, job or turn')
        if index == len(rows) - 1:
            if (row['event'] != 'media.direct.finishing' or row['status'] != 'completed'
                    or row.get('committed') is not True or row.get('asset_count') != 1 or pid not in new):
                raise ValueError('Missing committed delivery from the replacement pool')
            break
        final_query = index == len(rows) - 2
        if (any(row.get(k) != v for k, v in wire.items())
                or row['operation'] != ('submit' if index == 0 else 'query')
                or row['state'] != ('completed' if final_query else 'accepted')):
            raise ValueError('Original request, upstream task or observed lifecycle changed')
        if index and pid in new:
            replacement.append(dict(pid=pid, observation_ref=refs[index]))
        elif pid not in old or replacement or final_query:
            raise ValueError('Terminal query must be performed by a replacement child')
    return dict(job_id=jid, attempt_id=attempt_id, upstream_id_sha256=task_hash, source_id=source,
                submit_pid=rows[0]['pid'], replacement_queries=replacement, observation_refs=refs)
