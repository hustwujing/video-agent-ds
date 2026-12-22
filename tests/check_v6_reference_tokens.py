"""Final reference tokens through real local records, SQL click and task admission.

No external HTTP, model, provider, or production database writes.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from check_v4_interactions import Interactions
from shared import db, interactions, interaction_media, media, media_queue, turns, research_selection, workspace_projection
from shared.objects import digest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import gate_resolver, web_research


from v6_research_hooks import OwnedRedis


class ReferenceTokens(OwnedRedis, unittest.TestCase):
    setUp = Interactions.setUp
    cleanup = Interactions.cleanup
    job = Interactions.job
    actor = Interactions.actor
    decide = Interactions.decide

    def test_actual_producer_resolution_click_and_exact_reference_admission(self):
        actor = self.actor()
        with DirectToolEvidence(self._testMethodName, {
                "conversation_id": actor[0], "turn_id": actor[2]}) as evidence:
            self._exercise_reference(actor, evidence)

    def _exercise_reference(self, actor, evidence):
        refs = ['ref_bv_test', 'ref_dy_test', 'ref_xhs_test', 'ref_opus_test', 'ref_url_test']
        result = web_research._finalize_preview_sheet({'video_candidates': [
            {'ref_id': ref} for ref in refs]})
        options = [{'id': str(index), 'label': ref, 'ref_token': candidate['ref_token']}
                   for index, (ref, candidate) in enumerate(zip(refs, result['video_candidates']))]
        self.assertEqual([row['ref_token'] for row in options], ['research_ref:' + ref for ref in refs])
        spec = {'gate_type': 'reference_select', 'title': '选择参考',
                'media_modality': 'video', 'options': options}
        base = ROOT / '.data/source-migration/tmp'
        base.mkdir(parents=True, exist_ok=True)
        manifest = {}
        with tempfile.TemporaryDirectory(dir=base) as temporary, patch.object(
                web_research, 'RESEARCH_DIR', Path(temporary)):
            for ref in refs:
                (Path(temporary) / (ref + '.json')).write_text(json.dumps({
                    'ref_id': ref, 'title': ref, 'url': 'https://www.bilibili.com/video/BVTEST'}))
                manifest['runs/_research/'+ref+'.json'] = digest(Path(temporary)/(ref+'.json'))
            raw = gate_resolver.resolve_assets(spec, conversation_id=actor[0])
            # Source-only cards make no object-store/network calls.
            resolved = interaction_media.freeze(raw, spec, {}, None)
            for ref in refs:
                with self.assertRaises(ValueError):
                    gate_resolver.resolve_assets({**spec, 'options': [
                        {'id': 'bare', 'label': ref, 'ref_token': ref}]}, conversation_id=actor[0])
            with self.assertRaises(ValueError):
                gate_resolver.resolve_assets({**spec, 'options': [
                    {'id': 'missing', 'label': 'missing', 'ref_token': 'research_ref:ref_missing'}]},
                    conversation_id=actor[0])
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),actor[0]))
            workspace_projection.replace(cur,actor[0],manifest)
            cur.execute('SELECT * FROM media_jobs WHERE conversation_id=%s LIMIT 1', (actor[0],))
            fixture = cur.fetchone()
            research_selection.record_completion(cur, {**fixture, 'kind':'reference_discover'},
                {'mode':'search','requires_user_confirmation':True,'video_candidates':result['video_candidates']})
            card = interactions.create(cur, actor[0], actor[2], actor[3], spec,
                workspace=db.fingerprint(manifest), resolved=resolved)
            cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s", (fixture['id'],))
            media_queue.cancel_queued(cur, fixture)
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s', (actor[0],))
            cur.executemany('INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id) '
                            'VALUES(%s,%s,%s,%s)', [(actor[0], ref, fixture['id'], actor[2]) for ref in refs])
        foreign = (actor[0], db.ident(), *actor[2:])
        with self.assertRaisesRegex(ValueError, '对话不存在'):
            self.decide(foreign, card, selected_ids=['4'])
        request = db.ident()
        receipt = evidence.call('interaction.decide',
            lambda: self.decide(actor, card, request, selected_ids=['4']),
            lambda value: {'result_category': 'accepted', 'result_count': len(value)})
        repeated_receipt = self.decide(actor, card, request, selected_ids=['4'])
        self.assertEqual(receipt, repeated_receipt)
        conversation, turn = turns.claim()
        for ref in refs[:-1]:
            with self.assertRaisesRegex(ValueError, '明确确认'):
                media.submit(actor[0], conversation['lease'], turn['id'], 'reference_analyze', None,
                             {'ref_id': ref, 'user_confirmed': True})
        accepted = evidence.call('media.submit', lambda: media.submit(
            actor[0], conversation['lease'], turn['id'], 'reference_analyze', None,
            {'ref_id': refs[-1], 'user_confirmed': True}),
            lambda value: {'result_category': value['status'], 'submit_count': 1})
        self.assertEqual(accepted['status'], 'queued')
        with db.tx() as cur:
            cur.execute('SELECT * FROM turns WHERE id=%s', (turn['id'],))
            source = cur.fetchone()
            self.assertFalse(interactions.selection_allows_reference(cur, db.ident(), turn['id'], source,
                                                                     ref_id=refs[-1]))
            self.assertFalse(interactions.selection_allows_reference(cur, actor[0], db.ident(), source,
                                                                     ref_id=refs[-1]))
            cur.execute('UPDATE interaction_receipts SET is_deleted=1 WHERE conversation_id=%s', (actor[0],))
            self.assertFalse(interactions.selection_allows_reference(cur, actor[0], turn['id'], source,
                                                                     ref_id=refs[-1]))
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s AND kind=%s LIMIT 3',
                        (actor[0], 'reference_analyze'))
            rows = cur.fetchall()
            self.assertEqual(len(rows), 1)

        def route():
            names = [call['name'] for call in evidence.calls]
            self.assertEqual(names, ['interaction.decide', 'media.submit'])
            return {'matched_count': len(names), 'expected_count': 2}

        def duplicates():
            self.assertEqual(len(rows), 1)
            self.assertEqual(receipt, repeated_receipt)
            return {'submit_count': len(rows), 'expected_count': 1}

        def identity():
            with db.tx() as cur:
                cur.execute('SELECT conversation_id,turn_id,payload FROM media_jobs WHERE id=%s', (rows[0]['id'],))
                job = cur.fetchone()
            self.assertEqual(job['conversation_id'], actor[0])
            self.assertEqual(job['turn_id'], turn['id'])
            self.assertEqual(db.decode(job['payload'])['ref_id'], refs[-1])
            return {'matched_count': 3, 'expected_count': 3}

        evidence.assertion('dedicated_tools_first', route)
        evidence.assertion('no_duplicate_side_effects', duplicates)
        evidence.assertion('original_identity_preserved', identity)


if __name__ == '__main__':
    unittest.main(verbosity=2)
