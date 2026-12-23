"""Durable selection cards: real isolated MySQL, no external submissions."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

import check_v4_discovery_queue as queue_cases
from shared import db, interactions, turns, media, media_queue


class Interactions(unittest.TestCase):
    setUp = queue_cases.DiscoveryQueue.setUp
    cleanup = queue_cases.DiscoveryQueue.cleanup
    job = queue_cases.DiscoveryQueue.job

    def actor(self):
        jid = self.job('image_search')
        lease = db.ident()
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,owner_id,turn_id FROM media_jobs WHERE id=%s', (jid,))
            row = cur.fetchone()
            cur.execute("UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 5 MINUTE,director_turn_id=%s WHERE id=%s",
                        (lease,row['turn_id'],row['conversation_id']))
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (row['turn_id'],))
        return row['conversation_id'], row['owner_id'], row['turn_id'], lease

    def create(self, actor, **extra):
        cid, uid, tid, lease = actor
        spec = {'gate_type': 'clarify_choice', 'media_modality': 'text', 'selection_mode': 'single',
                'title': '选择方向', 'options': [{'id': 'a', 'label': '方向甲'}, {'id': 'b', 'label': '方向乙'}],
                'allow_custom': True, **extra}
        with db.tx() as cur:
            return interactions.create(cur, cid, tid, lease, spec, workspace=db.fingerprint({}))

    def decide(self, actor, card, request=None, **extra):
        cid, uid, _, _ = actor
        with db.tx() as cur:
            return interactions.respond(cur, cid, uid, card['id'], {
                'request_id': request or db.ident(), 'revision': card['revision'],
                'action': 'select', 'selected_ids': ['a'], **extra})

    def parallel(self, actor, titles=('选景', '选色')):
        specs = [({'gate_type':'clarify_choice', 'title':title, 'allow_refresh':True,
                   'options':[dict(id='a', label='如果不满意可以跳过')]}, {}, db.fingerprint({}))
                 for title in titles]
        with db.tx() as cur:
            return interactions.create_group(cur, actor[0], actor[2], actor[3], specs)

    def test_parallel_reverse_replies_and_racing_final_receipt(self):
        from api.history import window
        actor = self.actor()
        first, second = self.parallel(actor)
        self.assertEqual(self.parallel(actor), [first, second])
        with db.tx() as cur:
            cur.execute("EXPLAIN SELECT gate_id,revision FROM interaction_gates FORCE INDEX(idx_interaction_active) "
                        "WHERE conversation_id=%s AND state IN ('pending','refreshing') AND is_deleted=0 "
                        "ORDER BY state,id LIMIT 5", (actor[0],))
            self.assertEqual(cur.fetchone()['key'], 'idx_interaction_active')
            cur.execute("EXPLAIN SELECT gate_id,state FROM interaction_gates FORCE INDEX(uk_interaction_gate) "
                        "WHERE gate_id IN %s AND conversation_id=%s AND is_deleted=0 LIMIT 4",
                        ((first['id'],second['id']), actor[0]))
            self.assertEqual(cur.fetchone()['key'], 'uk_interaction_gate')
        self.assertEqual(len(window(actor[0], actor[1], tail=True)['state']['interactions']), 2)
        with self.assertRaisesRegex(ValueError, '独立问题'):
            self.create(actor)
        self.decide(actor, second)
        request = db.ident()
        barrier = Barrier(2)
        def click(_):
            barrier.wait(timeout=10)
            return self.decide(actor, first, request)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(click, range(2)))
        self.assertEqual(results[0], results[1])
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='interaction' ORDER BY sequence_id LIMIT 4", (actor[0],))
            values = [db.decode(item['payload']) for item in cur.fetchall()]
        self.assertEqual([item['group_complete'] for item in values], [False, True])
        self.assertEqual([item['id'] for item in values], [second['id'], first['id']])
        self.assertEqual(values[0]['action'], 'select')

    def test_parallel_atomic_rejection_and_refresh_ownership(self):
        actor = self.actor()
        with self.assertRaisesRegex(ValueError, '重复'):
            self.parallel(actor, ('重复', '重复'))
        cards = self.parallel(actor)
        responses = [self.decide(actor, card, action='refresh', selected_ids=[]) for card in cards]
        with db.tx() as cur:
            interactions.finish_refresh_turn(cur, actor[0], responses[1]['turn_id'], 'cancelled')
            self.assertEqual(interactions._read(cur, actor[0], cards[1]['id'])['state'], 'cancelled')
            self.assertEqual(interactions._read(cur, actor[0], cards[0]['id'])['state'], 'refreshing')
            interactions.invalidate(cur, actor[0])
            self.assertFalse(interactions._active(cur, actor[0]))

    def test_duplicate_click_has_one_continuation_and_conflict_is_visible(self):
        actor = self.actor(); card = self.create(actor); request = db.ident()
        first = self.decide(actor, card, request)
        self.assertEqual(first, self.decide(actor, card, request))
        with self.assertRaisesRegex(ValueError, '幂等'):
            self.decide(actor, card, request, selected_ids=['b'])
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='interaction' LIMIT 3", (actor[0],))
            rows = cur.fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(db.decode(rows[0]['payload'])['selected'][0]['id'], 'a')
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='dialogue' AND owner_id LIKE '#%' LIMIT 1")
            self.assertEqual(cur.fetchone()['active_count'], 2)

    def test_concurrent_different_answers_only_one_wins(self):
        actor = self.actor(); card = self.create(actor); barrier = Barrier(2)
        def click(option):
            barrier.wait(timeout=10)
            try: return self.decide(actor, card, selected_ids=[option])
            except ValueError: return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(click, ['a', 'b']))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_owner_expiry_and_lease_fences(self):
        actor = self.actor(); card = self.create(actor)
        foreign = (actor[0], db.ident(), *actor[2:])
        with self.assertRaisesRegex(ValueError, '对话不存在'):
            self.decide(foreign, card)
        with self.assertRaises(db.LeaseLost):
            self.create((*actor[:3], db.ident()))
        with db.tx() as cur:
            cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s', (card['id'],))
        with self.assertRaisesRegex(ValueError, '过期'):
            self.decide(actor, card)

    def test_receipt_and_queue_rollback_together(self):
        actor = self.actor(); card = self.create(actor); request = db.ident()
        class Injected(Exception): pass
        with self.assertRaises(Injected):
            with db.tx() as cur:
                interactions.respond(cur, actor[0], actor[1], card['id'], {
                    'request_id': request, 'revision': 1, 'action': 'select', 'selected_ids': ['a']})
                raise Injected()
        self.assertEqual(self.decide(actor, card, request)['status'], 'answered')

    def test_new_card_supersedes_and_old_refresh_cannot_replace_it(self):
        actor = self.actor(); old = self.create(actor, allow_refresh=True)
        refreshed = self.decide(actor, old, action='refresh', selected_ids=['a'])
        self.assertEqual(refreshed['revision'], 2)
        with self.assertRaisesRegex(ValueError, '版本'):
            self.decide(actor, old)
        new = self.create(actor, title='新的方向')
        with self.assertRaisesRegex(ValueError, '刷新'):
            self.create(actor, refresh_of=old['id'], expected_revision=2)
        self.assertNotEqual(new['id'], old['id'])

    def test_custom_upload_must_belong_to_current_conversation(self):
        actor = self.actor(); card = self.create(actor, allow_upload=True)
        with self.assertRaisesRegex(ValueError, '附件'):
            self.decide(actor, card, action='custom', selected_ids=[], text='自定义方向', asset_ids=[db.ident()])
        result = self.decide(actor, card, action='custom', selected_ids=[], text='自定义方向')
        self.assertEqual(result['status'], 'answered')

    def test_limits_and_untrusted_urls_are_rejected(self):
        actor = self.actor()
        with self.assertRaises(ValueError): self.create(actor, options=[{'id': str(i), 'label': 'x'} for i in range(13)])
        with self.assertRaises(ValueError): self.create(actor, options=[{'id': 'a', 'label': 'x', 'url': 'http://localhost/secret'}])
        with self.assertRaises(ValueError): self.create(actor, selection_mode='single', options=[])

    def refresh_actor(self, selected=None):
        actor = self.actor(); card = self.create(actor, allow_refresh=True)
        # End the fixture's original turn/job; the refresh uses the real queue.
        with db.tx() as cur:
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1', (actor[0],))
            job = cur.fetchone()
            cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s", (job['id'],))
            media_queue.cancel_queued(cur, job)
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s', (actor[0],))
        response = self.decide(actor, card, action='refresh', selected_ids=selected or [])
        conversation, turn = turns.claim()
        self.assertEqual(turn['id'], response['turn_id'])
        return actor, card, conversation, turn

    def test_refresh_search_handoff_survives_worker_turn_and_duplicate(self):
        actor, card, conversation, turn = self.refresh_actor(['a'])
        submitted = media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query': 'landscape'})
        turns.finish(conversation, turn)
        job = media.claim('discovery')
        self.assertEqual(job['id'], submitted['job_id'])
        media.finish(job, result={'images': []})
        next_conversation, next_turn = turns.claim()
        context = db.decode(next_turn['payload'])['interaction_refresh']
        self.assertEqual(context['selected_ids'], ['a'])
        self.assertEqual((context['id'], context['revision']), (card['id'], 2))
        refreshed_actor = (actor[0], actor[1], next_turn['id'], next_conversation['lease'])
        with self.assertRaisesRegex(ValueError, '刷新'):
            self.create(refreshed_actor, refresh_of=card['id'], expected_revision=2,
                        options=[{'id': 'b', 'label': '误改未选项'}])
        updated = self.create(refreshed_actor, refresh_of=card['id'], expected_revision=2,
                              options=[{'id': 'a', 'label': '新方向'}])
        self.assertEqual([o['label'] for o in updated['options']], ['新方向', '方向乙'])
        self.assertEqual(updated, self.create(refreshed_actor, refresh_of=card['id'], expected_revision=2,
                                              options=[{'id': 'a', 'label': '新方向'}]))
        turns.finish(next_conversation, next_turn)
        with db.tx() as cur:
            self.assertEqual(interactions.page(cur, actor[0])['items'][0]['status'], 'pending')

    def test_refresh_failure_and_cancel_are_terminal_without_replay(self):
        for cancel in (False, True):
            actor, card, conversation, turn = self.refresh_actor()
            with db.tx() as cur:
                cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND status='completed' LIMIT 2",
                            (actor[0],))
                original, = cur.fetchall()
            submitted = media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query': 'sky'})
            turns.finish(conversation, turn)
            if cancel:
                with db.tx() as cur:
                    media.cancel(cur, actor[0], submitted['job_id'])
            else:
                job = media.claim('discovery')
                from shared import telemetry
                self.failed_job = submitted['job_id']
                self.assertEqual(job['id'], self.failed_job)
                with telemetry.bind(injection_point=self._testMethodName):
                    media.finish(job, result={'message': 'injected search failure'}, failed=True)
            with db.tx() as cur:
                self.assertEqual(interactions.page(cur, actor[0])['items'][0]['status'],
                                 'cancelled' if cancel else 'refresh_failed')
            # Drain the result continuation before creating the next fixture.
            follow_conversation, follow_turn = turns.claim()
            turns.finish(follow_conversation, follow_turn)
            with db.tx() as cur:
                cur.execute("SELECT id,status FROM media_jobs WHERE conversation_id=%s AND kind='image_search' "
                            "ORDER BY pk_id LIMIT 3", (actor[0],))
                self.assertEqual([(row['id'], row['status']) for row in cur.fetchall()],
                                 [(original['id'], 'completed'), (submitted['job_id'], 'cancelled' if cancel else 'failed')])

    def test_refresh_turn_ends_without_card_or_job_is_visible_failure(self):
        actor, card, conversation, turn = self.refresh_actor()
        turns.finish(conversation, turn)
        with db.tx() as cur:
            self.assertEqual(interactions.page(cur, actor[0])['items'][0]['status'], 'refresh_failed')

    def test_expired_card_sweep_is_bounded_and_does_not_reopen(self):
        actor = self.actor(); card = self.create(actor)
        with db.tx() as cur:
            cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s', (card['id'],))
        self.assertTrue(interactions.expire_one('pending'))
        self.assertFalse(interactions.expire_one('pending'))
        with db.tx() as cur:
            self.assertEqual(interactions.page(cur, actor[0])['items'][0]['status'], 'expired')

    def test_expired_archived_conversation_does_not_block_later_cards(self):
        actor = self.actor(); card = self.create(actor)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (actor[0],))
            cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s', (card['id'],))
        self.assertTrue(interactions.expire_one('pending'))
        with db.tx() as cur:
            self.assertEqual(interactions._read(cur, actor[0], card['id'])['state'], 'expired')

    def test_history_restores_current_card_and_selected_receipt(self):
        from api.history import window
        from shared.runtime_config import value
        actor = self.actor(); card = self.create(actor)
        with db.tx() as cur:
            for _ in range(value('EVENT_BATCH_SIZE') + 1):
                db.event(cur, actor[0], 'assistant.message', {'text': 'fixture'}, actor[2])
        page = window(actor[0], actor[1], tail=True)
        self.assertEqual(page['state']['interactions'][0]['id'], card['id'])
        self.assertFalse(any(event['kind'] == 'interaction.required' for event in page['events']))
        self.decide(actor, card, selected_ids=['b'])
        history = window(actor[0], actor[1], after=0)
        required = next(event for event in history['events'] if event['kind'] == 'interaction.required')
        self.assertEqual(required['payload']['_interaction']['status'], 'answered')
        self.assertEqual(required['payload']['_interaction']['response']['selected_ids'], ['b'])

    def test_refresh_committed_search_survives_director_failure(self):
        actor, card, conversation, turn = self.refresh_actor()
        submitted = media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query': 'sky'})
        turns.finish(conversation, turn, failure={'code': 'injected_checkpoint_failure'})
        with db.tx() as cur:
            row = interactions._read(cur, actor[0], card['id'])
            self.assertEqual((row['state'], row['refresh_job_id']), ('refreshing', submitted['job_id']))
        job = media.claim('discovery')
        media.finish(job, result={'images': []})
        next_conversation, next_turn = turns.claim()
        updated = self.create((actor[0], actor[1], next_turn['id'], next_conversation['lease']),
                              refresh_of=card['id'], expected_revision=2, options=[{'id': 'new', 'label': '整批替换'}])
        self.assertEqual(updated['options'][0]['id'], 'new')

    def test_expiry_before_search_result_rejects_late_refresh(self):
        actor, card, conversation, turn = self.refresh_actor()
        media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query': 'sky'})
        turns.finish(conversation, turn)
        job = media.claim('discovery')
        with db.tx() as cur:
            cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s', (card['id'],))
        interactions.expire_one('refreshing')
        media.finish(job, result={'images': []})
        next_conversation, next_turn = turns.claim()
        self.assertNotIn('interaction_refresh', db.decode(next_turn['payload']))
        with self.assertRaisesRegex(ValueError, '刷新'):
            self.create((actor[0], actor[1], next_turn['id'], next_conversation['lease']),
                        refresh_of=card['id'], expected_revision=2)

    def test_cancel_refresh_continuation_after_search_does_not_leave_spinner(self):
        actor, card, conversation, turn = self.refresh_actor()
        media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query': 'sky'})
        turns.finish(conversation, turn)
        media.finish(media.claim('discovery'), result={'images': []})
        with db.tx() as cur:
            row = interactions._read(cur, actor[0], card['id'])
            self.assertEqual(turns.cancel(cur, actor[0], row['refresh_turn_id']), 'cancelled')
            self.assertEqual(interactions._read(cur, actor[0], card['id'])['state'], 'cancelled')

    def test_reference_card_authorizes_only_selected_video_with_receipt(self):
        actor = self.actor()
        with db.tx() as cur:
            from shared.research_selection import record_completion
            from shared import workspace_projection
            manifest = {'runs/_research/'+name+'.json':{'sha256':'a'*64,'size':10} for name in ('ref_a','ref_b')}
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),actor[0]))
            workspace_projection.replace(cur,actor[0],manifest)
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1',(actor[0],))
            record_completion(cur,{**cur.fetchone(),'kind':'reference_discover'},
                {'mode':'search','requires_user_confirmation':True,'video_candidates':[{'ref_id':'ref_a'},{'ref_id':'ref_b'}]})
            card = interactions.create(cur, actor[0], actor[2], actor[3], {
                'gate_type': 'reference_select', 'title': '选择要分析的参考', 'media_modality': 'video',
                'options': [{'id': 'a', 'label': '视频甲', 'ref_token': 'research_ref:ref_a'},
                            {'id': 'b', 'label': '视频乙', 'ref_token': 'research_ref:ref_b'}]},
                workspace=db.fingerprint(manifest), resolved={key: {'media': [{'kind': 'source', 'url': 'https://www.bilibili.com/video/BVTEST'}]}
                                                        for key in ('a', 'b')})
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1', (actor[0],))
            fixture = cur.fetchone()
            cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s", (fixture['id'],))
            media_queue.cancel_queued(cur, fixture)
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s', (actor[0],))
            for ref in ('ref_a', 'ref_b'):
                cur.execute('INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id) VALUES(%s,%s,%s,%s)',
                            (actor[0], ref, fixture['id'], actor[2]))
        self.decide(actor, card)
        conversation, turn = turns.claim()
        with self.assertRaisesRegex(ValueError, '明确确认'):
            media.submit(actor[0], conversation['lease'], turn['id'], 'reference_analyze', None,
                         {'ref_id': 'ref_b', 'user_confirmed': True})
        accepted = media.submit(actor[0], conversation['lease'], turn['id'], 'reference_analyze', None,
                                {'ref_id': 'ref_a', 'user_confirmed': True})
        self.assertEqual(accepted['status'], 'queued')
        with db.tx() as cur:
            cur.execute('SELECT * FROM turns WHERE id=%s', (turn['id'],)); source = cur.fetchone()
            self.assertFalse(interactions.selection_allows_reference(cur, actor[0], db.ident(), source, ref_id='ref_a'))
            cur.execute('UPDATE interaction_receipts SET is_deleted=1 WHERE conversation_id=%s', (actor[0],))
            self.assertFalse(interactions.selection_allows_reference(cur, actor[0], turn['id'], source, ref_id='ref_a'))

    def test_http_response_reconnect_and_duplicate_receipt(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.interactions import router
        actor = self.actor(); card = self.create(actor)
        app = FastAPI(); app.include_router(router)
        app.dependency_overrides[owner] = lambda: actor[1]
        base = '/api/conversations/' + actor[0] + '/interactions'
        request = {'request_id': db.ident(), 'revision': 1, 'action': 'select', 'selected_ids': ['a']}
        with TestClient(app) as client:
            page = client.get(base)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.json()['items'][0]['id'], card['id'])
            path = base + '/' + card['id'] + '/responses'
            accepted = client.post(path, json=request)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(client.post(path, json=request).json(), accepted.json())
            self.assertEqual(client.post(path, json={**request, 'selected_ids': ['b']}).status_code, 409)
            self.assertEqual(client.get(base).json()['items'][0]['status'], 'answered')
            app.dependency_overrides[owner] = lambda: db.ident()
            self.assertEqual(client.get(base).status_code, 404)

    def test_public_card_never_exposes_frozen_object_reference(self):
        actor = self.actor()
        with db.tx() as cur:
            from shared.research_selection import record_completion
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1',(actor[0],))
            record_completion(cur,cur.fetchone(),{'images':[{'ref_token':'research_img:123456789abc'}]})
            card = interactions.create(cur, actor[0], actor[2], actor[3], {
                'gate_type': 'reference_select', 'title': '图片', 'media_modality': 'image',
                'options': [{'id': 'a', 'label': '图一', 'ref_token': 'research_img:123456789abc'}]},
                workspace=db.fingerprint({}), resolved={'a': {'media': [{'kind': 'image', 'media_type': 'image/png',
                    'name': 'one.png', 'object_ref': {'object_id': 'private-object', 'size': 42}}]}})
        self.assertNotIn('private-object', db.encode(card))
        self.decide(actor, card)
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='interaction' LIMIT 1", (actor[0],))
            self.assertNotIn('private-object', cur.fetchone()['payload'])

    def test_turn_consecutive_clarifications_keep_all_three_selectable(self):
        from api.history import window
        actor = self.actor()
        cards = [self.create(actor, title=t) for t in ('主色', '画幅', '风格')]
        ids = [card['id'] for card in cards]
        group = cards[1]['question_group']
        self.assertEqual(self.create(actor, title='画幅')['id'], ids[1])
        snapshot = window(actor[0], actor[1], tail=True)
        current = snapshot['state']['interactions']
        self.assertEqual([item['id'] for item in current], ids)
        for item, original in zip(current, cards):
            self.assertEqual((item['question_group'], item['member_ids'], item['status']), (group, ids, 'pending'))
            self.assertEqual((item['revision'], item['expires_at']), (original['revision'], original['expires_at']))
        events = [event for event in snapshot['events'] if event['kind'].startswith('interaction.')]
        self.assertEqual([event['kind'] for event in events],
                         ['interaction.required', 'interaction.updated', 'interaction.required',
                          'interaction.updated', 'interaction.updated', 'interaction.required'])
        self.assertEqual([event['payload']['id'] for event in events[-3:]], ids)
        for event in events[-3:]:
            self.assertEqual(event['payload']['member_ids'], ids)
            self.assertEqual(event['payload']['_interaction']['member_ids'], ids)
        self.decide(actor, cards[2])
        with self.assertRaisesRegex(ValueError, '独立问题'):
            self.create(actor, title='第四问')
        self.decide(actor, cards[0], action='decline', selected_ids=[])
        request = db.ident()
        result = self.decide(actor, cards[1], request)
        self.assertEqual(self.decide(actor, cards[1], request), result)
        self.assertFalse(window(actor[0], actor[1], tail=True)['state']['interactions'])
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='interaction' "
                        "ORDER BY sequence_id LIMIT 4", (actor[0],))
            payloads = [db.decode(row['payload']) for row in cur.fetchall()]
        self.assertEqual([x['id'] for x in payloads], [ids[2], ids[0], ids[1]])
        self.assertEqual([x['group_complete'] for x in payloads], [False, False, True])
        self.assertTrue(all(x['question_group'] == group and x['origin_turn_id'] == actor[2] for x in payloads))
        self.assertEqual(payloads[-1]['member_states'], dict(zip(ids, ['declined', 'answered', 'answered'])))

    def test_turn_group_extension_rollback_conflict_and_expiry(self):
        from shared.errors import WorkspaceChanged
        actor = self.actor()
        first = self.create(actor)
        with self.assertRaisesRegex(ValueError, '重复'):
            self.create(actor, description='同一标题，内容已改变')
        with self.assertRaisesRegex(RuntimeError, 'rollback'), db.tx() as cur:
            interactions.create(cur, actor[0], actor[2], actor[3],
                dict(gate_type='clarify_choice', title='另一问题', options=[dict(id='a', label='甲')]),
                workspace=db.fingerprint({}))
            raise RuntimeError('rollback')
        with db.tx() as cur:
            self.assertEqual(interactions.page(cur, actor[0])['items'], [first])
            cur.execute("SELECT kind FROM conversation_events WHERE conversation_id=%s AND ref_type='interaction' LIMIT 2",
                        (actor[0],))
            self.assertEqual([row['kind'] for row in cur.fetchall()], ['interaction.required'])
            cur.execute("UPDATE interaction_gates SET workspace_version=%s WHERE gate_id=%s", ('a'*64, first['id']))
        with self.assertRaises(WorkspaceChanged):
            self.create(actor, title='另一问题')
        with db.tx() as cur:
            cur.execute("UPDATE interaction_gates SET workspace_version=%s,expires_at=NOW(6)-INTERVAL 1 SECOND "
                        "WHERE gate_id=%s", (db.fingerprint({}), first['id']))
        with self.assertRaisesRegex(ValueError, '过期'):
            self.create(actor, title='另一问题')
        self.assertTrue(interactions.expire_one('pending'))
        replacement = self.create(actor, title='另一问题')
        self.assertNotIn('question_group', replacement)
        with db.tx() as cur:
            self.assertEqual(interactions._read(cur, actor[0], first['id'])['state'], 'expired')

    def test_turn_group_racing_publications_replay_and_limit(self):
        actor = self.actor()
        first = self.create(actor, title='第一问')
        barrier = Barrier(4)
        def publish(title):
            barrier.wait(timeout=10)
            return self.create(actor, title=title)['id']
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(publish, ['第二问', '第三问', '第四问', '第二问']))
        self.assertEqual(results[0], results[-1])
        with self.assertRaisesRegex(ValueError, '4'):
            self.create(actor, title='超限问题')
        with db.tx() as cur:
            cards = list(reversed(interactions.page(cur, actor[0])['items']))
            self.assertEqual(len(cards), 4)
            ids = [card['id'] for card in cards]
            self.assertEqual(ids[0], first['id'])
            self.assertEqual(set(ids[1:]), set(results))
            self.assertTrue(all(c['member_ids'] == ids and c['status'] == 'pending' for c in cards))
            cur.execute("EXPLAIN UPDATE interaction_gates FORCE INDEX(uk_interaction_gate) SET content="
                        "JSON_SET(content,'$.question_group',%s,'$.member_ids',CAST(%s AS JSON)) "
                        "WHERE gate_id IN %s AND conversation_id=%s AND turn_id=%s AND workspace_version=%s "
                        "AND state='pending' AND revision=1 AND is_deleted=0 AND expires_at>NOW(6)",
                        (cards[0]['question_group'], db.encode(ids), tuple(ids[:3]), actor[0], actor[2], db.fingerprint({})))
            self.assertEqual(cur.fetchone()['key'], 'uk_interaction_gate')
            interactions.invalidate(cur, actor[0])
        with self.assertRaisesRegex(ValueError, '已处理'):
            self.decide(actor, first)

    def test_turn_mixed_reference_and_text_preserve_owned_selection(self):
        actor = self.actor()
        token = 'research_img:123456789abc'
        with db.tx() as cur:
            from shared.research_selection import record_completion
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1', (actor[0],))
            record_completion(cur, cur.fetchone(), {'images': [dict(ref_token=token)]})
            reference = interactions.create(cur, actor[0], actor[2], actor[3], dict(gate_type='reference_select',
                title='参考图', media_modality='image', options=[dict(id='a', label='参考', ref_token=token)]),
                workspace=db.fingerprint({}), resolved={'a': {'media': [dict(kind='image',
                    object_ref=dict(object_id='private-object', size=42))]}})
        text = self.create(actor, title='画幅')
        self.assertEqual(text['member_ids'], [reference['id'], text['id']])
        self.decide(actor, text)
        with db.tx() as cur:
            row = interactions._read(cur, actor[0], reference['id'])
            self.assertEqual(row['state'], 'pending')
            public = interactions._public(row)
            self.assertNotIn('private-object', db.encode(public))
            self.assertEqual(public['options'], reference['options'])
        self.decide(actor, reference)
        with db.tx() as cur:
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='interaction' "
                        "ORDER BY sequence_id DESC LIMIT 1", (actor[0],))
            payload = db.decode(cur.fetchone()['payload'])
            self.assertTrue(payload['group_complete'])
            self.assertEqual(payload['selected'][0]['ref_token'], token)
            self.assertNotIn('private-object', db.encode(payload))


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(Interactions)
    unittest.main(verbosity=2)
