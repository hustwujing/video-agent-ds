"""Offline checks of the direct host-to-adapter handoff for one approved batch."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from shared import db, direct_execution, direct_snapshot
from shared.direct_batch import compile_batch
from test_direct_media_adapters import adapter
from test_direct_snapshot import plan, rehash


class GenerationChannel(unittest.TestCase):
    def setUp(self):
        first = plan('ark-image')
        self.plans = [replace(first, target=key, intent=replace(first.intent, prompt=key+'原'*2000))
                      for key in ('c', 'b', 'a')]
        self.approved = compile_batch(self.plans).quote_digest
        self.body = direct_snapshot.encode(self.plans)

    def prepare(self, target, *, body=None):
        original = direct_snapshot.decode_one(self.body if body is None else body,
                                              expected_quote_digest=self.approved, target=target)
        return adapter('ark-image').prepare(original.compile().intent)

    def test_concurrent_images_over_one_private_snapshot(self):
        saved = db.encode(self.body)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.prepare, (p.target for p in self.plans), timeout=10))
        self.assertEqual([json.loads(r.body)['prompt'] for r in results], [p.intent.prompt for p in self.plans])
        self.assertEqual(saved, db.encode(self.body))

    def test_job_item_route_and_namespace_are_bound(self):
        batch = direct_snapshot.batch_manifest(self.body, expected_quote_digest=self.approved)
        job = 'a'*32
        options = dict(approval_id='b'*32, job_id=job, order_key='direct.'+job, lease='c'*32)
        execution = batch.execution('a', **options)
        self.assertEqual(execution.request, direct_execution.request_key(job, 'a'))
        self.assertEqual(execution.request, replace(execution, lease='d'*32).request)
        self.assertNotEqual(execution.request, replace(execution, job_id='d'*32).request)
        self.assertNotEqual(execution.request, batch.execution('b', **options).request)
        with self.assertRaises(ValueError):
            self.prepare('outside')
        for change in (lambda d: d.update(owner_id='e'*32), lambda d: d.update(conversation_id='f'*32),
                       lambda d: d['route']['ref'].update(version='different'),
                       lambda d: d['plans'][0].update(profile=d['plans'][1]['profile']),
                       lambda d: d['plans'][0].update(prefix='other')):
            body = deepcopy(self.body)
            change(body)
            rehash(body)
            with self.assertRaises(ValueError):
                self.prepare('a', body=body)

    def test_truncated_plan_cannot_contaminate_other_targets(self):
        raw = db.encode(self.body).encode()
        with self.assertRaises(ValueError):
            self.prepare('a', body=db.decode(raw[:-1]))
        partial = db.decode(raw)
        partial['plans'].pop()
        with self.assertRaises(ValueError):
            self.prepare('a', body=partial)
        self.assertEqual(json.loads(self.prepare('b').body)['prompt'], self.plans[1].intent.prompt)

    def test_snapshot_bound_checked_before_serialization(self):
        self.body['profiles'][0]['intent']['prompt'] = 'x'*4097
        with patch.object(db, 'encode', side_effect=AssertionError('serialized oversized snapshot')):
            with self.assertRaises(ValueError):
                self.prepare('a')
