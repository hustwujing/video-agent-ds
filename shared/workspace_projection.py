"""Browsable projection of the authoritative conversation workspace JSON."""

import hashlib
from . import db
from .runtime_config import value


def path_hash(path):return hashlib.sha256(path.encode()).hexdigest()


def replace(cur,conversation_id,manifest):
    manifest=manifest or {}
    if len(manifest)>value('CONVERSATION_WORKSPACE_MAX_FILES'):
        raise ValueError('对话工作区文件数量超过配置上限')
    cur.execute('UPDATE conversation_workspace_files SET is_deleted=1,mtime=NOW(6) WHERE conversation_id=%s AND is_deleted=0',(conversation_id,))
    if manifest:
        cur.executemany('INSERT INTO conversation_workspace_files(conversation_id,path,path_hash,object_ref) VALUES(%s,%s,%s,%s) '
                        'ON DUPLICATE KEY UPDATE path=VALUES(path),object_ref=VALUES(object_ref),is_deleted=0,mtime=NOW(6)',
                        [(conversation_id,path,path_hash(path),db.encode(ref)) for path,ref in manifest.items()])
