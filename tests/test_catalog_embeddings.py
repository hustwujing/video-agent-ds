"""No external outbound requests. Exercise pinned configuration and malformed replies."""
import math
import os
import struct
import unittest
from unittest.mock import patch

from catalog_embedding_lab import gateway
from shared import catalog_embeddings as dense


class EmbeddingProtocol(unittest.TestCase):
    def test_zero_budget_does_not_read_credentials(self):
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EMBEDDING_MAX_INPUTS':'0',
                                    'XIAOBAI_LIBRARY_EMBEDDING_KEY_FILE':'/no/such/file'}):
            self.assertIsNone(dense.profile())

    def test_pin_and_credential_rules(self):
        with gateway():
            config=dense.profile()
            with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EMBEDDING_MODEL':'different'}):
                self.assertNotEqual(config.identity,dense.profile().identity)
            for address in ['http://example.invalid/embeddings','https://key@example.invalid/embeddings',
                            'https://example.invalid/embeddings?token=test','https://example.invalid/chat']:
                with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EMBEDDING_URL':address}):
                    with self.assertRaises(ValueError):
                        dense.profile()
            config.key_file.write_text('key\r\nInjected: test')
            with self.assertRaises(ValueError):
                dense.profile()

    def test_replies_must_cover_exact_positions_and_nonzero_finite_vectors(self):
        a={'index':0,'embedding':[3,4]}
        b={'index':1,'embedding':[0.,5.]}
        first,second=dense._decode([b,a],2,2)
        self.assertAlmostEqual(struct.unpack('<ff',first)[0],.6)
        self.assertEqual(struct.unpack('<ff',second),(0.,1.))
        for invalid in [[],[a],[a,a],[a,{**b,'index':True}],[a,{**b,'index':2}],
                        *[[a,{**b,'embedding':v}] for v in ([0,0],[1],[1,True],[1,math.nan],[math.inf,3])]]:
            with self.assertRaises(ValueError):
                dense._decode(invalid,2,2)

    def test_document_text_follows_source_fields_and_size(self):
        self.assertEqual(dense.document_text(dict(title='墨',aliases=['甲','乙'],trigger_scenarios=['写字'],
                                                   summary='古风',tags=['书'],secret='hidden')),
                         '墨 | 甲 乙 | 写字 | 古风 | 书')
        self.assertEqual(len(dense.document_text({'title':'字'*5000})),800)

    def test_input_caps_before_any_ledger_or_external_access(self):
        with gateway() as calls:
            for kind,texts in [('document',['a']*65),('query',['a','b']),('query',['x'*1001]),
                               ('document',['x'*801]),('other',['a'])]:
                with self.assertRaises(ValueError):
                    dense.vectors(dense.profile(),kind,texts,math.inf)
            self.assertEqual(calls,[])
