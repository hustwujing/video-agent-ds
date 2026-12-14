"""Fail service startup if priority producers/consumers see an incomplete schema."""
from . import db

REQUIRED = {
    'accounts': {'message_priority', 'priority_version'},
    'turns': {'queue_class', 'priority_reason'},
    'director_owner_queue': {'priority_ready_count', 'priority_eligible', 'normal_eligible'},
    'director_conversation_queue': {'is_priority'},
}

INDEXES = {
    'accounts': {'idx_account_priority_refresh': ('message_priority', 'is_deleted', 'pk_id')},
    'turns': {'ix_turn_priority': ('conversation_id', 'is_deleted', 'queue_class', 'status', 'sequence_id'),
              'ix_turn_inbox': ('conversation_id', 'source', 'status', 'is_deleted', 'sequence_id')},
    'director_conversation_queue': {'idx_director_priority_head': ('owner_id', 'state', 'is_deleted', 'is_priority', 'head_sequence_id', 'id')},
    'director_owner_queue': {'idx_director_priority_owner': ('priority_eligible', 'is_deleted', 'last_started', 'id'),
                             'idx_director_normal_owner': ('normal_eligible', 'is_deleted', 'last_started', 'id')},
}


def require_ready():
    with db.tx() as cur:
        for table, expected in REQUIRED.items():
            cur.execute('SHOW COLUMNS FROM `'+table+'`')
            present = {row['Field'] for row in cur.fetchall()}
            if not expected <= present:
                raise RuntimeError('Priority schema migration required for '+table)

            cur.execute('SHOW INDEX FROM `'+table+'`')
            found = {}
            for row in cur.fetchall():
                found.setdefault(row['Key_name'], []).append((row['Seq_in_index'], row['Column_name']))
            for name, expected in INDEXES[table].items():
                if tuple(column for _, column in sorted(found.get(name, []))) != expected:
                    raise RuntimeError('Priority index migration required for '+table+'.'+name)
    from .v4_schema import require_ready as require_v4_ready
    require_v4_ready()
