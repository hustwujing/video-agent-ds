"""Bind the explicitly prepared offline corpus for source algorithm regressions.

The source tests assumed a repository-wide, auto-adapted catalog. DS accepts only
strict, exact material views. The external fixture records source candidates and
immutable V5 package origins separately; it is never a production fallback.
"""
import json

from core.loader import TEMPLATES_ROOT
from shared import library_paths


def bind_exact_algorithm_fixture(test):
    marker=TEMPLATES_ROOT/'.v6-regression-fixture.json'
    if not marker.is_file():
        raise RuntimeError('Requires explicitly prepared V6 exact algorithm fixture; see deploy/V6_MATERIALS.md')
    if marker.stat().st_size>1024*1024:
        raise ValueError('Algorithm fixture provenance exceeds byte bound')
    provenance=json.loads(marker.read_text())
    if not provenance.get('blueprints') or provenance.get('exact_dafeiyu',{}).get('compile')!='passed':
        raise ValueError('Algorithm fixture provenance is incomplete')
    test.enterContext(library_paths.bound(TEMPLATES_ROOT))
