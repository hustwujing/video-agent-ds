"""Static gates for the single Milvus path and distributed material protocol."""

from pathlib import Path
import re

from shared.runtime_config import OPTIONS
from scripts.render_config_reference import DESCRIPTIONS

ROOT=Path(__file__).resolve().parents[1]


def main():
    assert set(OPTIONS)==set(DESCRIPTIONS)
    assert not (ROOT/'deploy/updream-video-ds-typesense.service').exists()
    assert not (ROOT/'scripts/start_typesense.sh').exists()
    runtime='\n'.join(path.read_text() for path in [ROOT/'shared/material_sync.py',ROOT/'shared/material_search.py',ROOT/'shared/catalog_service.py',ROOT/'experiments/video-agent/core/catalog.py'])
    for legacy in ('Typesense','typesense','FTS5','fts5','materialize(','ensure_revision(','build_catalog'):
        assert legacy not in runtime,legacy
    # The source demo keeps LocalCatalogProvider's deterministic Fit Check
    # ranking, but online recall must be Milvus and must pass only its bounded
    # candidate set into that ranker. It may never scan the local library.
    catalog=(ROOT/'shared/catalog_service.py').read_text()
    assert 'material_search.candidates(' in catalog
    assert 'Results(docs,signals)' in catalog
    assert 'numpy' not in catalog
    assert 'pymilvus' in (ROOT/'requirements.txt').read_text()
    assert not (ROOT/'scripts/backfill_conversation_material_refs.py').exists()
    references=(ROOT/'shared/materials.py').read_text()
    assert 'material_version_usage' in (ROOT/'shared/material_schema.sql').read_text()
    assert 'conversation_material_refs' in references
    assert 'active_references' in references and 'LIMIT %s' in references
    target=(ROOT/'deploy/updream-video-ds-material-indexer.target').read_text()
    assert 'material-indexer@1.service' in target and 'material-indexer@2.service' in target
    service=(ROOT/'deploy/updream-video-ds-material-indexer@.service').read_text()
    assert 'XIAOBAI_SERVICE_UNIT' not in service and 'RUNTIME_DIRECTORY' not in service
    materials=(ROOT/'shared/materials.py').read_text();studio=(ROOT/'api/studio.py').read_text()
    assert not re.search(r'JOIN\s+material_',materials,re.I)
    assert 'pin_runtime_dependencies' in materials and '_pin_dependencies' in materials
    loader=(ROOT/'experiments/video-agent/core/loader.py').read_text()
    assert 'EXACT_MATERIAL_VIEW' in loader and 'material_runtime_dependencies_unavailable' in loader
    owner=(ROOT/'experiments/video-agent/core/owner_exec.py').read_text()
    assert "else:\n            shared_paths.append(EXPERIMENT.parents[1] / \"templates\")" in owner
    assert 'task_id IN (SELECT id FROM' not in studio
    schema=(ROOT/'shared/material_schema.sql').read_text()
    tables=re.findall(r'CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\) ENGINE=',schema,re.S)
    assert tables
    for name,body in tables:
        assert re.search(r'\bid BIGINT NOT NULL AUTO_INCREMENT',body),name
        assert 'PRIMARY KEY (id)' in body or 'PRIMARY KEY(id)' in body,name
        assert all(field in body for field in ('is_deleted','ctime','mtime')),name
    print('PASS: one Milvus retrieval path, two identical indexers, no material joins, normalized material DDL, complete config docs')


if __name__=='__main__':main()
