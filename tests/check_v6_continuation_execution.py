"""V6 continuation safety at the direct boundary.

An implicit tail-frame dependency is unsupported. Reject the chain before
pricing, run only the independently approved shots, then verify the original
Take and actual frame offline. Never upload a derived frame as a new input.
"""
from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import Mock

from direct_batch_evidence import DirectBatchCase, Response, db, run_sql
import check_direct_director as director
import check_direct_publication as publication
from core import media_ops
from scripts.real_machine_hooks import DirectToolEvidence
from shared import (direct_execution, direct_story, generation_scope, run_state,
                    video_continuation, workspace)


class ContinuationExecution(DirectBatchCase):
    for method in ('arrange', 'publish', 'approve', 'tools'):
        locals()[method] = getattr(director.Director, method)
    files = publication.Publication.files

    def reject_chain(self, state, files, ids):
        old = deepcopy((state, files))
        price = Mock(side_effect=AssertionError('priced an unsupported continuation'))
        with self.assertRaises(ValueError):
            direct_story.build(state, files, self.root, run_id='run', phase='batch', shot_ids=ids,
                               owner_id=self.uid, conversation_id=self.cid, route=self.route,
                               policy_for=price, ttl_seconds=120)
        price.assert_not_called()
        self.assertEqual((state, files), old)
        return True

    def prepare(self):
        self.arrange('video')
        self.role = 'video'
        self.route, = [r for r in self.routes.values() if r.ref.route_id == 'ark-video']
        shots = self.data['video_shots']
        shots.extend([dict(deepcopy(shots[0]), shot_id='z'),
                      dict(deepcopy(shots[0]), shot_id='child', continue_from_shot='s'),
                      dict(deepcopy(shots[0]), shot_id='next', continue_from_shot='child')])
        self.publish()
        self.targets = ['s', 'z']
        self.selection['shot_ids'] = self.targets
        self.reject_chain(self.data, self.files(), ['s', 'z', 'child', 'next'])
        self.approve()
        self.jid = self.tools().call('run_generation', self.generate)['job_id']
        self.assertEqual(self.tools().call('run_generation', self.generate)['job_id'], self.jid)
        self.assertEqual(self.inspect(), ('queued', 0, 20000, 80000))
        self.posts, self.polls, self.leases, self.events = [], [], [], []
        self.transport = director.fake({})
        self.transport.send.side_effect = self.send
        self.raw = director.generated('mp4', '864x496', frames=97)
        director.response(self.download, self.raw, 'video/mp4')

    async def send(self, route, request):
        self.assertEqual(route, self.route)
        rows = await run_sql(self.rows)
        if request.method == 'POST':
            target, = [t for t, row in rows.items() if row['state'] == 'submitting']
            self.assertEqual(target, self.targets[len(self.posts)])
            self.assertEqual([c['type'] for c in json.loads(request.body)['content']], ['text'])
            self.posts.append(target)
            body = dict(id='original-' + target)
        else:
            task = request.path.split('/')[-1]
            target = task.removeprefix('original-')
            self.assertEqual((request.method, task), ('GET', rows[target]['task_id']))
            self.assertEqual(rows[target]['state'], 'accepted')
            self.polls.append(target)
            if self.mode == 'during' and target == 's':
                await run_sql(self.cancel)
            if ((self.mode == 'pending' and target == 's') or
                    (self.mode == 'recover' and target == 'z' and self.polls.count('z') == 1)):
                body = dict(id=task, status='running')
            else:
                body = dict(id=task, status='succeeded', content=dict(video_url=director.URL+'&target='+target))
        return Response(200, json.dumps(body).encode())

    def review(self, *, full):
        files = self.files()
        path = self.root/'review.json'
        self.store.get(files['runs/run/run_state.json'], path)
        state = run_state.read(path)
        self.assertEqual(self.result()['plan_update'], 'attached')
        self.assertEqual(self.result()['delivered'], self.targets)
        self.assertEqual(self.inspect(), ('completed', 2, 20000, 0))
        shots, parents = video_continuation.graph(state['video_shots'])
        self.assertEqual(parents, {'child':'s', 'next':'child'})
        for target in ('child', 'next'):
            self.assertFalse(shots[target].get('takes'))
            self.assertFalse(shots[target].get('continuation_binding'))
        for target in self.targets:
            original = video_continuation.selected_take(shots[target])
            self.assertEqual(original['task_id'], direct_execution.request_key(self.jid, target))
            self.assertEqual(original['media_job_id'], self.jid)
            self.assertEqual(len(shots[target]['takes']), 1)
            self.assertIsNone(original['result_url'])
        key, = workspace.video_names(self.root, files, state, 's')
        ref = files[key]
        self.assertEqual(ref, dict(sha256=hashlib.sha256(self.raw).hexdigest(), size=len(self.raw)))
        source = self.root/'source.mp4'
        self.store.get(ref, source)
        self.assertEqual(source.read_bytes(), self.raw)
        frozen = generation_scope.freeze(generation_scope.prepare(state, files, self.root),
                                         'video', 'batch', ['child'])
        changed = {**files, key:dict(ref, sha256='0'*64)}
        self.assertFalse(generation_scope.matches(generation_scope.prepare(state, changed, self.root), frozen))
        self.reject_chain(state, files, ['child'])
        if full:
            image = self.root/'frame.png'
            info = media_ops.extract_tail_frame(source, image)
            self.assertEqual((info['width'], info['height']), (864, 496))
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            binding = dict(media_job_id=self.jid, version=1, source_shot_id='s',
                           source_take=video_continuation.selected_take(shots['s']),
                           source_sha256=ref['sha256'], tail_sha256=digest, tail_offset_sec=.08)
            checked = video_continuation.receipt_binding(binding, self.jid)
            self.assertEqual(checked['tail_sha256'], digest)
            self.assertEqual(checked['source_sha256'], ref['sha256'])
            self.assertEqual(checked['source_take']['task_id'], direct_execution.request_key(self.jid, 's'))
            # A local tail does not grant permission to submit a child.
            shots['child']['continuation_binding'] = binding
            self.reject_chain(state, files, ['child'])
        return True

    def missing_local_source(self, *, full):
        with db.tx() as cur:
            cur.execute('SELECT object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 LIMIT 2',
                        (self.cid,))
            row, = cur.fetchall()
        local = self.root/'cache.mp4'
        self.store.get(db.decode(row['object_ref']), local)
        if full:
            image = self.root/'cache.png'
            media_ops.extract_tail_frame(local, image)
            image.unlink()
        local.unlink()
        self.assertFalse(local.exists())
        self.assertEqual(self.rows()['z']['state'], 'accepted')

    def exercise(self, mode='success', *, full=False, takeover=False):
        self.prepare()
        self.mode = mode
        pending = mode == 'pending'
        recovery = mode == 'recover'
        expected_queries = ['s', 'z'] + (['s'] if pending else ['z'] if recovery else [])
        downloads = 1 if pending else 2
        replay = takeover or mode == 'success'
        steps = 2 + len(expected_queries) + downloads + int(replay)
        identity = dict(job_id=self.jid, conversation_id=self.cid)
        with DirectToolEvidence(self._testMethodName, identity) as self.trace:
            self.call('direct_story.build', lambda:self.reject_chain(
                self.data, self.files(), ['s', 'z', 'child', 'next']))
            first = self.dispatch()
            self.dispatch()
            self.round()
            self.dispatch()
            if recovery:
                self.missing_local_source(full=full)
                self.dispatch()
            elif mode == 'after':
                self.cancel()
            self.dispatch()
            if pending:
                self.assertEqual(self.inspect(), ('running', 1, 20000, 40000))
                self.assertEqual(self.rows()['s']['state'], 'accepted')
                self.assertTrue(self.download.await_args.args[0].endswith('target=z'))
            else:
                if mode in ('after', 'during'):
                    self.assertIn('无法取消', self.result()['message'])
                if replay:
                    before = self.files(), self.inspect()
                    self.dispatch(stale=first)
                    self.assertEqual((self.files(), self.inspect()), before)
                self.call('workspace.video_names', lambda:self.review(full=full))

            def route():
                operations = ['direct_story.build'] + ['direct_dispatch.execute'] * steps
                if not pending:
                    operations.append('workspace.video_names')
                self.assertEqual([c['name'] for c in self.trace.calls], operations)
                self.cli.assert_not_called()
                self.assertEqual(self.polls, expected_queries)
                return dict(result_count=len(self.trace.calls), expected_count=len(operations))

            def duplicates():
                self.assertEqual(self.posts, self.targets)
                self.assertEqual(self.download.await_count, downloads)
                self.assertEqual(self.transport.send.await_count, 2+len(expected_queries))
                with db.tx() as cur:
                    cur.execute('SELECT target FROM credit_transactions WHERE owner_id=%s AND order_key=%s '
                                "AND kind='settle' ORDER BY target LIMIT 3", (self.uid,'direct.'+self.aid))
                    self.assertEqual([row['target'] for row in cur.fetchall()], ['z'] if pending else self.targets)
                return dict(submit_count=2, resource_count=downloads)

            def identities():
                rows = self.rows()
                self.assertEqual(set(rows), set(self.targets))
                for target, row in rows.items():
                    self.assertEqual(row['task_id'], 'original-'+target)
                    self.assertEqual(row['conversation_id'], self.cid)
                    self.assertEqual(row['request_key'], direct_execution.request_key(self.jid, target))
                    self.assertEqual(row['state'], 'accepted' if pending and target == 's' else 'completed')
                return dict(matched_count=len(rows), expected_count=2)

            self.trace.assertion('dedicated_tools_first', route)
            self.trace.assertion('no_duplicate_side_effects', duplicates)
            self.trace.assertion('original_identity_preserved', identities)

    def test_chain_uses_original_task_takes_and_replay_never_resubmits(self):
        self.exercise()

    def test_full_size_tail_keeps_exact_file_binding_and_replay_never_resubmits(self):
        self.exercise(full=True)

    def test_full_size_tail_recovery_keeps_original_source_receipt(self):
        self.exercise('recover', full=True)

    def test_full_size_tail_cancel_before_dependent_submit_prevents_upload(self):
        self.exercise('after', full=True)

    def test_pending_source_blocks_dependents_but_independent_shot_completes(self):
        self.exercise('pending')

    def test_recovery_uses_original_receipt_even_when_source_take_unavailable(self):
        self.exercise('recover')

    def test_cancel_after_source_completion_stops_dependent_submission_and_upload(self):
        self.exercise('after')

    def test_cancel_while_source_running_late_completion_never_schedules_dependent(self):
        self.exercise('during')

    def test_cancelled_continuation_stays_closed_after_lease_takeover(self):
        self.exercise('during', takeover=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
