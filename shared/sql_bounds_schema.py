"""Required indexes for bounded expiry probes and exact progress lookup."""
from . import db

PROGRESS_EXPRESSION="IF(kind='job.progress',UNHEX(SHA2(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.item_id')),256)),NULL)"
INDEXES={
    'material_search_index_builds':{
        'idx_material_build_retired':('state','is_deleted','retired_at','id'),
    },
    'material_field_values':{
        'idx_material_field_active':('item_id','is_deleted','id'),
    },
    'material_process_cache_status':{
        'idx_material_process_active':('node','is_deleted','id'),
    },
    'material_search_documents':{
        'idx_material_search_active_page':('is_deleted','id'),
    },
    'sse_connections':{
        'ix_sse_active_scope':('namespace','is_deleted','quota_shard','expires_at','pk_id'),
        'ix_sse_active_owner':('namespace','is_deleted','owner_id','expires_at','pk_id'),
        'ix_sse_active_conversation':('namespace','is_deleted','conversation_id','expires_at','pk_id'),
    },
    'conversation_events':{
        'ix_event_progress_item':('conversation_id','ref_type','ref_id','is_deleted','kind','progress_item_hash','seq'),
    },
}


def verify(cur):
    from .v4_schema import normalized_expression
    for table,required in INDEXES.items():
        cur.execute('SHOW INDEX FROM '+table)
        indexes={}
        for row in cur.fetchall():indexes.setdefault(row['Key_name'],[]).append((row['Seq_in_index'],row['Column_name']))
        for name,columns in required.items():
            if tuple(column for _,column in sorted(indexes.get(name,[])))!=columns:
                raise RuntimeError('Bounded SQL migration required: '+table+'.'+name)
    cur.execute("SELECT GENERATION_EXPRESSION,COLUMN_TYPE,EXTRA FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
                "AND TABLE_NAME='conversation_events' AND COLUMN_NAME='progress_item_hash'")
    row=cur.fetchone()
    if not row or row['COLUMN_TYPE']!='binary(32)' or 'STORED GENERATED' not in row['EXTRA'] or normalized_expression(row['GENERATION_EXPRESSION'])!=normalized_expression(PROGRESS_EXPRESSION):
        raise RuntimeError('Bounded SQL progress projection migration required')


def require_ready():
    with db.tx() as cur:verify(cur)
