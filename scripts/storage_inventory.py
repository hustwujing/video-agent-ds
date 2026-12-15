"""Report referenced and potentially reclaimable content-addressed objects."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import re

from shared import db
from shared.objects import ObjectStore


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


def referenced():
    refs = set()

    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        from pymysql.cursors import SSDictCursor
        for statement in ('SELECT checkpoint,workspace FROM conversations','SELECT object_ref FROM assets',
                          'SELECT draft_workspace,payload,result FROM media_jobs','SELECT payload FROM turns',
                          'SELECT payload FROM conversation_events','SELECT result FROM tool_receipts',
                          'SELECT descriptor FROM material_item_versions','SELECT package_ref FROM material_upload_history',
                          'SELECT object_ref FROM material_examples','SELECT object_ref FROM asset_uploads'):
            with conn.cursor(SSDictCursor) as stream:
                stream.execute(statement)
                for row in stream:
                    for value in row.values():refs.update(reference_keys(db.decode(value)))
        # Frozen previews may exist only in a historical card. Include archived
        # rows as with the original inventory; this report never authorizes GC.
        for table, fields in (('interaction_gates','content,response'), ('interaction_receipts','result'),
                              ('material_export_jobs','result_ref'),
                              ('material_export_transfers',"IF(state='done',NULL,local_ref) AS local_ref,boss_ref")):
            after = 0
            while True:
                cur.execute('SELECT id,' + fields + ' FROM ' + table + ' WHERE id>%s ORDER BY id LIMIT 64', (after,))
                rows = cur.fetchall()
                if not rows: break
                for row in rows:
                    after = row.pop('id')
                    for value in row.values(): refs.update(reference_keys(db.decode(value)))
    return refs


def objects(store,prefixes=None):
    if store.bucket:
        paginator = store.client.get_paginator("list_objects_v2")
        for prefix in sorted(prefixes or {'sha256/'}):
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
    age = parser.parse_args().min_age_days
    if age < 1:
        parser.error("minimum age must be at least one day")
    cutoff = datetime.now(timezone.utc) - timedelta(days=age)
    refs = referenced()
    seen = set()
    totals = {label: {"count": 0, "bytes": 0} for label in ("referenced", "young_unreferenced", "candidates")}
    namespaces={'default'}|{namespace for namespace,_ in refs}
    for namespace in sorted(namespaces):
        store=ObjectStore('bos' if namespace=='bos' else None)
        prefixes={'sha256/'} if namespace=='default' else set()
        if store.prefix:prefixes.update({store.prefix+'/objects/',store.prefix+'/direct/'})
        for ns,key in refs:
            if ns==namespace:
                if '/objects/' in key:prefixes.add(key.split('/objects/',1)[0]+'/objects/')
                elif '/direct/' in key:prefixes.add(key.split('/direct/',1)[0]+'/direct/')
                else:prefixes.add('sha256/')
        for key,size,modified in objects(store,prefixes):
            identity=(namespace,key)
            if identity in seen:continue
            seen.add(identity)
            label='referenced' if identity in refs else 'young_unreferenced' if modified>cutoff else 'candidates'
            totals[label]['count']+=1;totals[label]['bytes']+=size
    print(json.dumps({"mode": "report_only", "min_age_days": age,
                      "missing_references": len(refs - seen), **totals}, indent=2))


if __name__ == "__main__":
    main()
