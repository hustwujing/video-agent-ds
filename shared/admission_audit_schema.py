"""Schema contract for independent report-only queue audits."""
from .v4_schema import normalized_expression

EXPRESSION = "IF(category IN ('dialogue','generation','image_generation','editing','discovery'),category,'invalid')"
INDEX = ('audit_category','active_count','category','owner_id')
TABLES = {
    'admission_audit_control': {
        'id':'bigint','scope_key':'varchar(16)','category':'varchar(16)','lease_token':'char(32)',
        'lease_until':'datetime(6)','next_at':'datetime(6)','is_deleted':'tinyint(1)',
        'ctime':'datetime(6)','mtime':'datetime(6)',
    },
    'admission_audit_results': {
        'id':'bigint','category':'varchar(16)','status':'varchar(16)','next_at':'datetime(6)',
        'last_started_at':'datetime(6)','last_checked_at':'datetime(6)','last_success_at':'datetime(6)',
        'failure_count':'int','report':'json','is_deleted':'tinyint(1)',
        'ctime':'datetime(6)','mtime':'datetime(6)',
    },
}
KEYS = {
    'admission_audit_control': {'PRIMARY':(('id',),0),'uk_admission_audit_control':(('scope_key',),0)},
    'admission_audit_results': {'PRIMARY':(('id',),0),'uk_admission_audit_category':(('category',),0),
                              'idx_admission_audit_due':(('is_deleted','next_at','id'),1)},
}


def projection(cur, allow_missing=False):
    cur.execute("SELECT COLUMN_TYPE,EXTRA,GENERATION_EXPRESSION FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='queue_admission_usage' AND COLUMN_NAME='audit_category'")
    column=cur.fetchone()
    if column:
        if (column['COLUMN_TYPE']!='varchar(16)' or 'STORED GENERATED' not in column['EXTRA'] or
                normalized_expression(column['GENERATION_EXPRESSION'])!=normalized_expression(EXPRESSION)):
            raise RuntimeError('Admission audit generated category differs')
    elif not allow_missing:
        raise RuntimeError('Admission audit generated category migration required')
    cur.execute("SHOW INDEX FROM queue_admission_usage WHERE Key_name='idx_queue_admission_audit'")
    rows=cur.fetchall()
    if rows:
        if tuple(row['Column_name'] for row in sorted(rows,key=lambda row:row['Seq_in_index']))!=INDEX or any(row['Non_unique']!=1 for row in rows):
            raise RuntimeError('Admission audit index differs')
    elif not allow_missing:
        raise RuntimeError('Admission audit index migration required')
    return bool(column),bool(rows)


def verify(cur):
    projection(cur)
    for table, expected in TABLES.items():
        cur.execute('SELECT COLUMN_NAME,COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() '
                    'AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION LIMIT 32',(table,))
        if {row['COLUMN_NAME']:row['COLUMN_TYPE'] for row in cur.fetchall()}!=expected:
            raise RuntimeError('Admission audit table migration required: '+table)
        cur.execute('SHOW INDEX FROM '+table)
        found={}
        for row in cur.fetchall():
            found.setdefault(row['Key_name'],[]).append(row)
        for key,(columns,non_unique) in KEYS[table].items():
            rows=sorted(found.get(key,[]),key=lambda row:row['Seq_in_index'])
            if tuple(row['Column_name'] for row in rows)!=columns or any(row['Non_unique']!=non_unique for row in rows):
                raise RuntimeError('Admission audit schedule index differs: '+table+'.'+key)
    cur.execute("SELECT id FROM admission_audit_control WHERE scope_key='global' AND is_deleted=0")
    if not cur.fetchone():
        raise RuntimeError('Admission audit control missing or archived')
    cur.execute("SELECT category FROM admission_audit_results WHERE category IN ('dialogue','generation','image_generation','editing','discovery','invalid') AND is_deleted=0 LIMIT 7")
    if {row['category'] for row in cur.fetchall()}!={'dialogue','generation','image_generation','editing','discovery','invalid'}:
        raise RuntimeError('Admission audit categories missing or archived')
