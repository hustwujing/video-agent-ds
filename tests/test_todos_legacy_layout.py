"""Accept exact ALTER history without equating different keys or column contracts."""
import unittest

from scripts.migrate_agent_settings import matches_layout


class LegacyLayout(unittest.TestCase):
    def test_only_the_original_pre_v3_archive_can_bypass_new_review_projection(self):
        from scripts.convert_design_reviews import preserved_archive
        original = {'schema_version': 'video_agent.run_state/v1'}
        self.assertTrue(preserved_archive(original))
        for changed in ({}, {'schema_version': 'video_agent.run_state/v6'},
                        {**original, 'plan_version': 0}, {**original, 'plan_version': 1},
                        {**original, 'shooting_ruleset': ''}, {**original, 'shooting_ruleset': 'current'}):
            self.assertFalse(preserved_archive(changed))

    def test_approval_variant_requires_all_known_differences_together(self):
        pk = "  `pk_id` bigint NOT NULL AUTO_INCREMENT"
        consumed = "  `consumed_job_id` char(32) DEFAULT NULL COMMENT '一次消费绑定的原媒体任务',\n"
        key = "  `dedupe_key` char(64) NOT NULL"
        primary = "  PRIMARY KEY (`pk_id`),"
        canonical = (pk + " COMMENT '无业务意义聚簇主键',\n" + consumed
                     + key + " COMMENT '同一确认请求的幂等业务键',\n" + primary)
        legacy = pk + ',\n' + key + ',\n' + consumed + primary
        self.assertTrue(matches_layout('approvals', canonical, canonical))
        self.assertTrue(matches_layout('approvals', legacy, canonical))
        for drift in (legacy.replace('char(32)', 'char(64)'), legacy.replace(' NOT NULL', ''),
                      legacy.replace('原媒体任务', '未知来源'), legacy.replace(consumed, ''),
                      canonical.replace(" COMMENT '无业务意义聚簇主键'", '')):
            self.assertFalse(matches_layout('approvals', drift, canonical))
        self.assertFalse(matches_layout('other', legacy, canonical))

    def test_index_declaration_order_does_not_change_key_order(self):
        a = "  KEY `idx_material_build_retired` (`state`,`is_deleted`,`retired_at`,`id`)"
        b = "  KEY `idx_material_search_build_mtime` (`mtime`,`id`)"
        canonical, legacy = a + ',\n' + b, b + ',\n' + a
        table = 'material_search_index_builds'
        self.assertTrue(matches_layout(table, legacy, canonical))
        for drift in (legacy.replace('`mtime`,`id`', '`id`,`mtime`'), legacy.replace('`state`,', ''),
                      legacy + ',\n' + b, legacy.replace('retired_at', 'mtime')):
            self.assertFalse(matches_layout(table, drift, canonical))
