"""Report referenced and potentially reclaimable content-addressed objects."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from shared.settings import DATA

from shared import db
from shared.objects import ObjectStore
from shared.storage_budget import require_data_path


def reference_keys(value):
    """Keep full object keys and storage namespaces; always visit nested refs."""
    refs=set()
    def visit(item):
        if isinstance(item,dict):
            if isinstance(item.get('sha256'),str) or isinstance(item.get('object_id'),str):
                try:refs.add(('bos' if item.get('storage')=='bos' else 'default',ObjectStore.key(item)))
                except (KeyError,TypeError,ValueError):pass
            for nested in item.values():visit(nested)
        elif isinstance(item,list):
            for nested in item:visit(nested)
    visit(value)
    return refs


class ReferenceInventory:
    """Disk-backed membership and checkpoint state; never a deletion authority."""
    def __init__(self, database=None):
        require_data_path(database if database is not None else DATA/'tmp')
        if database is None:(DATA/'tmp').mkdir(parents=True,exist_ok=True)
        self.temporary=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='storage-audit-') if database is None else None
        self.path=Path(database) if database else Path(self.temporary.name)/'inventory.sqlite'
        self.connection=sqlite3.connect(self.path,timeout=5)
        self.connection.executescript('CREATE TABLE IF NOT EXISTS refs(namespace TEXT NOT NULL,object_key TEXT NOT NULL,PRIMARY KEY(namespace,object_key));'
                                      'CREATE TABLE IF NOT EXISTS seen(namespace TEXT NOT NULL,object_key TEXT NOT NULL,PRIMARY KEY(namespace,object_key));'
                                      'CREATE TABLE IF NOT EXISTS checkpoints(table_name TEXT PRIMARY KEY,after_id INTEGER NOT NULL,upper_id INTEGER NOT NULL);'
                                      'CREATE TABLE IF NOT EXISTS prefixes(namespace TEXT NOT NULL,prefix TEXT NOT NULL,PRIMARY KEY(namespace,prefix));')
    def __contains__(self,identity):
        return self.connection.execute('SELECT 1 FROM refs WHERE namespace=? AND object_key=?',identity).fetchone() is not None
    def __iter__(self):
        # SQLite cursor streams disk rows; no Python set proportional to history.
        yield from self.connection.execute('SELECT namespace,object_key FROM refs ORDER BY namespace,object_key')
    def close(self):
        connection=getattr(self,'connection',None)
        if connection is not None:connection.close();self.connection=None
        if self.temporary:self.temporary.cleanup();self.temporary=None
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
    def __del__(self):
        if getattr(self,'temporary',None):self.close()


REFERENCE_TABLES=(
    ('conversations','pk_id','checkpoint,workspace'),('assets','pk_id','object_ref'),
    ('media_jobs','pk_id','draft_workspace,payload,result'),('turns','sequence_id','payload'),
    ('conversation_events','pk_id','payload'),('tool_receipts','pk_id','result'),
    ('provider_attempts','pk_id','receipt'),
    ('material_item_versions','id','descriptor'),('material_upload_history','id','package_ref'),
    ('material_examples','id','object_ref'),('asset_uploads','pk_id','object_ref'),
    ('material_search_index_builds','id','encoder_ref'),
    ('interaction_gates','id','content,response'),('interaction_receipts','id','result'),
    ('design_review_states','id','object_ref'),
    ('material_export_jobs','id','result_ref'),
    ('storyboard_tasks','id','session_ref,effective_settings'),
    ('storyboard_operations','id','input_ref,response_ref,result_ref'),
    ('agent_model_policies','id','prompt_ref'),
    ('agent_prompt_profiles','id','body_ref'),
    ('agent_settings_receipts','id','result'),
    ('scriptwriter_tasks','id','session_ref,effective_settings'),
    ('scriptwriter_operations','id','input_ref,response_ref,result_ref'),
    ('video_analysis_tasks','id','source,observed_source,effective_settings,artifact_ref'),
    ('video_analysis_operations','id','artifact_ref,result_ref'),
    ('material_export_transfers','id',"IF(state='done',NULL,local_ref) AS local_ref,boss_ref"),
)


def referenced(*,database=None,batch_size=64,pause_ms=100):
    if not 1<=batch_size<=128 or not 50<=pause_ms<=5000:raise ValueError('Invalid storage audit batch/pause')
    result=ReferenceInventory(database)
    try:
        for table,key,fields in REFERENCE_TABLES:
            checkpoint=result.connection.execute('SELECT after_id,upper_id FROM checkpoints WHERE table_name=?',(table,)).fetchone()
            if checkpoint:after,upper=checkpoint
            else:
                with db.tx() as cur:
                    cur.execute('SELECT '+key+' AS row_id FROM '+table+' FORCE INDEX(PRIMARY) ORDER BY '+key+' DESC LIMIT 1')
                    last=cur.fetchone();upper=last['row_id'] if last else 0
                after=0
                with result.connection:result.connection.execute('INSERT INTO checkpoints(table_name,after_id,upper_id) VALUES(?,?,?)',(table,after,upper))
            while after<upper:
                with db.tx() as cur:
                    cur.execute('SELECT '+key+' AS row_id,'+fields+' FROM '+table+' FORCE INDEX(PRIMARY) WHERE '+key+'>%s AND '+key+'<=%s ORDER BY '+key+' LIMIT %s',(after,upper,batch_size))
                    rows=cur.fetchall()
                if not rows:after=upper
                with result.connection:
                    for row in rows:
                        after=row.pop('row_id')
                        for raw in row.values():
                            result.connection.executemany('INSERT OR IGNORE INTO refs(namespace,object_key) VALUES(?,?)',reference_keys(db.decode(raw)))
                    result.connection.execute('UPDATE checkpoints SET after_id=? WHERE table_name=?',(after,table))
                if after<upper:time.sleep(pause_ms/1000)
        return result
    except BaseException:
        result.close();raise


def objects(store,prefixes=None):
    if store.bucket:
        paginator = store.client.get_paginator("list_objects_v2")
        for prefix in (prefixes if prefixes is not None else ('sha256/',)):
            for page in paginator.paginate(Bucket=store.bucket, Prefix=prefix):
                for item in page.get("Contents", []):yield item['Key'],item['Size'],item['LastModified']
    else:
        for path in (store.local / "sha256").glob("*/*"):
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                yield path.relative_to(store.local).as_posix(), stat.st_size, datetime.fromtimestamp(stat.st_mtime, timezone.utc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-age-days", type=int, default=7)
    parser.add_argument("--checkpoint-db",type=Path,help="Resume a previous observation; remove the file to start a new audit")
    parser.add_argument("--batch-size",type=int,default=64)
    parser.add_argument("--pause-ms",type=int,default=100)
    args=parser.parse_args();age=args.min_age_days
    if age < 1:
        parser.error("minimum age must be at least one day")
    cutoff = datetime.now(timezone.utc) - timedelta(days=age)
    with referenced(database=args.checkpoint_db,batch_size=args.batch_size,pause_ms=args.pause_ms) as refs:
        refs.connection.execute("DELETE FROM seen");refs.connection.execute("DELETE FROM prefixes");refs.connection.commit()
        totals = {label: {"count": 0, "bytes": 0} for label in ("referenced", "young_unreferenced", "candidates")}
        for namespace in ('default','bos'):
            if namespace=='bos' and not refs.connection.execute('SELECT 1 FROM refs WHERE namespace=? LIMIT 1',(namespace,)).fetchone():continue
            store=ObjectStore('bos' if namespace=='bos' else None)
            with refs.connection:
                if namespace=='default':refs.connection.execute('INSERT OR IGNORE INTO prefixes(namespace,prefix) VALUES(?,?)',(namespace,'sha256/'))
                if store.prefix:
                    refs.connection.executemany('INSERT OR IGNORE INTO prefixes(namespace,prefix) VALUES(?,?)',
                                                [(namespace,store.prefix+suffix) for suffix in ('/objects/','/direct/')])
                for ns,key in refs:
                    if ns!=namespace:continue
                    if '/objects/' in key:prefix=key.split('/objects/',1)[0]+'/objects/'
                    elif '/direct/' in key:prefix=key.split('/direct/',1)[0]+'/direct/'
                    else:prefix='sha256/'
                    refs.connection.execute('INSERT OR IGNORE INTO prefixes(namespace,prefix) VALUES(?,?)',(namespace,prefix))
            prefixes=(row[0] for row in refs.connection.execute('SELECT prefix FROM prefixes WHERE namespace=? ORDER BY prefix',(namespace,)))
            for key,size,modified in objects(store,prefixes):
                identity=(namespace,key)
                with refs.connection:
                    changed=refs.connection.execute("INSERT OR IGNORE INTO seen(namespace,object_key) VALUES(?,?)",identity).rowcount
                if not changed:continue
                label='referenced' if identity in refs else 'young_unreferenced' if modified>cutoff else 'candidates'
                totals[label]['count']+=1;totals[label]['bytes']+=size
        print(json.dumps({"mode": "report_only", "min_age_days": age,
                          "consistency":"incremental_observation_not_snapshot", "deletion_authorized":False,
                          "missing_references": refs.connection.execute('SELECT COUNT(*) FROM refs WHERE NOT EXISTS (SELECT 1 FROM seen WHERE seen.namespace=refs.namespace AND seen.object_key=refs.object_key)').fetchone()[0], **totals}, indent=2))


if __name__ == "__main__":
    main()
