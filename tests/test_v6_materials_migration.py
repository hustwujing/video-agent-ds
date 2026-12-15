"""Actual immutable material publication on owned disposable MySQL databases."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import check_remaining_db_risks as sql_fixture
from scripts import migrate_v6_materials as migration
from shared import db, maintenance, materials
from shared.objects import ObjectStore


class MaterialRelease(unittest.TestCase):
    create_database = sql_fixture.FinalProtocol.create_database
    use = sql_fixture.FinalProtocol.use
    load_final = sql_fixture.FinalProtocol.load_final
    fixture = sql_fixture.FinalProtocol.fixture

    def setUp(self):
        sql_fixture.FinalProtocol.setUp(self)
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)
        self.store = ObjectStore()
        self.store.bucket = None
        self.store.local = self.folder/'objects'
        self.owner,self.conversation,_ = self.fixture(workspace={'old.mp4':{'sha256':'a'*64,'size':5}})
        source=[]
        for index in range(23):
            slug=f'blueprint_{index:02d}'
            source.append({'folder':slug,'entity_id':slug})
            archive=self.folder/(slug+'.zip')
            with zipfile.ZipFile(archive,'w') as output:output.writestr('original.txt','old '+slug)
            descriptor={'kind':'blueprint','slug':slug,'entity_id':slug,'title':slug,'description':'old',
                        'tags':[],'readiness':'ready','metadata':{},'package_ref':self.store.put(archive),
                        'preview_ref':None,'file_index':[{'path':'original.txt','size':len('old '+slug)}],
                        'file_count':1,'size_bytes':len('old '+slug)}
            result=materials.publish_item(descriptor,self.owner)
            if index==22:materials.remove(result['id'],self.owner)
        # Non-template kinds must remain byte-for-byte unchanged.
        materials.publish_item({**descriptor,'kind':'character','slug':'unrelated','entity_id':'unrelated'},self.owner)
        mapping=migration.inspect_current(source)
        self.plan={'format':'v6.material-release/v1','source_commit':migration.SOURCE_COMMIT,
                   'expected_release_revision':mapping['release']['current_revision'],'packages':[]}
        by_slug={row['slug']:row for row in mapping['current']}
        for identity in source:
            slug=identity['folder'];old=by_slug[slug];archive=self.folder/(slug+'.zip')
            with zipfile.ZipFile(archive,'w') as output:output.writestr('original.txt','new '+slug)
            with db.tx() as cur:
                cur.execute('SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=1',(old['id'],))
                descriptor=db.decode(cur.fetchone()['descriptor'])
            descriptor['description']='new explicit source'
            self.plan['packages'].append({'source_folder':slug,'source_digest':'b'*64,'expected':old,
                'action':'preserved_archived' if old['is_deleted'] else 'publish','descriptor':descriptor,
                'preview':None,'archive':{'path':archive.name,'size':archive.stat().st_size,'sha256':migration.sha_file(archive)}})
        self.seal()
        with db.tx() as cur:
            materials.pin_current(cur,self.conversation,None,None,self.plan['packages'][0]['expected']['id'])
        self.before=self.rows()

    def tearDown(self):
        self.temporary.cleanup()
        sql_fixture.FinalProtocol.tearDown(self)

    def seal(self):
        self.plan.pop('plan_sha256',None)
        self.plan['plan_sha256']=migration.digest(self.plan)

    def rows(self):
        with db.tx() as cur:
            result={}
            for table in ('material_items','material_item_versions','material_item_files','material_version_usage',
                          'conversation_material_refs','conversations','material_release_state','material_release_changes'):
                cur.execute('SELECT * FROM '+table+' ORDER BY id LIMIT 1000')
                result[table]=cur.fetchall()
            return result

    def apply(self):
        with maintenance.offline(test_database=True):return migration.apply(self.plan,self.folder,self.store)

    def test_publication_preserves_history_other_types_pins_and_replay_is_noop(self):
        published=self.apply()
        self.assertEqual((published['validated'],published['published'],published['preserved_archived']),(23,22,1))
        after=self.rows()
        for table in ('conversation_material_refs','conversations'):
            self.assertEqual(after[table],self.before[table])
        old_usage={row['id']:row for row in self.before['material_version_usage']}
        for row in after['material_version_usage']:
            if row['id'] in old_usage:self.assertEqual(row,old_usage[row['id']])
            else:self.assertEqual((row['active_count'],row['retained_count']),(0,0))
        original={row['id']:row for row in after['material_item_versions']}
        for row in self.before['material_item_versions']:self.assertEqual(original[row['id']],row)
        current={row['id']:row for row in after['material_items']}
        for old in self.before['material_items']:
            new=current[old['id']]
            if old['is_deleted'] or old['kind']!='blueprint':self.assertEqual(new,old)
            else:
                self.assertEqual(new['current_version'],old['current_version']+1)
                for key in ('owner_id','item_key','ctime'):self.assertEqual(new[key],old[key])
        with patch.object(self.store,'put',side_effect=AssertionError('Replay must not upload')):
            replay=self.apply()
        self.assertEqual((replay['published'],replay['already_published']),(0,22))
        self.assertEqual(after,self.rows())
        _,new_conversation,_=self.fixture()
        with db.tx() as cur:
            item_id=self.plan['packages'][0]['expected']['id']
            self.assertEqual(materials.pin_current(cur,self.conversation,None,None,item_id)['bound_version'],1)
            self.assertEqual(materials.pin_current(cur,new_conversation,None,None,item_id)['bound_version'],2)

    def test_global_revision_and_owner_conflict_fail_before_upload(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_release_state SET current_revision=current_revision+1 WHERE scope_key='global'")
        with patch.object(self.store,'put',side_effect=AssertionError('Conflict must not upload')):
            with self.assertRaisesRegex(ValueError,'revision'):self.apply()
        with db.tx() as cur:
            cur.execute("UPDATE material_release_state SET current_revision=current_revision-1 WHERE scope_key='global'")
            cur.execute('UPDATE material_items SET owner_id=NULL WHERE id=%s',(self.plan['packages'][0]['expected']['id'],))
        with patch.object(self.store,'put',side_effect=AssertionError('Conflict must not upload')):
            with self.assertRaisesRegex(ValueError,'changed'):self.apply()

    def test_record_release_failure_rolls_back_and_partial_prefix_resumes(self):
        actual=materials.record_release;calls=0
        def fail_second(cur,revision):
            nonlocal calls
            calls+=1
            if calls==2:raise RuntimeError('Injected release failure')
            return actual(cur,revision)
        with patch.object(materials,'record_release',side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError,'Injected'):self.apply()
        after=self.rows()
        self.assertEqual(len(after['material_item_versions']),len(self.before['material_item_versions'])+1)
        result=self.apply()
        self.assertEqual((result['published'],result['already_published']),(21,1))
        with maintenance.offline(test_database=True):
            revision,pending,completed=migration.preflight(self.plan)
        self.assertEqual((len(pending),len(completed)),(0,22))

    def test_change_after_object_prepare_is_fenced_at_commit(self):
        put=self.store.put
        def changed(path):
            result=put(path)
            with db.tx() as cur:
                cur.execute("UPDATE material_release_state SET current_revision=current_revision+1 WHERE scope_key='global'")
            return result
        with patch.object(self.store,'put',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'before publish'):self.apply()
        after=self.rows()
        for table in ('material_items','material_item_versions','conversation_material_refs','conversations'):
            self.assertEqual(after[table],self.before[table])

    def test_requires_maintenance_and_modified_object_is_rejected(self):
        with self.assertRaises(RuntimeError):migration.apply(self.plan,self.folder,self.store)
        with (self.folder/self.plan['packages'][0]['archive']['path']).open('ab') as output:output.write(b'changed')
        with self.assertRaisesRegex(ValueError,'changed'):self.apply()
        self.assertEqual(self.before,self.rows())

    def test_snapshot_restore_and_query_indexes(self):
        with maintenance.offline(test_database=True):
            backup=self.folder/'backup';maintenance.snapshot(backup);before=maintenance.data_fingerprints()
        self.apply()
        target=self.create_database();self.use(target)
        with maintenance.offline(test_database=True):
            maintenance.restore_into_empty(backup)
            self.assertEqual(maintenance.data_fingerprints(),before)
        with db.tx() as cur:
            for column,index,needle in [('id','PRIMARY',self.plan['packages'][0]['expected']['id']),
                                       ('slug','uk_material_slug','blueprint_00'),('entity_id','uk_material_entity','blueprint_00')]:
                cur.execute('EXPLAIN SELECT '+migration.FIELDS+' FROM material_items FORCE INDEX('+index+") WHERE kind='blueprint' AND "+column+' IN (%s) LIMIT 23',(needle,))
                row=cur.fetchone();self.assertEqual(row['key'],index);self.assertIn(row['type'],('const','range','ref'))


if __name__=='__main__':unittest.main()
