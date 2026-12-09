"""Real MySQL/BOSS library CRUD, immutable switching and persistent task retention."""
from pathlib import Path
import json
import os
import shutil
import tempfile
import zipfile
import errno
from unittest.mock import patch

from fastapi.testclient import TestClient
from api.main import app
from shared import accounts,db,materials,library_paths,material_sync
from shared.objects import ObjectStore,WORKSPACE,REPOSITORY,public


def main():
    uid=accounts.create('library-check-'+db.ident()[:12],db.ident());cid,jid=db.ident(),db.ident();ident=None
    with tempfile.TemporaryDirectory(dir='.data/tmp') as tmp:
        root=Path(tmp);pack=root/'pack';shutil.copytree(Path('templates/characters/char_doubao'),pack)
        meta=json.loads(Path('templates/characters/char_doubao/manifest.json').read_text())
        meta.update(pack_id='char_test_'+jid[:10],canonical_name='素材库回归角色',asset_readiness='placeholder')
        (pack/'manifest.json').write_text(json.dumps(meta,ensure_ascii=False))
        archive=root/'test.zip';materials.package_folder(pack,archive,slug=meta['pack_id'])
        hostile=root/'hostile.zip'
        with patch('shared.material_sync.os.link',side_effect=OSError(errno.EXDEV,'bind mount boundary')):
            material_sync.link_or_copy(pack/'manifest.json',root/'copied.json')
        assert (root/'copied.json').read_bytes()==(pack/'manifest.json').read_bytes()
        with zipfile.ZipFile(hostile,'w') as z:z.writestr('../escape','forbidden')
        try:materials.unpack(hostile,root/'hostile')
        except materials.MaterialError:pass
        else:raise AssertionError('archive path traversal accepted')
        try:
            app.dependency_overrides[__import__('api.auth',fromlist=['owner']).owner]=lambda:uid
            with TestClient(app) as client:
                response=client.post('/api/library/uploads',content=archive.read_bytes(),headers={'Content-Type':'application/zip'})
                assert response.status_code==201,response.text
                ident=response.json()['id'];new_version=response.json()['revision']
                found=client.get('/api/library/items?q=素材库回归角色&kind=character').json()
                assert found['total']==1 and found['items'][0]['can_manage']
                assert client.get(f'/api/library/items/{ident}').json()['metadata']['pack_id']==meta['pack_id']
                assert client.get(f'/api/library/items/{ident}/download',follow_redirects=False).status_code==307
                app.dependency_overrides[__import__('api.auth',fromlist=['owner']).owner]=lambda:'other-account'
                assert client.delete(f'/api/library/items/{ident}').status_code==403
                app.dependency_overrides[__import__('api.auth',fromlist=['owner']).owner]=lambda:uid
                original=library_paths.cache_root()
                mirror=root/'mirror';(mirror/'releases').mkdir(parents=True)
                shutil.copytree(material_sync.ensure_revision(1),mirror/'releases'/f'v{1:020d}',copy_function=os.link)
                (mirror/'current').symlink_to(mirror/'releases'/f'v{1:020d}')
                with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1','XIAOBAI_LIBRARY_CACHE_ROOT':str(mirror)}):
                    with material_sync.sync_lock(),patch('shared.materials.snapshot',side_effect=AssertionError('overlapping refresh')):
                        assert material_sync.sync_once() is None,'overlapping refresh did not skip'
                    old=library_paths.borrow(1)
                    switched=material_sync.sync_once();assert switched['revision']==new_version
                    assert old.root.exists(),'active local reader was deleted'
                    with db.tx() as cur:
                        cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'library retention',%s)",(cid,uid,cid))
                        cur.execute("INSERT INTO media_jobs(id,conversation_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until) VALUES(%s,%s,%s,'','run_generation',%s,'{}','running','await_provider',%s,NOW(6)+INTERVAL 1 HOUR)",(jid,cid,db.ident(),db.fingerprint(jid),db.ident()))
                        cur.execute("INSERT INTO material_task_refs VALUES('media',%s,1,NOW(6))",(jid,))
                        cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL WHERE id=%s',(jid,))
                        assert materials.active_references(cur).get(1)==1,'awaiting remote work lost its persistent reference'
                        cur.execute('UPDATE media_jobs SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(db.ident(),jid))
                    old.close();assert not material_sync.cleanup(new_version),'persistent media reference was ignored'
                    with library_paths.pinned_task('media',jid,cid) as pinned:
                        assert library_paths.revision(pinned)==1,'resumed task changed version'
                        normalized=public(str(pinned/'characters/char_doubao/manifest.json'),root)
                        assert normalized==REPOSITORY+'/templates/characters/char_doubao/manifest.json',normalized
                    with db.tx() as cur:cur.execute("UPDATE media_jobs SET status='completed',phase='done' WHERE id=%s",(jid,))
                    assert 1 in material_sync.cleanup(new_version),'unused prior mirror was not deleted'
                    with library_paths.pinned(1) as restored:assert restored.is_dir(),'historical revision could not be rebuilt'
                    # Bad next release must never switch the current symlink.
                    with patch('shared.material_sync.validate_tree',side_effect=ValueError('bad index')):
                        before=(mirror/'current').resolve()
                        try:material_sync.materialize(999999,materials.snapshot()[1])
                        except ValueError:pass
                        else:raise AssertionError('invalid release accepted')
                        assert (mirror/'current').resolve()==before
                assert client.delete(f'/api/library/items/{ident}').status_code==200
                ident=None
            print('PASS: real library upload/search/filter/download authorization, atomic switch, reader pin, persisted media reference, cleanup, historical recovery, failed validation preserves current')
        finally:
            app.dependency_overrides.clear()
            if ident:materials.remove(ident,uid)
            with db.tx() as cur:
                cur.execute("DELETE FROM material_task_refs WHERE ref_type='media' AND task_id=%s",(jid,))
                cur.execute('DELETE FROM media_jobs WHERE id=%s',(jid,));cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
                cur.execute('DELETE FROM material_items WHERE owner_id=%s',(uid,));cur.execute('DELETE FROM accounts WHERE id=%s',(uid,))


if __name__=='__main__':main()
