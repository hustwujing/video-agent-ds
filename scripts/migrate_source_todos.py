"""Offline TODOs schema migration; stopped writers and verified backup are required."""
import argparse
import json
from pathlib import Path

from shared import maintenance
from scripts import migrate_agent_settings as settings
from scripts.convert_storyboard_settings import Converter, preserved_columns
from scripts import convert_media_workspace
from scripts import convert_reference_dispatch
from scripts import convert_catalog_selection
from scripts import convert_design_reviews


TABLES = (*settings.TABLES, 'material_embedding_budget', 'material_embedding_inputs', 'approvals', 'research_selection_groups', 'director_context_state', 'reference_analysis_dispatches', 'catalog_character_selections', 'design_review_states', 'scriptwriter_tasks', 'scriptwriter_operations', 'storyboard_tasks',
          'video_analysis_tasks', 'video_analysis_operations', 'material_search_index_builds')
STORYBOARD_SETTINGS = ("effective_settings JSON NULL COMMENT '创建时冻结的模型与提示词快照；历史无请求证据不得猜测' AFTER session_ref")
INDEX_ENCODER = ("encoder_ref JSON DEFAULT NULL COMMENT '随物理索引冻结的不可变共享编码器对象引用' AFTER base_revision")
RESEARCH_STATE = "state VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending' COMMENT "
RESEARCH_STATE_OLD = RESEARCH_STATE + "'pending/selected/skipped/replaced'"
RESEARCH_STATE_NEW = RESEARCH_STATE + "'available/pending/selected/skipped/replaced'"


def apply():
    # Check all existing settings and child tables together before any DDL.
    settings.install_tables(TABLES, appended_columns={'storyboard_tasks': STORYBOARD_SETTINGS,
                                                      'material_search_index_builds': INDEX_ENCODER},
        appended_indexes={'approvals':"ix_approval_run_status (conversation_id,run_id,is_deleted,status,pk_id) COMMENT '按对话和项目查询审批状态'"},
        modified_columns={'research_selection_groups':(RESEARCH_STATE_OLD,RESEARCH_STATE_NEW)})
    settings.initialize_policies()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-dir', type=Path, required=True)
    args = parser.parse_args()
    with maintenance.offline():
        backup = maintenance.snapshot(args.backup_dir)
        convert_reference_dispatch.mark('building')
        convert_catalog_selection.mark('building')
        convert_design_reviews.mark('building')
        before = maintenance.data_fingerprints()
        before.pop('database_maintenance', None)
        convert_media_workspace.preflight()
        apply()
        after = maintenance.data_fingerprints(columns={name: row['columns'] for name, row in before.items()},
            order_by={name: row['order'] for name, row in before.items()})
        if before != after:
            raise RuntimeError('Original data changed; keep writers stopped and retain the verified backup')
        columns = preserved_columns(after)
        columns.pop('reference_analysis_dispatches',None)
        columns.pop('catalog_character_selections',None)
        columns.pop('design_review_states',None)
        columns['media_jobs'] = [column for column in columns['media_jobs'] if column != 'payload']
        columns['research_selection_groups'] = [column for column in columns['research_selection_groups'] if column != 'state']
        order = {name: row['order'] for name, row in after.items()}
        facts = maintenance.data_fingerprints(columns=columns, order_by=order)
        conversion = Converter().run()
        media_conversion = convert_media_workspace.convert()
        dispatch_conversion = convert_reference_dispatch.run()
        catalog_conversion = convert_catalog_selection.run()
        design_conversion = convert_design_reviews.run()
        if facts != maintenance.data_fingerprints(columns=columns, order_by=order):
            raise RuntimeError('Original request facts changed; keep writers stopped and retain the verified backup')
        convert_reference_dispatch.mark('ready')
        convert_catalog_selection.mark('ready')
        convert_design_reviews.mark('ready')
        (args.backup_dir / 'source-todos-migration.json').write_text(json.dumps({
            'original_data_preserved': True, 'backup_sha256': backup['file_sha256'],
            'tables': TABLES, 'storyboard_conversion': conversion, 'media_workspace_conversion': media_conversion,
            'reference_dispatch_conversion':dispatch_conversion,'catalog_selection_conversion':catalog_conversion,
            'design_review_conversion':design_conversion}) + '\n')
    print('Settings and writer schema verified; full protocol release verification remains required')


if __name__ == '__main__':
    main()
