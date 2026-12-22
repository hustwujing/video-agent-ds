"""Dependency safety on the direct protocol, using a disposable SQL ledger.

The director must resolve a design dependency to a specific delivered asset and
obtain another approval. A dynamic design token cannot authorize a future edit.
Historical selectors identify the risks, not a promise of legacy DAG scheduling.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest
from unittest.mock import Mock

import check_direct_batch as batch
from check_direct_execution import ROOT, isolated_schema, prepare, takeover, tx
from scripts.real_machine_hooks import DirectToolEvidence
from shared import credit_ledger, db, direct_execution as host, generation_scope as scope
from shared.direct_media import Result
from shared.errors import OperationError
from test_direct_story import build, state


class ImageDependencies(unittest.TestCase):
    bind = batch.BatchSqlChecks.bind

    def setUp(self):
        self.enterContext(isolated_schema())
        batch.BatchSqlChecks.setUp(self)
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())

    def exercise(self, *, repair=False, resume=False, blocked=None, explicit=False,
                 external=False, self_edit=False, sibling_first=False):
        data = state()
        parent = data['design_image_stage'][0]
        parent['design_id'] = 'parent'
        child = dict(parent, design_id='child')
        if explicit:
            child['depends_on_design_ids'] = ['parent']
        else:
            child['ref_images'] = [dict(stage_ref='design:parent')]
        old, new = db.ident(), db.ident()
        if repair:
            parent.update(status='pending_repair', active_take_index=0, selected_take_version=1,
                          takes=[dict(version=1,asset_id=old)])
        if self_edit:
            parent.update(ref_images=[dict(asset_id=old)], require_source_refs=True)
            self.assertFalse(scope.dependencies(parent))
            self.assertEqual(build(data, phase='repair', shot_ids=['parent']).asset_ids, {'parent':old})
        sibling = dict(parent, design_id='sibling', ref_images=[], require_source_refs=False)
        data['design_image_stage'].extend([child, sibling])
        self.assertEqual(set(scope.dependencies(child)), {'parent'})
        compiled = scope.prepare(data, {})
        external_scope = scope.freeze(compiled, 'image', 'design', ['child'])
        combined = scope.freeze(compiled, 'image', 'design', ['child','parent'])
        policy = Mock(side_effect=AssertionError('a dynamic dependency was priced'))
        with self.assertRaises(ValueError):
            build(data, shot_ids=['child'] if external else ['parent','child'], policy_for=policy)
        policy.assert_not_called()

        first, second = batch.plans()
        first = replace(first, target='parent')
        second = replace(second, target='sibling')
        self.bind([first,second])
        parent_job, sibling_job = self.a, self.b
        trace = self.enterContext(DirectToolEvidence(self._testMethodName, dict(job_id=parent_job.job_id)))

        def claims():
            start = Barrier(2,timeout=5)

            def intent(e):
                start.wait()
                with tx() as cur:
                    return prepare(cur,e)

            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(intent, (parent_job, sibling_job)))

        attempts = trace.call('direct.intent', claims,
            lambda items: dict(result_category='reserved', result_count=sum(a.fresh for a in items)))
        self.assertTrue(all(a.fresh for a in attempts))
        if resume:
            with tx() as cur:
                current = takeover(cur,parent_job)
                sibling_job = replace(sibling_job,lease=current.lease)
                self.assertFalse(prepare(cur,sibling_job).fresh)
                self.assertFalse(prepare(cur,current).fresh)
            with self.assertRaises(db.LeaseLost), tx() as cur:
                host.settle(cur,parent_job,evidence='stale')
            parent_job = current

        def deliver(e, ref):
            with tx() as cur:
                host.observe(cur,e,Result('succeeded',artifact=b'owned'),result_ref=ref)
                publication = host.Delivery(ref, db.fingerprint(ref), 1)
                self.assertTrue(host.settle(cur,e,evidence=ref,deliver=publication).can_publish)
                self.assertFalse(host.settle(cur,e,evidence=ref,deliver=publication).can_publish)
                return publication

        def publish_sibling():
            trace.call('direct.publish_sibling', lambda: deliver(sibling_job, db.ident()),
                       lambda r: dict(result_category='published',result_count=r.quantity))

        if sibling_first:
            publish_sibling()
        if blocked:
            with tx() as cur:
                host.observe(cur, parent_job, Result(blocked))
                if blocked == 'unknown':
                    self.assertFalse(prepare(cur,parent_job).fresh)
                    self.assertFalse(host.settle(cur,parent_job,evidence='waiting').posted)
                    cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND target=%s",
                                (parent_job.owner_id,parent_job.target))
                self.assertTrue(host.settle(cur,parent_job,evidence='unavailable').posted)
            self.assertTrue(scope.matches(scope.prepare(data, {}),external_scope))
            policy.assert_not_called()
        else:
            if not sibling_first:
                with tx() as cur:
                    self.assertGreater(credit_ledger.balance(cur,parent_job.owner_id)['frozen_units'],0)
            published = trace.call('direct.publish_parent', lambda: deliver(parent_job,new),
                                   lambda p: dict(result_category='published',result_count=p.quantity))
            parent.update(status='completed', active_take_index=int(repair),selected_take_version=1+int(repair))
            parent.setdefault('takes',[]).append(dict(asset_id=published.result_ref, version=1+int(repair)))
            if repair:
                self.assertEqual(parent['takes'][0]['asset_id'],old)
            prepared = scope.prepare(data,{})
            self.assertTrue(scope.matches(prepared,combined))
            self.assertFalse(scope.matches(prepared,external_scope))
            child.pop('depends_on_design_ids',None)
            if not explicit:
                child['ref_images'] = [dict(asset_id=parent['takes'][parent['active_take_index']]['asset_id'])]
            story = trace.call('direct.quote_child', lambda: build(data,shot_ids=['child']),
                lambda s: dict(result_category='preview', result_count=len(s.plans)))
            self.assertEqual(story.asset_ids, {} if explicit else {'child':new})
            self.assertEqual(story.plans[0].intent.mode, 'text_to_image' if explicit else 'edit_image')
        if not sibling_first:
            publish_sibling()

        def identity():
            with tx() as cur:
                cur.execute('SELECT item_id,request_key,state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 3',
                            (parent_job.job_id,))
                rows = cur.fetchall()
                self.assertEqual([(r['item_id'],r['request_key']) for r in rows],
                                 [(e.target,e.request) for e in (parent_job,sibling_job)])
                self.assertEqual([r['state'] for r in rows], [blocked or 'completed', 'completed'])
            return dict(matched_count=len(rows))

        def ordering():
            calls = [c['name'] for c in trace.calls]
            self.assertEqual(calls[0],'direct.intent')
            if blocked:
                self.assertNotIn('direct.quote_child',calls)
            else:
                self.assertLess(calls.index('direct.publish_parent'),calls.index('direct.quote_child'))
            return dict(matched_count=len(calls))

        def ledger():
            with tx() as cur:
                account = credit_ledger.balance(cur,parent_job.owner_id)
                self.assertEqual(account['frozen_units'], 0)
                self.assertEqual(account['available_units'],39999 if blocked else 29998)
            return dict(submit_count=len({a.submission_trace for a in attempts}))

        trace.assertion('dedicated_tools_first', ordering)
        trace.assertion('original_identity_preserved', identity)
        trace.assertion('no_duplicate_side_effects', ledger)

    def test_terminal_error_survives_pause_and_reclaim_with_slow_failed_sibling(self):
        self.exercise(resume=True, blocked='rejected')

    def test_siblings_overlap_and_dependent_uses_committed_parent(self):
        self.exercise(sibling_first=True)

    def test_self_repair_uses_previous_take_but_child_requires_new_take(self):
        self.exercise(repair=True, self_edit=True)

    def test_media_reclaim_runs_child_while_sibling_remains_pending(self):
        self.exercise(resume=True)

    def test_media_reclaim_uses_only_new_repair_take_while_sibling_remains_pending(self):
        self.exercise(repair=True,resume=True)

    def test_repair_child_starts_after_new_parent_commit_while_unrelated_sibling_waits(self):
        self.exercise(repair=True)

    def test_explicit_dependency_orders_execution_without_image_reference(self):
        self.exercise(explicit=True)

    def test_failed_parent_keeps_successful_sibling_and_blocks_child(self):
        self.exercise(blocked='rejected',sibling_first=True)

    def test_unknown_parent_keeps_original_ledger_and_blocks_child(self):
        self.exercise(blocked='unknown',sibling_first=True)

    def test_external_unfinished_dependency_cannot_expand_paid_scope(self):
        self.exercise(external=True,blocked='rejected')

    def test_repair_waits_for_new_parent_take_and_preserves_old_take(self):
        self.exercise(repair=True,sibling_first=True)

    def test_legacy_image_releases_worker_between_original_task_queries(self):
        # Synchronous image routes have no provider polling id. Recover the
        # original request and expire it without issuing another generation.
        self.exercise(resume=True,blocked='unknown',sibling_first=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
