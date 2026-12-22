"""Actual SQL card authority, exact variants and publication fences."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from todos_decision_evidence import decisions

import check_v4_interactions as fixtures
from shared import db, interactions, catalog_selection
from v6_research_hooks import OwnedRedis


class CatalogSelection(OwnedRedis, unittest.TestCase):
    def setUp(self):
        fixtures.Interactions.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url, XIAOBAI_REDIS_PREFIX='catalog-confirm:'+db.ident()+':',
                          XIAOBAI_QUEUE_OWNER_LIMIT='16')
    cleanup = fixtures.Interactions.cleanup
    job = fixtures.Interactions.job
    actor = fixtures.Interactions.actor
    decide = fixtures.Interactions.decide

    def material(self, actor, pack='actor_a'):
        with db.tx() as cur:
            cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,"
                "metadata,package_ref,file_index,file_count,size_bytes,revision) "
                "VALUES(%s,'character',%s,%s,'角色','','[]','ready','{}','{}','[]',0,0,1) "
                "ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)",
                (db.ident(),pack,pack))
            item=cur.lastrowid
            cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',
                        (actor[0],item))
        return item

    def card(self, actor, tokens=('char:actor_a',), **extra):
        options=[{'id':str(i),'label':token,'ref_token':token,'default_selected':True} for i,token in enumerate(tokens)]
        with db.tx() as cur:
            return interactions.create(cur,*[actor[i] for i in (0,2,3)],
                {'gate_type':'catalog_assets','media_modality':'image','selection_mode':'multi',
                 'title':'选择库内角色','options':options,**extra},workspace=db.fingerprint({}),
                resolved={item['id']:{'media':[{'kind':'image','url':'./owned.png'}]} for item in options})

    def require(self, actor, *tokens):
        with db.tx() as cur:
            db.fence(cur,actor[0],actor[3])
            catalog_selection.require_tokens(cur,actor[0],tokens)

    @decisions(1,0,0)
    def test_get_search_and_default_selection_are_not_consent(self):
        actor=self.actor(); self.material(actor)
        with db.tx() as cur:
            weak = {'results':[dict(entity_type='character', id='actor_a', match_confidence='weak')]}
            catalog_selection.remember_search(cur, actor[0], weak)
            self.assertFalse(catalog_selection.pending(cur, actor[0]))
            catalog_selection.remember_search(cur,actor[0],{'results':[dict(weak['results'][0],match_confidence='high')]})
            catalog_selection.remember_search(cur, actor[0], weak)
            self.assertEqual(catalog_selection.pending(cur, actor[0]), [{'pack_id':'actor_a'}])
        self.card(actor)
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a')

    @decisions(1,1,1)
    def test_actual_click_only_grants_exact_variants_and_original_material_version(self):
        actor=self.actor(); item=self.material(actor)
        card=self.card(actor,('char:actor_a','char:actor_a#winter'))
        self.decide(actor,card,selected_ids=['0'])
        self.require(actor,'char:actor_a#default')
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a#winter')
        with db.tx() as cur:
            cur.execute('UPDATE material_items SET current_version=2 WHERE id=%s',(item,))
        self.require(actor,'char:actor_a')
        with db.tx() as cur:
            cur.execute('UPDATE conversation_material_refs SET item_version=2 WHERE conversation_id=%s AND item_id=%s',
                        (actor[0],item))
        with self.assertRaisesRegex(ValueError,'版本'):
            self.require(actor,'char:actor_a')

    @decisions(1,1,0)
    def test_click_rollback_does_not_grant_consent(self):
        actor=self.actor(); self.material(actor); card=self.card(actor)
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                interactions.respond(cur,actor[0],actor[1],card['id'],{'request_id':db.ident(),'revision':1,
                    'action':'select','selected_ids':['0']})
                raise RuntimeError('rollback')
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a')

    @decisions(2,2,2)
    def test_decline_keeps_previous_confirmed_variant_but_not_new_one(self):
        actor=self.actor(); self.material(actor)
        self.decide(actor,self.card(actor),selected_ids=['0'])
        self.decide(actor,self.card(actor,('char:actor_a#winter',)),action='decline',selected_ids=[])
        self.require(actor,'char:actor_a')
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a#winter')

    @decisions(2,2,0)
    def test_stale_revision_foreign_owner_and_lost_lease_cannot_confirm(self):
        actor=self.actor(); self.material(actor); card=self.card(actor)
        with self.assertRaises(ValueError):
            self.decide((actor[0],db.ident(),*actor[2:]),card,selected_ids=['0'])
        with self.assertRaises(ValueError):
            self.decide(actor,{**card,'revision':2},selected_ids=['0'])
        with self.assertRaises(db.LeaseLost):
            self.card((*actor[:3],db.ident()))
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a')

    @decisions(1,2,1)
    def test_simultaneous_different_choices_grant_only_winner(self):
        actor=self.actor(); self.material(actor); card=self.card(actor,('char:actor_a','char:actor_a#winter'))
        barrier=Barrier(2)
        def click(index):
            barrier.wait(timeout=10)
            try:
                self.decide(actor,card,selected_ids=[index])
                return index
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            won=[item for item in pool.map(click,['0','1']) if item is not None]
        self.assertEqual(len(won),1)
        self.require(actor,'char:actor_a'+('#winter' if won[0]=='1' else ''))
        with self.assertRaisesRegex(ValueError,'确认'):
            self.require(actor,'char:actor_a'+('#winter' if won[0]=='0' else ''))

    @decisions(3,0,0)
    def test_wrong_card_kind_or_mode_and_missing_binding_fail_closed(self):
        actor=self.actor(); self.material(actor)
        for extra in ({'selection_mode':'single'},{'gate_type':'style_select'}):
            with self.subTest(extra=extra),self.assertRaisesRegex(ValueError,'catalog_assets'):
                self.card(actor,**extra)
        with self.assertRaisesRegex(ValueError,'绑定'):
            self.card(actor,('char:unseen',))

    @decisions(1,1,1)
    def test_unused_pending_does_not_block_confirmed_cast(self):
        actor=self.actor(); self.material(actor)
        self.decide(actor,self.card(actor),selected_ids=['0'])
        with db.tx() as cur:
            catalog_selection.remember_search(cur,actor[0],{'results':[{'entity_type':'character','id':'unrelated'}]})
        self.require(actor,'char:actor_a')

    @decisions(1,1,1,conversions=2)
    def test_migration_uses_original_released_card_refs_and_is_repeatable(self):
        from scripts import convert_catalog_selection as convert
        from shared import maintenance
        actor=self.actor(); item=self.material(actor); card=self.card(actor)
        self.decide(actor,card,selected_ids=['0'])
        with db.tx() as cur:
            cur.execute("UPDATE catalog_character_selections SET state='pending',confirmed_variants='[]' WHERE conversation_id=%s",(actor[0],))
            cur.execute("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version,active) "
                "VALUES('interaction',%s,%s,%s,1,0)",(card['id'],actor[0],item))
        with maintenance.offline(test_database=True):
            self.assertEqual(convert.run()['confirmed'],1)
            self.assertEqual(convert.run()['confirmed'],1)
        self.require(actor,'char:actor_a')

    @decisions(1,1,1,conversions=1)
    def test_migration_missing_original_refs_requires_reconfirmation(self):
        from scripts import convert_catalog_selection as convert
        from shared import maintenance
        actor=self.actor(); self.material(actor); card=self.card(actor)
        self.decide(actor,card,selected_ids=['0'])
        with db.tx() as cur:
            cur.execute("UPDATE catalog_character_selections SET state='pending',confirmed_variants='[]' WHERE conversation_id=%s",(actor[0],))
        with maintenance.offline(test_database=True):
            self.assertEqual(convert.run()['reconfirm'],1)
        with self.assertRaisesRegex(ValueError,'确认'):self.require(actor,'char:actor_a')

    @decisions(0,0,0,conversions=1)
    def test_interrupted_migration_keeps_startup_blocked(self):
        from scripts import convert_catalog_selection as convert
        from shared import maintenance,v4_schema
        with maintenance.offline(test_database=True):convert.mark('building')
        with self.assertRaises(RuntimeError):v4_schema.require_ready()
        with maintenance.offline(test_database=True):
            convert.run()
            convert.mark('ready')
        v4_schema.require_ready()

    @decisions(1,1,1)
    def test_pending_memory_and_exact_queries_ignore_large_unrelated_history(self):
        from shared import director_context
        from time import monotonic
        actor=self.actor(); self.material(actor)
        self.decide(actor,self.card(actor),selected_ids=['0'])
        with db.tx() as cur:
            cur.executemany('INSERT INTO catalog_character_selections(conversation_id,pack_id,state,confirmed_variants) '
                "VALUES(%s,%s,'handled','[]')",[(actor[0],'old_'+str(i)) for i in range(512)])
            catalog_selection.remember_search(cur,actor[0],{'results':[{'entity_type':'character','id':'pending_'+str(i)} for i in range(4)]})
        snapshot=director_context.snapshot(actor[0],actor[3],deadline=monotonic()+10)
        self.assertEqual(len(snapshot['pending_catalog']),3)
        self.require(actor,'char:actor_a')
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('EXPLAIN ANALYZE SELECT pack_id FROM catalog_character_selections FORCE INDEX(idx_catalog_selection_pending) '
                "WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 3",(actor[0],))
            import re
            plan=next(iter(cur.fetchone().values()))
            counts=re.findall(r'actual time=[^\n)]*?rows=([\d.e+-]+) loops=(\d+)',plan)
            self.assertTrue(counts,plan)
            self.assertTrue(all(float(rows)*int(loops)<=3 for rows,loops in counts),plan)

    @decisions(1,1,1,conversions=2)
    def test_actual_click_migration_preserves_historical_plan_without_added_origin_fields(self):
        import tempfile
        from pathlib import Path
        from shared import maintenance,workspace_projection
        from shared.objects import ObjectStore
        from scripts import convert_catalog_selection as convert
        actor=self.actor(); item=self.material(actor); card=self.card(actor)
        self.decide(actor,card,selected_ids=['0'])
        root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='catalog-origin-')))
        store=ObjectStore();store.local=root/'objects'
        path=root/'plan.json'
        path.write_text(db.encode({'run_id':'legacy','bound_characters':[{'pack_id':'actor_a'}]}))
        manifest={'runs/legacy/run_state.json':store.put(path)}
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),actor[0]))
            workspace_projection.replace(cur,actor[0],manifest)
            cur.execute("UPDATE catalog_character_selections SET state='pending',confirmed_variants='[]' WHERE conversation_id=%s",(actor[0],))
            cur.execute("INSERT INTO material_task_refs(ref_type,task_id,conversation_id,item_id,item_version,active) "
                "VALUES('interaction',%s,%s,%s,1,0)",(card['id'],actor[0],item))
        with maintenance.offline(test_database=True):
            self.assertEqual(convert.run()['confirmed'],1)
            self.assertEqual(convert.run()['confirmed'],1)
        self.require(actor,'char:actor_a')
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(actor[0],))
            self.assertEqual(db.decode(cur.fetchone()['workspace']),manifest)


if __name__=='__main__':unittest.main()
