"""Offline checks at the private plan and outbound protocol boundary."""
from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from shared import db, direct_snapshot
from shared.direct_batch import compile_batch
from test_direct_media_adapters import adapter
from test_direct_snapshot import loaded, plan, rehash


class GenerationInputs(unittest.TestCase):
    def setUp(self):
        original = plan('ark-image')
        self.first = replace(original, intent=replace(original.intent, prompt='老师穿蓝衣，纯色背景。'))
        self.approved = compile_batch([self.first]).quote_digest

    def restore(self, body):
        return direct_snapshot.decode_one(body, expected_quote_digest=self.approved, target=self.first.target)

    def test_exact_wire_input_survives_changed_plan_and_parameters(self):
        body = direct_snapshot.encode([self.first])
        wire = adapter('ark-image').prepare(self.first.intent)
        edited = replace(self.first, intent=replace(self.first.intent, prompt='later edit'))
        with self.assertRaises(ValueError):
            self.restore(direct_snapshot.encode([edited]))
        restored = self.restore(db.decode(db.encode(body)))
        self.assertEqual(restored, self.first)
        self.assertEqual(adapter('ark-image').prepare(restored.compile().intent), wire)
        self.assertEqual(json.loads(wire.body)['prompt'], '老师穿蓝衣，纯色背景。')
        self.assertEqual(json.loads(wire.body)['size'], self.first.intent.resolution)

    def test_freeze_is_content_addressed_and_separates_original_bytes(self):
        first = plan('ark-image', edit=True)
        first = replace(first, reference=loaded(first))
        approved = compile_batch([first]).quote_digest
        body = direct_snapshot.encode([first])
        self.assertEqual(body, direct_snapshot.encode([deepcopy(first)]))
        self.assertEqual(body['plans'][0]['reference'], first.reference.identity())
        self.assertNotIn('reference_png', db.encode(body))
        self.assertNotIn('base64', db.encode(body))
        args = dict(expected_quote_digest=approved, target=first.target)
        metadata, recovered = direct_snapshot.recover_one(body, **args)
        self.assertIsNone(metadata.reference)
        self.assertEqual(recovered.quote, first.compile().quote)
        data = first.reference.data
        for changed in (None, loaded(first), replace(first.reference, data=data[:-1] + b'x')):
            with self.assertRaises(ValueError):
                direct_snapshot.decode_one(body, reference=changed, **args)
        restored = direct_snapshot.decode_one(body, reference=first.reference, **args)
        self.assertEqual(restored.compile().intent.reference_png, data)

    def test_invalid_or_oversized_input_rejected_before_transfer(self):
        for value in ('x'*4097, 'https://example.invalid/file', 'data:image/png;base64,AA=='):
            with self.assertRaises(ValueError):
                direct_snapshot.encode([replace(self.first, intent=replace(self.first.intent, prompt=value))])
        for field in ('params', 'command', 'url'):
            body = direct_snapshot.encode([self.first])
            body['plans'][0][field] = 'unexpected'
            rehash(body)
            with self.assertRaises(ValueError):
                self.restore(body)

    def test_interrupted_preparation_does_not_mutate_approved_snapshot(self):
        body = direct_snapshot.encode([self.first])
        saved = db.encode(body)
        with patch('shared.direct_media.DirectMediaAdapter.prepare', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.restore(body)
        self.assertEqual(db.encode(body), saved)
        self.assertEqual(self.restore(body), self.first)

    def test_lowered_creation_limit_still_reads_exact_old_input_and_rejects_corruption(self):
        self.first = replace(self.first, intent=replace(self.first.intent, prompt='原'*1500))
        self.approved = compile_batch([self.first]).quote_digest
        body = direct_snapshot.encode([self.first])
        with patch.dict('os.environ', XIAOBAI_GENERATION_INPUT_MAX_BYTES='1024'):
            with self.assertRaises(ValueError):
                direct_snapshot.encode([self.first])
            self.assertEqual(self.restore(body), self.first)
            body['profiles'][0]['intent']['prompt'] = '改'
            with self.assertRaises(ValueError):
                self.restore(body)
            rehash(body)
            with self.assertRaises(ValueError):
                self.restore(body)
