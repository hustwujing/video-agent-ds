"""One-time import of existing template/character/shared packs into MySQL + BOSS."""
import argparse
from pathlib import Path
import tempfile

from shared import db,materials
from shared.settings import ROOT,DATA


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=ROOT/'templates')
    args=parser.parse_args();rows=[]
    with db.tx() as cur:
        cur.execute("SELECT current_revision FROM material_release_state WHERE scope_key='global' AND is_deleted=0")
        if cur.fetchone()['current_revision']:raise SystemExit('Library already initialized; refusing to overwrite')
    # Characters precede squads/blueprints so transactional reference checks succeed.
    entries=[(p,None,p.name) for group in ('characters','blueprints') for p in sorted((args.source/group).iterdir()) if (p/'manifest.json').is_file()]
    entries += [(args.source/name,'shared',name) for name in ('shared_assets','platform')]
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as temp:
        for index,(folder,kind,slug) in enumerate(entries,1):
            archive=Path(temp)/'package.zip'
            row=materials.package_folder(folder,archive,kind=kind,slug=slug)
            rows.append(materials.upload_files(row,archive,folder))
            print(f'{index}/{len(entries)} {row["kind"]} {slug}',flush=True)
    with db.tx() as cur:
        if materials.lock_state(cur):raise RuntimeError('Library was initialized by another process')
        for row in rows:materials.publish_item(row,None,bootstrap=True,cur=cur,revision=1)
        materials.record_release(cur,1)
        cur.execute('UPDATE conversations SET library_revision=1 WHERE is_deleted=0 AND active_run IS NOT NULL AND library_revision IS NULL')
    print('Imported',len(rows),'material packs as atomic revision 1')


if __name__=='__main__':main()
