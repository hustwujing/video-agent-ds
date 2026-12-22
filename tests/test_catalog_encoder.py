"""Exact small-corpus SVD comparison and frozen encoder/resource contracts."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import catalog_ranking as ranking
from shared.catalog_encoder import Encoder, features, maximal_terms
from shared.catalog_training import Spool
from shared.runtime_config import value
from shared.catalog_results import Results


class CatalogEncoder(unittest.TestCase):
    def fixture(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        spool = Spool(Path(folder) / 'training.sqlite')
        self.addCleanup(spool.close)
        return spool

    def docs(self):
        return [
            {'entity_type':'blueprint','id':'a','title':'森林散步','tags':['自然','清新'],'summary':'两人穿过树林，停下看花。'},
            {'entity_type':'blueprint','id':'b','title':'街头追逐','tags':['动作','都市'],'summary':'两人跑过街道，镜头快速切换。'},
            {'entity_type':'blueprint','id':'c','title':'办公室对话','tags':['对话','写实'],'summary':'两个人在桌边聊天，镜头推近。'},
            {'entity_type':'blueprint','id':'d','title':'校园日常','tags':['对话','日常'],'summary':'两个人走进教室，停下聊天。'},
            {'entity_type':'character','id':'hero','title':'老师','aliases':['teacher'],'summary':'蓝色长发的女老师。'},
        ]

    def train(self):
        spool = self.fixture()
        for doc in self.docs():spool.add(doc)
        return spool, spool.train()

    def test_character_confidence_requires_specific_evidence(self):
        _, encoder = self.train()
        doc = dict(self.docs()[-1], summary='可爱动漫少女，蓝色长发')
        for query, expected in [('', 'weak'), ('AI可爱动漫少女', 'weak'), ('蓝色长发', 'medium'),
                                ('TEACHER', 'high'), ('HERO', 'high')]:
            with self.subTest(query=query):
                signals = encoder.rank(query, doc, {'dense': .99})
                result = Results([doc], {('character', 'hero'): signals}).search(query)
                self.assertEqual(result['results'][0]['match_confidence'], expected)
                if expected == 'weak':
                    self.assertEqual(result['character_hints'], [])

    def test_dense_thresholds_keep_original_semantic_gates(self):
        _,encoder=self.train()
        for kind,threshold in [('character',.62),('blueprint',.60),('style',.55),('editing_preset',.55)]:
            doc={'entity_type':kind,'id':'irrelevant','title':'墨砚'}
            below=encoder.rank('天鹅座',doc,{'dense':threshold-.00001})['semantic']
            exact=encoder.rank('天鹅座',doc,{'dense':threshold})['semantic']
            self.assertFalse(below['sem_qualified'])
            self.assertTrue(exact['sem_qualified'])
            self.assertEqual(exact['dense_cos'],threshold)

    def test_streamed_small_corpus_projection_matches_full_source_svd(self):
        import numpy as np
        spool, encoder = self.train()
        matrix = np.concatenate(list(spool.blocks(encoder, np)), axis=0)
        u, s, _ = np.linalg.svd(matrix, full_matrices=False)
        selected = s > 1e-5
        expected = u[:,selected] * s[selected]
        expected /= np.maximum(np.linalg.norm(expected, axis=1, keepdims=True), 1e-8)
        actual = np.asarray([encoder.document(doc)['lsa'] for doc in self.docs()])
        np.testing.assert_allclose(actual @ actual.T, expected @ expected.T, atol=1e-7)
        self.assertLessEqual(max(block.shape[0] for block in spool.blocks(encoder,np)), value('LIBRARY_SEMANTIC_BATCH_SIZE'))

    def test_frozen_round_trip_and_incremental_document_use_same_axes(self):
        _, encoder = self.train()
        raw = encoder.to_bytes()
        restored = Encoder.from_bytes(raw)
        increment = {'entity_type':'blueprint','id':'new','title':'森林里的老师','summary':'在树林中散步。'}
        self.assertEqual(encoder.document(increment), restored.document(increment))
        self.assertEqual(encoder.query('森林散步'), restored.query('森林散步'))
        self.assertEqual(encoder.to_bytes(), raw)
        self.assertNotIn('semantic_rows', raw.decode())
        self.assertNotIn('老师。', raw.decode())

    def test_features_preserve_field_weights_and_exclude_negative_boundaries(self):
        high = features({'entity_type':'blueprint','id':'a','title':'apple'})
        low = features({'entity_type':'blueprint','id':'b','summary':'apple','negative_boundaries':['banana']})
        self.assertGreater(high['tf']['apple'], low['tf']['apple'])
        self.assertNotIn('banana', low['tf'])
        self.assertEqual(high['tf']['apple'], ranking._BM25_FIELD_WEIGHTS['title'])

    def test_noisy_query_residual_prevents_false_high_semantic_similarity(self):
        _, encoder = self.train()
        direct = encoder.query('温馨治愈')
        noisy = encoder.query('温馨治愈量子粒子星系发动机保险精算建筑招标')
        self.assertGreater(sum(number**2 for number in direct['concept']), sum(number**2 for number in noisy['concept']))
        self.assertEqual(encoder.document(self.docs()[-1])['lsa'], [0.]*24)

    def test_empty_corpus_and_feature_limits(self):
        empty = self.fixture().train()
        self.assertEqual(empty.query('空文档')['lsa'], [0.]*24)
        with self.assertRaises(ValueError):empty.query('啊'*1001)
        with self.assertRaises(ValueError):features({'entity_type':'blueprint','title':'a'*(value('LIBRARY_SEMANTIC_FEATURE_BYTES')+1)})
        with self.assertRaises(ValueError):Encoder.from_bytes(b'x'*(value('LIBRARY_SEMANTIC_MODEL_BYTES')+1))

    def test_maximal_tokens_match_source_pairwise_definition(self):
        queries = ['二次元校园日常', 'forest cafe teacher teach', '蓝色长发的老师', 'appleapp apple app leapp']
        for query in queries:
            tokens = ranking._tokenize(query)
            expected = sorted(token for token in tokens if len(token)>=2 and not any(token!=other and token in other for other in tokens))
            self.assertEqual(maximal_terms(tokens), expected)

    def test_corrupt_projection_cannot_reinterpret_existing_vectors(self):
        _, encoder = self.train()
        for wrong in ('unknown', float('nan'), 2.0):
            model = json.loads(encoder.to_bytes())
            if wrong == 'unknown':model['algorithm'] = wrong
            else:model['projection'][0][0] = wrong
            with self.assertRaises(ValueError):Encoder(model)

    def ranked(self, encoder, documents, query, kinds=None, **kwargs):
        vectors=encoder.query(query)
        signals={}
        for doc in documents:
            encoded=encoder.document(doc)
            similarities={key:sum(a*b for a,b in zip(vectors[key],encoded[key])) for key in ('concept','lsa')}
            signals[(doc['entity_type'],doc['id'])]=encoder.rank(query,doc,similarities)
        return Results(documents,signals).search(query,kinds,**kwargs)

    def test_semantic_gates_keep_synonyms_and_reject_unrelated_high_recall_score(self):
        documents=[
            {'entity_type':'blueprint','id':'argument','title':'办公室质问','summary':'打工人当面对质，愤怒互怼。'},
            {'entity_type':'blueprint','id':'rain','title':'雨中告白','summary':'浪漫唯美，情侣追爱。'},
            {'entity_type':'character','id':'person','title':'普通角色','_milvus_score':999.},
        ]
        spool=self.fixture()
        for doc in documents:spool.add(doc)
        encoder=spool.train()
        reply=self.ranked(encoder,documents,'社畜向甲方讨说法',['blueprint'])
        self.assertEqual(reply['results'][0]['id'],'argument')
        self.assertTrue(any('语义' in reason for reason in reply['results'][0]['match_reasons']))
        self.assertEqual(self.ranked(encoder,documents,'量子发动机保险精算建筑招标')['results'],[])

    def test_alias_boundaries_typo_and_browse_slots_and_page(self):
        documents=[
            {'entity_type':'character','id':'a','title':'琴','aliases':['JeanGunnhildr']},
            {'entity_type':'character','id':'b','title':'魈'},
            {'entity_type':'blueprint','id':'c','title':'镜头测试','_slots_summary':[
                {'slot_id':'actor','layer_kind':'primary_cast','role_name':'主演'}]},
        ]
        spool=self.fixture()
        for doc in documents:spool.add(doc)
        encoder=spool.train()
        self.assertEqual(self.ranked(encoder,documents,'让琴来演',['character'])['results'],[])
        for query in ('琴','请让「琴」来演','JeanGunnhildx'):
            self.assertEqual(self.ranked(encoder,documents,query,['character'])['results'][0]['id'],'a')
        first=self.ranked(encoder,documents,'',['character'],top_k=1)
        second=self.ranked(encoder,documents,'',['character'],top_k=1,offset=1)
        self.assertNotEqual(first['results'][0]['id'],second['results'][0]['id'])
        row=self.ranked(encoder,documents,'',['blueprint'])['results'][0]
        self.assertEqual(row['slots'],[{'slot_id':'actor','layer_kind':'primary_cast','role_name':'主演'}])

    def test_rank_statistics_do_not_depend_on_returned_candidate_subset(self):
        spool,encoder=self.train()
        docs=self.docs()
        query='森林散步'
        vectors=encoder.query(query)
        encoded=encoder.document(docs[0])
        similarities={key:sum(a*b for a,b in zip(vectors[key],encoded[key])) for key in ('concept','lsa')}
        before=encoder.rank(query,docs[0],similarities)
        self.ranked(encoder,docs,query)
        self.ranked(encoder,[docs[0]],query)
        self.assertEqual(encoder.rank(query,docs[0],similarities),before)

    def test_runtime_feature_budget_change_does_not_reinterpret_active_encoder(self):
        _,encoder=self.train()
        doc={'entity_type':'blueprint','id':'large','title':'森林','summary':'散步'*150}
        before=encoder.document(doc)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SEMANTIC_FEATURE_BYTES':'512'}):
            with self.assertRaises(ValueError):features(doc)
            self.assertEqual(encoder.document(doc),before)

    def test_larger_corpus_streaming_approximation_error_against_exact_svd(self):
        import numpy as np
        rng=np.random.default_rng(714)
        documents=[]
        # 120 documents, 40 themes plus shared filler: rank exceeds 24, so this
        # exercises approximation rather than the exact small-rank case above.
        for index in range(120):
            theme=index%40
            words=[f'theme{theme}part{j}' for j in range(5)]
            words += [f'background{j}' for j in rng.choice(24,size=3,replace=False)]
            documents.append({'entity_type':'blueprint','id':str(index),'title':words[0],
                              'summary':' '.join(words[1:])})
        spool=self.fixture()
        for doc in documents:spool.add(doc)
        encoder=spool.train()
        matrix=np.concatenate(list(spool.blocks(encoder,np)),axis=0)
        u,s,_=np.linalg.svd(matrix,full_matrices=False)
        expected=u[:,:24]*s[:24]
        expected/=np.maximum(np.linalg.norm(expected,axis=1,keepdims=True),1e-8)
        actual=np.asarray([encoder.document(doc)['lsa'] for doc in documents])
        error=float(np.sqrt(np.mean((actual@actual.T-expected@expected.T)**2)))
        self.assertLess(error,.12)
        sims=actual@actual.T
        np.fill_diagonal(sims,-1)
        recall=sum(int(np.argmax(sims[index]))%40==index%40 for index in range(120))/120
        self.assertGreaterEqual(recall,.90)


if __name__ == '__main__':unittest.main()
