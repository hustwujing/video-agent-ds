"""Private plan snapshot checks. Local data only, no SQL or network."""
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from shared import db, direct_snapshot as codec
from shared.credit_pricing import CreditPolicy
from shared.direct_batch import Batch, compile_batch
from shared.direct_inputs import InputScope, LoadedInput
from shared.direct_plan import Plan
from shared.objects import WORKSPACE
from test_direct_media_adapters import adapter, intents, PNG, PROFILES


def plan(name='openai-image', *, edit=False):
    sample = next(i for i in intents(name) if bool(i.reference_png) == edit)
    owner, cid = uuid4().hex, uuid4().hex
    return Plan(owner_id=owner, conversation_id=cid, run_id='run1', target='a', revision=9,
                route=adapter(name).route, selection_revision=5, intent=replace(sample, reference_png=None),
                policy=CreditPolicy(unit_weight='3.001001', minimum=0, reference_weight=int(edit)), ttl_seconds=120)


def loaded(original):
    scope = InputScope.from_parent({'owner_id': original.owner_id, 'id': original.conversation_id},
                                   owner_id=original.owner_id, conversation_id=original.conversation_id)
    digest = sha256(PNG).hexdigest()
    bound = scope.asset(dict(conversation_id=original.conversation_id, id=uuid4().hex,
                             media_type='image/png', object_ref=dict(size=len(PNG), sha256=digest)), kind='image')
    return LoadedInput(bound, PNG, digest, 'image/png')


def rehash(snapshot):
    snapshot.pop('sha256', None)
    snapshot['sha256'] = db.fingerprint(snapshot)


class Snapshot(unittest.TestCase):
    def test_video_rejection_identity_preserved_in_authorized_snapshot(self):
        original = plan('ark-video')
        compiled = original.compile()
        key = compiled.quote.video_policy_key
        self.assertRegex(key, r'^[0-9a-f]{64}$')
        alias = replace(original, revision=10, selection_revision=7,
                        route=replace(original.route, ref=replace(original.route.ref, version='v2')))
        for candidate in (original, alias):
            quote = candidate.compile().quote
            self.assertEqual(quote.video_policy_key, key)
            snapshot = codec.encode([candidate])
            _, recovered = codec.recover_one(snapshot, expected_quote_digest=compile_batch([candidate]).quote_digest,
                                             target=candidate.target)
            self.assertEqual(quote, recovered.quote)
        self.assertNotEqual(alias.compile().quote.quote_digest, compiled.quote.quote_digest)
        for changed in (replace(alias, target='other'), replace(alias, run_id='other'),
                        replace(alias, intent=replace(alias.intent, prompt='Changed prompt'))):
            self.assertNotEqual(changed.compile().quote.video_policy_key, key)
        self.assertIsNone(plan().compile().quote.video_policy_key)

    def test_missing_unknown_fields_sensitive_content_and_oversize(self):
        first = plan()
        for prompt in ('https://private.invalid/image?k=123', 'Authorization: Bearer fake', 'api_key=example',
                       'data:image/png;base64,AAAA', 'x'*4097):
            with self.assertRaises(ValueError):
                codec.encode([replace(first, intent=replace(first.intent, prompt=prompt))])
        body = codec.encode([first])
        for change in (lambda d: d.update(version=True), lambda d: d.update(external_url='private'),
                       lambda d: d['route'].update(secret='private'), lambda d: d.pop('selection_revision'),
                       lambda d: d['profiles'][0]['intent'].update(reference_png='bad'),
                       lambda d: d['profiles'][0]['intent'].update(prompt='x'*300000),
                       lambda d: d['plans'][0].update(ttl_seconds=True),
                       lambda d: d['plans'].extend([d['plans'][0]]*100)):
            altered = deepcopy(body)
            change(altered)
            rehash(altered)
            with self.assertRaises(ValueError):
                codec.decode(altered)
        with patch.dict(os.environ, XIAOBAI_GENERATION_INPUT_MAX_BYTES='1024'):
            with self.assertRaises(ValueError):
                codec.encode([replace(first, intent=replace(first.intent, prompt='x'*1500))])

    def test_original_approval_rejects_rehashed_price_scope_route_and_prompt_changes(self):
        first = plan()
        body = codec.encode([first])
        for change in (lambda d: d.update(owner_id=uuid4().hex), lambda d: d.update(revision=11),
                       lambda d: d['plans'][0].update(ttl_seconds=1),
                       lambda d: d['profiles'][0]['policy'].update(unit_weight=100),
                       lambda d: d['profiles'][0]['intent'].update(prompt='changed'),
                       lambda d: d['route'].update(price_version='changed'),
                       lambda d: d['route'].update(account_scope='other'),
                       lambda d: d['route']['reconciliation'].update(evidence_id='other')):
            altered = deepcopy(body)
            change(altered)
            rehash(altered)
            with self.assertRaises(ValueError):
                codec.decode(altered)
        body['sha256'] = '0'*64
        with self.assertRaises(ValueError):
            codec.decode(body)
        another = codec.encode([replace(first, ttl_seconds=22)])
        with self.assertRaises(ValueError):
            codec.decode(another, expected_quote_digest=body['quote_digest'])

    def test_reference_reauthorization_requires_original_identity_and_bytes(self):
        for name in ('openai-image', 'ark-image'):
            first = plan(name, edit=True)
            raw = loaded(first)
            first = replace(first, reference=raw)
            body = codec.encode([first])
            self.assertNotIn('reference_png', db.encode(body))
            self.assertNotIn('object_ref', db.encode(body))
            selectors = codec.reference_identities(body, expected_quote_digest=body['quote_digest'])
            self.assertEqual(selectors, {'a': raw.identity()})
            for refs in (None, {}, {'b': raw}, {'a': loaded(first)}, {'a': replace(raw, data=b'wrong')}):
                with self.assertRaises(ValueError):
                    codec.decode(body, references=refs)
            self.assertEqual(codec.decode(body, references={'a': raw}), (first,))
            body['plans'][0]['reference']['asset_id'] = uuid4().hex
            rehash(body)
            with self.assertRaises(ValueError):
                codec.reference_identities(body, expected_quote_digest=body['quote_digest'])

    def test_take_and_reference_selectors_never_archive_object_keys(self):
        first = plan(edit=True)
        path = 'runs/run1/generated/d1_v1.png'
        digest = sha256(PNG).hexdigest()
        manifest = {path: dict(sha256=digest, size=len(PNG))}
        scope = InputScope.from_parent(dict(owner_id=first.owner_id, id=first.conversation_id, workspace=manifest),
                                       owner_id=first.owner_id, conversation_id=first.conversation_id)
        original = dict(local_path=WORKSPACE + '/' + path)
        state = dict(run_id='run1', design_image_stage=[dict(design_id='d1', ref_images=[original],
                    takes=[dict(original, take_id='d1_v1', version=1)])])
        for bound in (scope.take(state, run_id='run1', kind='image', item_id='d1', take_id='d1_v1', version=1),
                      scope.reference(state, run_id='run1', kind='image', item_id='d1', stage='design_image_stage')):
            ref = LoadedInput(bound, PNG, digest, 'image/png')
            approved = replace(first, reference=ref)
            snapshot = codec.encode([approved])
            self.assertNotIn(path, db.encode(snapshot))
            self.assertEqual(codec.decode(snapshot, references={'a': ref}), (approved,))
            selectors = codec.reference_identities(snapshot, expected_quote_digest=snapshot['quote_digest'])
            selectors['a']['version'] = 'changed'
            self.assertEqual(snapshot['plans'][0]['reference'], ref.identity())
            snapshot['plans'][0]['reference']['local_path'] = path
            rehash(snapshot)
            with self.assertRaises(ValueError):
                codec.decode(snapshot, references={'a': ref})

    def test_only_selected_original_is_needed_and_compiled(self):
        for name in ('openai-image', 'ark-image'):
            base = plan(name, edit=True)
            a = replace(base, reference=loaded(base))
            b = replace(base, target='b', reference=loaded(base))
            batch = compile_batch([a, b])
            body = codec.encode([b, a])
            auth = dict(expected_quote_digest=batch.quote_digest)
            with patch.object(Plan, 'compile', autospec=True, side_effect=Plan.compile) as compile_one:
                self.assertEqual(codec.batch_manifest(body, **auth), batch)
                empty, compiled = codec.recover_one(body, target='b', **auth)
                compile_one.assert_not_called()
                self.assertEqual(empty, replace(b, reference=None))
                self.assertIsNone(compiled.intent.reference_png)
                self.assertEqual(compiled.item.reference_images, 1)
                self.assertEqual(compiled.quote, batch.quotes[1])
                self.assertEqual(compiled.units, batch.amounts[1])
                self.assertEqual(codec.decode_one(body, target='b', reference=b.reference, **auth), b)
                compile_one.assert_called_once_with(b)
            with self.assertRaises(ValueError):
                empty.compile()
            for bad in (None, a.reference, replace(b.reference, data=b'wrong'),
                        replace(b.reference, data=PNG[:-1] + b'1'), replace(b.reference, bound=None)):
                with self.assertRaises(ValueError):
                    codec.decode_one(body, target='b', reference=bad, **auth)
            for target in ('absent', 'B', None):
                with self.assertRaises(ValueError):
                    codec.recover_one(body, target=target, **auth)

    def test_no_cross_target_metadata_drift_or_missing_authority(self):
        base = plan(edit=True)
        edited = replace(base, target='b', reference=loaded(base))
        text = replace(base, intent=next(intents('openai-image')))
        snapshot = codec.encode([text, edited])
        auth = dict(expected_quote_digest=snapshot['quote_digest'])
        self.assertEqual(codec.decode_one(snapshot, target='a', **auth), text)
        with self.assertRaises(ValueError):
            codec.decode_one(snapshot, target='a', reference=edited.reference, **auth)
        for change in (lambda d: d['profiles'][1]['policy'].update(reference_weight=2),
                       lambda d: d['plans'][1]['reference'].update(sha256='0'*64),
                       lambda d: d['plans'][1]['reference'].update(owner_id=uuid4().hex),
                       lambda d: d['plans'][1].update(reference=None),
                       lambda d: d['route']['adapter'].update(role='video'),
                       lambda d: d['direct_batch']['items'][1].__setitem__(2, '1'*64)):
            other = deepcopy(snapshot)
            change(other)
            rehash(other)
            with self.assertRaises(ValueError):
                codec.decode_one(other, target='a', **auth)
            with self.assertRaises(ValueError):
                codec.batch_manifest(other, **auth)
        for value in (None, '0'*64, True):
            with self.assertRaises(ValueError):
                codec.batch_manifest(snapshot, expected_quote_digest=value)

    def test_coherent_forgery_with_false_amount_or_fee_terms_rejected(self):
        base = plan(edit=True)
        approved = replace(base, reference=loaded(base))
        snapshot = codec.encode([approved])
        batch = compile_batch([approved])
        # Recompute all public hashes as though an upstream writer had
        # incorrectly omitted the reference surcharge from the original total.
        quote, item = batch.quotes[0], batch.items[0]
        amount = batch.units - 10000
        digest = db.fingerprint(['direct-quote-v1', quote.scope_digest, asdict(quote.route),
                                 quote.selection_revision, asdict(item), amount])
        altered = Batch(batch.owner_id, batch.conversation_id, batch.run_id, batch.revision,
                        (item,), (replace(quote, quote_digest=digest),), (amount,))
        snapshot.update(direct_batch=altered.scope()['direct_batch'], quote_digest=altered.quote_digest)
        rehash(snapshot)
        with self.assertRaises(ValueError):
            codec.batch_manifest(snapshot, expected_quote_digest=altered.quote_digest)
        snapshot = codec.encode([approved])
        snapshot['direct_batch']['items'][0][2] = 'e'*64
        bad = db.fingerprint(['direct-batch-v1', batch.owner_id, batch.conversation_id, batch.run_id,
                              batch.domain, list(batch.targets), snapshot['direct_batch']])
        snapshot['quote_digest'] = bad
        rehash(snapshot)
        with self.assertRaises(ValueError):
            codec.batch_manifest(snapshot, expected_quote_digest=bad)

    def test_malformed_non_json_and_cycles_denied(self):
        snapshot = codec.encode([plan()])
        cyclic = []
        cyclic.append(cyclic)
        for bad in (b'private', 1.5, cyclic, [0] * 101, -10**30, 'x' * 65537):
            with self.assertRaises(ValueError):
                codec.decode(dict(snapshot, version=bad))

    def test_all_routes_roundtrip_without_current_settings(self):
        for name in PROFILES:
            first = plan(name)
            second = replace(first, target='b', ttl_seconds=50)
            expected = compile_batch((first, second))
            snapshot = codec.encode([second, first])
            self.assertEqual(snapshot, codec.encode((first, second)))
            self.assertEqual(snapshot['quote_digest'], expected.quote_digest)
            with patch.dict(os.environ, XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1',
                            XIAOBAI_GENERATION_INPUT_MAX_BYTES='1024'):
                restored = codec.decode(json.loads(json.dumps(snapshot)), expected_quote_digest=expected.quote_digest)
            self.assertEqual(codec.batch_manifest(snapshot, expected_quote_digest=expected.quote_digest), expected)
            self.assertEqual(codec.recover_one(snapshot, expected_quote_digest=expected.quote_digest, target='b'),
                             (second, second.compile()))
            self.assertEqual(restored, (first, second))
            self.assertEqual(compile_batch(restored), expected)
            self.assertEqual(restored[0].compile(), first.compile())

    def test_hundred_common_intents_share_one_profile(self):
        first = plan('ark-image')
        inputs = [replace(first, target='target'+str(i)) for i in range(100)]
        snapshot = codec.encode(inputs)
        self.assertEqual(len(snapshot['profiles']), 1)
        self.assertLess(len(db.encode(snapshot).encode()), 65536)
        expected = compile_batch(inputs)
        self.assertEqual(compile_batch(codec.decode(snapshot)), expected)
        with patch.dict(os.environ, XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1',
                        XIAOBAI_GENERATION_SCOPE_MAX_BYTES='4096'):
            self.assertEqual(codec.batch_manifest(snapshot, expected_quote_digest=expected.quote_digest), expected)
            self.assertEqual(codec.decode_one(snapshot, expected_quote_digest=expected.quote_digest, target='target2'),
                             inputs[2])
