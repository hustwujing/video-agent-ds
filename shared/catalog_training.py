"""SQLite-spooled, blockwise LSA training; no full document matrix in memory."""
import json
from pathlib import Path
import sqlite3

from .catalog_encoder import ALGORITHM, DIMENSIONS, KINDS, Encoder, features
from .runtime_config import value


class Spool:
    def __init__(self, path):
        self.path = Path(path)
        self.connection = sqlite3.connect(path)
        try:
            self._initialize()
        except BaseException:
            self.connection.close()
            raise

    def _initialize(self):
        self.connection.execute('PRAGMA cache_size=-8192')
        self.connection.execute('PRAGMA mmap_size=0')
        self.connection.execute('PRAGMA temp_store=FILE')
        self.connection.execute('PRAGMA journal_mode=OFF')
        page_size = self.connection.execute('PRAGMA page_size').fetchone()[0]
        maximum = value('LIBRARY_SEMANTIC_STAGING_BYTES') // page_size
        if self.connection.execute('PRAGMA page_count').fetchone()[0] > maximum:
            raise ValueError('Catalog training spool exceeds disk budget')
        self.connection.execute(f'PRAGMA max_page_count={maximum}')
        self.connection.executescript('''
            CREATE TABLE IF NOT EXISTS semantic_rows(
                id INTEGER PRIMARY KEY, doc_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, tf TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS semantic_terms(
                kind TEXT NOT NULL, token TEXT NOT NULL, df INTEGER NOT NULL, PRIMARY KEY(kind,token));
            CREATE INDEX IF NOT EXISTS semantic_terms_frequency ON semantic_terms(kind,df DESC,token);
            CREATE TABLE IF NOT EXISTS semantic_counts(
                kind TEXT PRIMARY KEY, n INTEGER NOT NULL, length REAL NOT NULL);
        ''')

    def add(self, document):
        feature = features(document)
        kind = document['entity_type']
        key = kind + ':' + str(document['id'])
        self.connection.execute('INSERT INTO semantic_rows(doc_key,kind,tf) VALUES (?,?,?)',
                                (key, kind, json.dumps(feature['tf'], ensure_ascii=False, separators=(',', ':'))))
        self.connection.execute('INSERT INTO semantic_counts(kind,n,length) VALUES (?,1,?) '
            'ON CONFLICT(kind) DO UPDATE SET n=n+1,length=length+excluded.length', (kind, feature['length']))
        # Global frequencies rank the bounded vocabulary; per-kind statistics
        # preserve the source's BM25F and TF-IDF weighting.
        self.connection.executemany('INSERT INTO semantic_terms(kind,token,df) VALUES (?,?,1) '
            'ON CONFLICT(kind,token) DO UPDATE SET df=df+1',
            ((scope, token) for token in feature['tf'] if len(token.encode()) <= 256
             for scope in (kind, 'all')))

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()

    def initial_model(self):
        self.commit()
        vocab = sorted(row[0] for row in self.connection.execute(
            "SELECT token FROM semantic_terms WHERE kind='all' ORDER BY df DESC,token LIMIT ?",
            (value('LIBRARY_SEMANTIC_VOCAB_LIMIT'),)))
        counts = {kind: 0 for kind in KINDS}
        lengths = {kind: 0. for kind in KINDS}
        for kind, count, length in self.connection.execute('SELECT kind,n,length FROM semantic_counts LIMIT 5'):
            if kind not in KINDS:
                raise ValueError('Unexpected corpus entity kind')
            counts[kind], lengths[kind] = count, length
        frequencies = {kind: [0] * len(vocab) for kind in KINDS}
        for start in range(0, len(vocab), 128):
            part = vocab[start:start+128]
            index = {token: start+i for i, token in enumerate(part)}
            for kind in KINDS:
                rows = self.connection.execute('SELECT token,df FROM semantic_terms WHERE kind=? AND token IN (' +
                    ','.join('?' for _ in part) + ')', (kind, *part))
                for token, count in rows:
                    frequencies[kind][index[token]] = count
        return {'algorithm': ALGORITHM, 'feature_bytes':value('LIBRARY_SEMANTIC_FEATURE_BYTES'),
                'vocabulary': vocab, 'counts': counts, 'lengths': lengths,
                'frequencies': frequencies, 'projection': [[0.] * DIMENSIONS for _ in vocab],
                'training': {'passes': value('LIBRARY_SEMANTIC_PASSES'), 'seed': 20261219}}

    def blocks(self, encoder, np):
        after = 0
        size = value('LIBRARY_SEMANTIC_BATCH_SIZE')
        while True:
            rows = self.connection.execute("SELECT id,kind,tf FROM semantic_rows WHERE id>? ORDER BY id LIMIT ?",
                                           (after, size)).fetchall()
            if not rows:
                return
            after = rows[-1][0]
            block = np.zeros((len(rows), len(encoder.vocabulary)), dtype=np.float64)
            for row_index, (_, kind, raw) in enumerate(rows):
                if kind == 'character':
                    continue
                for token, weight in json.loads(raw).items():
                    index = encoder.vocabulary.get(token)
                    if index is not None and len(token) >= 2:
                        block[row_index, index] = weight * max(.2, encoder.idf[kind][index])
            norms = np.linalg.norm(block, axis=1, keepdims=True)
            yield block / np.maximum(norms, 1e-8)

    def train(self):
        # Imported only in the short-lived training process, never API/DSH.
        import numpy as np
        model = self.initial_model()
        encoder = Encoder(model)
        width = len(encoder.vocabulary)
        if not width:
            return encoder
        # Oversample twice the retained rank so near-degenerate themes do not
        # depend on a narrow random subspace. Memory stays vocabulary × 48.
        rank = min(width, DIMENSIONS*2)
        random = np.random.default_rng(20261219)
        basis, _ = np.linalg.qr(random.normal(size=(width, rank)), mode='reduced')
        for _ in range(value('LIBRARY_SEMANTIC_PASSES')):
            accumulated = np.zeros((width, rank), dtype=np.float64)
            for block in self.blocks(encoder, np):
                accumulated += block.T @ (block @ basis)
            basis, _ = np.linalg.qr(accumulated, mode='reduced')
        covariance = np.zeros((rank, rank), dtype=np.float64)
        for block in self.blocks(encoder, np):
            projected = block @ basis
            covariance += projected.T @ projected
        eigenvalues, eigenvectors = np.linalg.eigh(covariance)
        selected = [index for index in np.argsort(eigenvalues)[::-1] if eigenvalues[index] > 1e-10][:DIMENSIONS]
        projection = np.zeros((width, DIMENSIONS), dtype=np.float64)
        if selected:
            projection[:, :len(selected)] = basis @ eigenvectors[:, selected]
            # Canonical column signs keep artifact hashes deterministic.
            for column in range(len(selected)):
                pivot = np.argmax(np.abs(projection[:, column]))
                if projection[pivot, column] < 0:
                    projection[:, column] *= -1
        model['projection'] = projection.tolist()
        model['training']['rank'] = len(selected)
        return Encoder(model)


def main():
    import ctypes
    import os
    import resource
    import signal
    import sys

    parent, path, output = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise RuntimeError('Cannot arm catalog training parent-death guard')
    if os.getppid() != parent:
        return
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (value('LIBRARY_SEMANTIC_STAGING_BYTES'),) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    spool = Spool(path)
    try:
        raw = spool.train().to_bytes()
        with output.open('xb') as stream:
            stream.write(raw)
        print(json.dumps({'bytes': len(raw)}), flush=True)
    finally:
        spool.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        from .error_diagnostics import boundary_error
        print(json.dumps({'boundary': boundary_error(error)}), flush=True)
        raise SystemExit(1) from None
