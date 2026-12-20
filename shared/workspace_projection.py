"""Browsable projection of the authoritative conversation workspace JSON."""

import hashlib
from . import db
from .runtime_config import value


def path_hash(path):return hashlib.sha256(path.encode()).hexdigest()


def apply_changes(cur, conversation_id, changes):
    """Publish only a previously validated, bounded research write set."""
    if len(changes) > value('MEDIA_WORKSPACE_WRITE_LIMIT'):
        raise ValueError('工作区写入集合超过配置上限')
    removed = [path_hash(path) for path, ref in changes.items() if ref is None]
    if removed:
        cur.execute('UPDATE conversation_workspace_files SET is_deleted=1,mtime=NOW(6) '
                    'WHERE conversation_id=%s AND path_hash IN (' + ','.join(['%s'] * len(removed))
                    + ') AND is_deleted=0', (conversation_id, *removed))
    rows = [(conversation_id, path, path_hash(path), db.encode(ref))
            for path, ref in changes.items() if ref is not None]
    if rows:
        cur.executemany('INSERT INTO conversation_workspace_files(conversation_id,path,path_hash,object_ref) '
                        'VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE path=VALUES(path),'
                        'object_ref=VALUES(object_ref),is_deleted=0,mtime=NOW(6)', rows)


def replace(cur,conversation_id,manifest):
    manifest=manifest or {}
    if len(manifest)>value('CONVERSATION_WORKSPACE_MAX_FILES'):
        raise ValueError('对话工作区文件数量超过配置上限')
    # Caller serializes on the conversation. Keep the existing id for a
    # resurrected path, and never touch mtime of an unchanged projection.
    pending = dict(manifest)
    page = min(500, value('MEDIA_WORKSPACE_WRITE_LIMIT'))
    after = 0
    while True:
        cur.execute('SELECT id,path,object_ref FROM conversation_workspace_files '
                    'FORCE INDEX(ix_archive_conversation_workspace_files) WHERE conversation_id=%s '
                    'AND is_deleted=0 AND id>%s ORDER BY id LIMIT %s', (conversation_id,after,page))
        rows = cur.fetchall()
        changes = {}
        for row in rows:
            path = row['path']
            if path not in pending:
                changes[path] = None
            else:
                ref = pending.pop(path)
                if db.decode(row['object_ref']) != ref:
                    changes[path] = ref
        if changes:
            apply_changes(cur, conversation_id, changes)
        if len(rows) < page:
            break
        after = rows[-1]['id']
    while pending:
        apply_changes(cur, conversation_id, dict(pending.popitem() for _ in range(min(page,len(pending)))))
