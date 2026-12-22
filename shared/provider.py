"""Bounded provider-attempt guards shared by the API and deletion worker."""
import hashlib


def request_key(job_id,kind,item_id,tier):
    return hashlib.sha256(f"xiaobai:{job_id}:{kind}:{item_id}:{tier}".encode()).hexdigest()


def unresolved_for_conversation(cur, conversation_id):
    # UI deletion does not settle an external request. Include legacy archived
    # attempts, and use a covering conversation/state index rather than scan
    # the conversation's terminal history. Terminal states never reopen here.
    probe = ("(SELECT pk_id FROM provider_attempts FORCE INDEX (ix_provider_conversation_state) "
             "WHERE conversation_id=%s AND state=%s LIMIT 1)")
    cur.execute(' UNION ALL '.join([probe]*3) + ' LIMIT 1',
                (conversation_id,'submitting',conversation_id,'accepted',conversation_id,'unknown'))
    return cur.fetchone() is not None
