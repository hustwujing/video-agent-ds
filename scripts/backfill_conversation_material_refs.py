"""Backfill exact historical material versions from immutable run_state files."""

import argparse
import json
from pathlib import Path
import tempfile
import time
from contextlib import nullcontext

from shared import db
from shared.objects import ObjectStore
from shared.settings import DATA
from shared import maintenance


KEYS={'blueprint_id','pack_id','character_id','default_character_ref','member_pack_ids','referenced_character_ids','source_package'}


def references(value,known,found,key=None):
    if isinstance(value,dict):
        for child_key,child in value.items():references(child,known,found,child_key)
    elif isinstance(value,list):
        for child in value:references(child,known,found,key)
    elif isinstance(value,str):
        if value in known and (key in KEYS or value.startswith(('bp_','char_','squad_'))):found.add(value)


def version_map(cur):
    cur.execute('SELECT id,entity_id,slug FROM material_items ORDER BY id');items={row['id']:row for row in cur.fetchall()}
    cur.execute('SELECT item_id,item_version,release_revision FROM material_item_versions WHERE is_deleted=0 ORDER BY item_id,release_revision,item_version')
    result={}
    for row in cur.fetchall():
        item=items.get(row['item_id'])
        if item:
            for key in (item['entity_id'],item['slug']):result.setdefault(key,[]).append((row['release_revision'],row['item_id'],row['item_version']))
    return result


def choose(rows,revision):
    candidates=[row for row in rows if row[0]<=revision]
    return max(candidates,key=lambda row:(row[0],row[2])) if candidates else None


def backfill(apply=False):
    if apply:maintenance.require_offline()
    with db.tx() as cur:
        known=version_map(cur)
        cur.execute("SELECT id FROM material_items WHERE kind='shared'");shared_ids=[row['id'] for row in cur.fetchall()]
        shared={}
        if shared_ids:
            marks=','.join(['%s']*len(shared_ids));cur.execute('SELECT item_id,item_version,release_revision FROM material_item_versions WHERE item_id IN ('+marks+') AND is_deleted=0 ORDER BY item_id,release_revision',shared_ids)
            for shared_row in cur.fetchall():shared.setdefault(shared_row['item_id'],[]).append((shared_row['release_revision'],shared_row['item_id'],shared_row['item_version']))
        cur.execute('SELECT id,active_run,library_revision,workspace FROM conversations WHERE is_deleted=0 AND active_run IS NOT NULL AND library_revision IS NOT NULL ORDER BY id')
        conversations=cur.fetchall()
    store=ObjectStore();report=[];pending=[]
    with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='material-ref-backfill-') as temporary:
        for row in conversations:
            state_path='runs/'+row['active_run']+'/run_state.json';manifest=db.decode(row['workspace']) or {};ref=manifest.get(state_path);found=set();error=None
            try:
                if not ref:raise FileNotFoundError(state_path)
                target=Path(temporary)/(row['id']+'.json');store.get(ref,target);state=json.loads(target.read_text());references(state,known,found)
                selected=[]
                for key in sorted(found):
                    selected_version=choose(known[key],row['library_revision'])
                    if selected_version:selected.append(selected_version[1:])
                for versions in shared.values():
                    selected_version=choose(versions,row['library_revision'])
                    if selected_version:selected.append(selected_version[1:])
                selected=list(dict.fromkeys(selected));status='complete' if selected else 'empty'
            except Exception as exception:
                selected=[];status='error';error=(type(exception).__name__+': '+str(exception))[:500]
            report.append({'conversation_id':row['id'],'revision':row['library_revision'],'state':status,'matched':len(selected),'error':error})
            pending.append((row,selected,status,error))
    if apply:
        failures=[row for row in report if row['state']=='error']
        if failures:raise RuntimeError('Refusing partial material reference backfill: '+str(len(failures))+' conversations could not be reconstructed')
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM conversation_material_refs')
            if cur.fetchone()['n']:raise RuntimeError('Conversation material refs already populated')
            for row,selected,status,error in pending:
                cur.execute('SELECT active_run,library_revision,workspace FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(row['id'],))
                current=cur.fetchone()
                if (not current or current['active_run']!=row['active_run'] or current['library_revision']!=row['library_revision']
                        or db.fingerprint(db.decode(current['workspace']))!=db.fingerprint(db.decode(row['workspace']))):
                    raise RuntimeError('Conversation changed after backfill scan; all writes rolled back')
                for item_id,item_version in selected:
                    cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,%s)',(row['id'],item_id,item_version))
                    cur.execute('UPDATE material_version_usage SET retained_count=retained_count+1,mtime=NOW() WHERE item_id=%s AND item_version=%s',(item_id,item_version))
                cur.execute('INSERT INTO material_reference_backfill_status(conversation_id,catalog_revision,state,matched_items,error) VALUES(%s,%s,%s,%s,%s)',
                            (row['id'],row['library_revision'],status,len(selected),error))
            cur.execute('SELECT COALESCE(SUM(retained_count),0) AS n FROM material_version_usage');retained=cur.fetchone()['n']
            cur.execute('SELECT COUNT(*) AS n FROM conversation_material_refs WHERE is_deleted=0');reference_count=cur.fetchone()['n']
            if retained!=reference_count:raise RuntimeError('Conversation material reference count mismatch after backfill')
    counts={}
    for row in report:counts[row['state']]=counts.get(row['state'],0)+1
    print(json.dumps({'conversations':len(report),'states':counts,'matched_refs':sum(row['matched'] for row in report)},ensure_ascii=False))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--apply',action='store_true');args=parser.parse_args()
    with maintenance.offline() if args.apply else nullcontext():
        if args.apply:maintenance.snapshot(DATA/'maintenance'/('material-refs-'+str(time.time_ns())))
        backfill(args.apply)


if __name__=='__main__':main()
