"""Exact user selections awaiting their first analysis, never an execution queue."""
import re

from . import db

REF = re.compile(r'[A-Za-z0-9:_-]{1,100}')
DISPLAY_LIMIT = 2


def withdraw(cur, cid, group_id):
    # A group has at most twelve references. History is outside this index range.
    cur.execute("UPDATE reference_analysis_dispatches FORCE INDEX(idx_reference_dispatch_group) "
        "SET state='withdrawn',mtime=NOW(6) WHERE conversation_id=%s AND group_id=%s "
        "AND state='pending' AND is_deleted=0",(cid,group_id))


def selected(cur, cid, group_id, gate_id, revision, refs):
    """Called only in the actual validated click transaction, after group selection."""
    from .research_selection import MAX_CANDIDATES
    refs=sorted(set(refs))
    if len(refs)>MAX_CANDIDATES or any(not isinstance(ref,str) or not REF.fullmatch(ref) for ref in refs):
        raise ValueError('Invalid confirmed reference identities')
    withdraw(cur,cid,group_id)
    if refs:
        cur.executemany('INSERT INTO reference_analysis_dispatches'
            '(conversation_id,ref_id,group_id,confirmation_gate_id,confirmation_revision,state) '
            "VALUES(%s,%s,%s,%s,%s,'pending') ON DUPLICATE KEY UPDATE "
            "group_id=IF(state='attempted',group_id,VALUES(group_id)),"
            "confirmation_gate_id=IF(state='attempted',confirmation_gate_id,VALUES(confirmation_gate_id)),"
            "confirmation_revision=IF(state='attempted',confirmation_revision,VALUES(confirmation_revision)),"
            "state=IF(state='attempted',state,'pending'),mtime=NOW(6)",
            [(cid,ref,group_id,gate_id,revision) for ref in refs])


def allows(cur, cid, ref_id):
    # Parent conversation lock serializes selection, withdrawal and acceptance.
    cur.execute('SELECT state,confirmation_gate_id,confirmation_revision FROM reference_analysis_dispatches '
        'WHERE conversation_id=%s AND ref_id=%s AND is_deleted=0 LIMIT 1',(cid,ref_id))
    row=cur.fetchone()
    return bool(row and row['state']=='pending' and row['confirmation_gate_id'] and row['confirmation_revision'])


def accepted(cur, cid, ref_id, job_id):
    """Same transaction as media admission; the first job survives every terminal."""
    if not isinstance(ref_id,str) or not REF.fullmatch(ref_id):
        raise ValueError('Invalid accepted reference identity')
    cur.execute('INSERT INTO reference_analysis_dispatches(conversation_id,ref_id,state,first_job_id) '
        "VALUES(%s,%s,'attempted',%s) ON DUPLICATE KEY UPDATE "
        "mtime=IF(state='attempted',mtime,NOW(6)),"
        "first_job_id=COALESCE(first_job_id,VALUES(first_job_id)),state='attempted'",
        (cid,ref_id,job_id))


def pending(cur, cid):
    cur.execute('SELECT ref_id FROM reference_analysis_dispatches FORCE INDEX(idx_reference_dispatch_pending) '
        "WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT %s",
        (cid,DISPLAY_LIMIT+1))
    return list(cur.fetchall())
