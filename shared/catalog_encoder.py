"""Frozen corpus features. Queries need neither numpy nor a document corpus."""
import json
import math
import re

from . import catalog_ranking as ranking
from .runtime_config import value

ALGORITHM = 'source-a2c51887-bm25f-concept-stream-lsa-v1'
KINDS = ('blueprint', 'character', 'style', 'editing_preset')
DIMENSIONS = 24


def features(document, *, maximum=None):
    if not isinstance(document, dict) or document.get('entity_type') not in KINDS:
        raise ValueError('Invalid material feature document')
    texts = ranking._doc_field_texts(document)
    extra = str(document.get('default_aspect_ratio') or '')
    maximum = value('LIBRARY_SEMANTIC_FEATURE_BYTES') if maximum is None else maximum
    if sum(len(text.encode()) for text in texts.values()) + len(extra.encode()) > maximum:
        raise ValueError('Material searchable fields exceed semantic feature budget')
    tf, length, head = ranking._compute_doc_bm25_tf(document)
    if len(tf) > 2 * maximum:
        raise ValueError('Material feature token count exceeds budget')
    concepts = ranking._doc_concept_weights(document)
    return {'tf': tf, 'length': length, 'head': head, 'concepts': concepts}


def normalized(vector, residual=0.):
    norm = math.sqrt(sum(number * number for number in vector) + residual * residual)
    return [number / norm for number in vector] if norm > 1e-8 else [0.] * len(vector)


maximal_terms = ranking.maximal_terms


class Frequencies:
    """Lookup view over the frozen vocabulary; no query-sized corpus copy."""
    def __init__(self, encoder, kind):
        self.encoder, self.kind = encoder, kind

    def get(self, token, default=None):
        index = self.encoder.vocabulary.get(token)
        if index is None:
            return default
        count = self.encoder.frequencies[self.kind][index]
        return count if count else default

    def __contains__(self, token):
        return self.get(token) is not None

    def __getitem__(self, token):
        result = self.get(token)
        if result is None:
            raise KeyError(token)
        return result


class Encoder:
    """A vocabulary/projection only; never retains per-document vectors."""
    def __init__(self, model):
        if not isinstance(model, dict) or model.get('algorithm') != ALGORITHM:
            raise ValueError('Unknown catalog encoder protocol')
        vocab = model.get('vocabulary')
        if not isinstance(vocab, list) or len(vocab) > 8192:
            raise ValueError('Invalid catalog vocabulary bound')
        if any(not isinstance(token, str) or not token or len(token.encode()) > 256 for token in vocab):
            raise ValueError('Invalid catalog vocabulary token')
        if len(set(vocab)) != len(vocab):
            raise ValueError('Duplicate catalog vocabulary token')
        self.vocabulary = {token: index for index, token in enumerate(vocab)}
        projection = model.get('projection')
        if not isinstance(projection, list) or len(projection) != len(vocab):
            raise ValueError('Invalid catalog projection shape')
        if any(not isinstance(row, list) or len(row) != DIMENSIONS or
               any(type(number) not in (float, int) or not -1.00001 <= number <= 1.00001
                   for number in row) for row in projection):
            raise ValueError('Invalid catalog projection values')
        counts, frequencies, lengths = model.get('counts'), model.get('frequencies'), model.get('lengths')
        for mapping in (counts, frequencies, lengths):
            if not isinstance(mapping, dict) or set(mapping) != set(KINDS):
                raise ValueError('Invalid corpus statistics kinds')
        for kind in KINDS:
            if type(counts[kind]) is not int or not 0 <= counts[kind] <= 10**9:
                raise ValueError('Invalid corpus count')
            if type(lengths[kind]) not in (int, float) or not 0 <= lengths[kind] <= 10**16:
                raise ValueError('Invalid corpus length')
            df = frequencies[kind]
            if not isinstance(df, list) or len(df) != len(vocab) or any(
                    type(number) is not int or not 0 <= number <= counts[kind] for number in df):
                raise ValueError('Invalid document frequencies')
        self.projection = projection
        self.counts = counts
        self.lengths = lengths
        self.frequencies = frequencies
        self.feature_bytes = model.get('feature_bytes')
        if type(self.feature_bytes) is not int or not 512 <= self.feature_bytes <= 65536:
            raise ValueError('Invalid frozen feature budget')
        self.idf = {kind: [ranking._idf_from_df(counts[kind], df) for df in frequencies[kind]] for kind in KINDS}
        noncharacter_count = sum(count for kind, count in counts.items() if kind != 'character')
        self.query_idf = [ranking._idf_from_df(noncharacter_count,
                          sum(frequencies[kind][index] for kind in KINDS if kind != 'character'))
                          for index in range(len(vocab))]
        self.model = model

    @classmethod
    def from_bytes(cls, raw):
        if len(raw) > value('LIBRARY_SEMANTIC_MODEL_BYTES'):
            raise ValueError('Catalog encoder exceeds byte bound')
        return cls(json.loads(raw))

    def to_bytes(self):
        raw = json.dumps(self.model, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > value('LIBRARY_SEMANTIC_MODEL_BYTES'):
            raise ValueError('Catalog encoder exceeds byte bound')
        return raw

    def project(self, terms):
        result = [0.] * DIMENSIONS
        for index, weight in terms.items():
            for column, coefficient in enumerate(self.projection[index]):
                result[column] += weight * coefficient
        return result

    def document(self, document):
        feature = features(document, maximum=self.feature_bytes)
        kind = document['entity_type']
        tf, length = feature['tf'], feature['length']
        avg_length = self.lengths[kind] / max(1, self.counts[kind])
        denominator = ranking._BM25_K1 * (1-ranking._BM25_B + ranking._BM25_B * length/max(1., avg_length))
        sparse, tfidf = {}, {}
        for token, weight in tf.items():
            index = self.vocabulary.get(token)
            if index is None:
                continue
            idf = self.idf[kind][index]
            sparse[index] = idf * weight * (ranking._BM25_K1+1)/(weight+denominator)
            if len(token) >= 2:
                tfidf[index] = weight * max(.2, idf)
        concept = [feature['concepts'].get(index, 0.) for index in range(ranking._NUM_CONCEPTS)]
        lsa = normalized(self.project(tfidf)) if kind != 'character' else [0.] * DIMENSIONS
        return {'bm25f': sparse, 'concept': normalized(concept), 'lsa': lsa}

    def query(self, query):
        if not isinstance(query, str) or len(query) > 1000:
            raise ValueError('Catalog query exceeds 1000 characters')
        tokens = ranking._tokenize(query)
        maximal = maximal_terms(tokens)
        sparse = {self.vocabulary[token]: 1. for token in maximal if token in self.vocabulary}
        tfidf = {index: self.query_idf[index] for index in sparse}
        norm = math.sqrt(sum(weight**2 for weight in tfidf.values()) +
                         sum(2.2**2 for token in maximal if token not in self.vocabulary))
        lsa = self.project({index: weight/norm for index, weight in tfidf.items()}) if norm > 1e-8 else [0.] * DIMENSIONS
        concepts, residual = ranking._extract_concept_weights(query, include_residual=True)
        concept = normalized([concepts.get(index, 0.) for index in range(ranking._NUM_CONCEPTS)], residual)
        return {'bm25f': sparse, 'concept': concept, 'lsa': lsa}

    def rank(self, query, document, similarities):
        """Source lexical/semantic gates using this collection's statistics."""
        feature = features(document, maximum=self.feature_bytes)
        kind = document['entity_type']
        tokens = ranking._tokenize(query)
        df = Frequencies(self, kind)
        count = max(1, self.counts[kind])
        prepared = {**document, '_bm25_tf':feature['tf'], '_bm25_dl':feature['length'],
                    '_head_tokens':feature['head']}
        lexical = ranking.lexical(query, tokens, set(re.findall(r'[\u4e00-\u9fff]', query)),
            prepared, count, round(self.lengths[kind]/count, 4), df)
        if kind == 'character':
            terms = maximal_terms(tokens)
            weights = {token:ranking._idf_from_df(count, df[token]) for token in terms if token in df}
            query_norm = math.sqrt(sum(weight**2 for weight in weights.values()) +
                                   sum(9. for token in terms if token not in df))
            overlap = sum(weight >= 2. for token, weight in weights.items() if token in feature['tf'])
            doc_norm = math.sqrt(sum((weight*ranking._idf_from_df(count, df.get(token,1)))**2
                                    for token,weight in feature['tf'].items() if len(token)>=2))
            dot = sum(weight**2*feature['tf'].get(token,0.) for token,weight in weights.items())
            cosine = dot/(query_norm*doc_norm) if query_norm*doc_norm > 1e-8 else 0.
            semantic = {'sem_sim':round(cosine,4), 'concept_cos':0., 'lsa_cos':round(cosine,4),
                        'dense_cos':0., 'matched_concepts':[], 'sem_qualified':cosine >= .42 and overlap >= 2}
        else:
            weights, _ = ranking._extract_concept_weights(query, include_residual=True)
            shared = sorted((index for index in weights if index in feature['concepts']),
                            key=lambda index:weights[index]*feature['concepts'][index], reverse=True)
            specific = [index for index in shared if ranking._CONCEPT_KEYS[index] not in ranking._GENERIC_SINGLE_CONCEPTS]
            concept = max(0., float(similarities.get('concept',0.)))
            lsa = max(0., float(similarities.get('lsa',0.)))
            local = .78*concept+.22*lsa if concept>0 else .5*lsa
            similarity = max(local,.96*concept)
            if kind == 'blueprint':
                qualified = ((len(shared)>=2 and bool(specific) and concept>=.42) or
                             (bool(specific) and concept>=.56) or
                             (bool(specific) and concept>=.34 and lsa>=.30))
            else:
                qualified = ((bool(specific) and concept>=.38) or
                             (len(shared)>=2 and concept>=.44) or lsa>=.45)
            semantic = {'sem_sim':round(similarity,4), 'concept_cos':round(concept,4),
                        'lsa_cos':round(lsa,4), 'dense_cos':0.,
                        'matched_concepts':[ranking._CONCEPT_LABELS[index] for index in shared[:3]],
                        'has_non_generic':bool(specific), 'sem_qualified':qualified}
        dense = max(0.,min(1.,float(similarities.get('dense',0.))))
        if dense:
            semantic['dense_cos'] = round(dense,4)
            semantic['sem_sim'] = max(semantic['sem_sim'],semantic['dense_cos'])
            threshold = {'character':.62,'blueprint':.60}.get(kind,.55)
            semantic['sem_qualified'] |= dense >= threshold
        return {'lexical':lexical, 'semantic':semantic}
