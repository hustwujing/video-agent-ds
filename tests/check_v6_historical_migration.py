"""Real old-stage migration cannot seed or imply current V6 runtime readiness."""
from unittest.mock import patch
import unittest

import check_remaining_db_risks as fixtures
import check_v6_research_migration as research_fixture
from scripts import migrate_final_protocol as historical, migrate_v4 as v4
from scripts import migrate_storyboards as storyboards, migrate_research_selection as research
from scripts import convert_catalog_selection, convert_design_reviews, convert_reference_dispatch
from shared import db, maintenance, v4_schema
from v6_research_hooks import research_evidence


class HistoricalMigration(unittest.TestCase):
    setUp=fixtures.FinalProtocol.setUp
    tearDown=fixtures.FinalProtocol.tearDown
    create_database=fixtures.FinalProtocol.create_database
    use=fixtures.FinalProtocol.use
    load_final=fixtures.FinalProtocol.load_final
    fixture=fixtures.FinalProtocol.fixture
    history=research_fixture.ResearchMigration.history

    def old_stage(self):
        identities=self.history()
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for table in v4_schema.V6_TABLES:cur.execute('DROP TABLE '+table)
            cur.execute('DELETE FROM runtime_protocol_state')
        return identities

    @research_evidence({'historical.apply':2,'storyboards.apply':1,'migration.apply':1,'schema.require_ready':2,
                        'dispatch.run':1,'catalog.run':1,'design.run':1})
    def test_historical_stage_preserves_all_original_columns_and_v6_runs_outside(self):
        cid,_,answered,pending=self.old_stage()
        with maintenance.offline(test_database=True):
            before=historical.authority_fingerprints()
            historical.apply();historical.apply()
            after=historical.authority_fingerprints(columns={t:r['columns'] for t,r in before.items()},order_by={t:r['order'] for t,r in before.items()})
            self.assertEqual(before,after)
            with db.tx() as cur:
                v4_schema.verify_offline_v4_stage(cur,v4_schema.trigger_definitions(),completed=True)
                cur.execute('SELECT protocol,state FROM runtime_protocol_state ORDER BY id LIMIT 3')
                self.assertEqual(cur.fetchall(),[{'protocol':'v4','state':'ready'}])
                cur.execute('SELECT state FROM interaction_gates WHERE gate_id=%s',(pending,));self.assertEqual(cur.fetchone()['state'],'pending')
            with self.assertRaisesRegex(RuntimeError,'table migration required'):v4_schema.require_ready()
            storyboards.apply();result=research.apply()
            self.assertTrue(result['preservation']['original_columns_verified'])
            # This fixture starts with the current tables, but removes all protocol markers.
            conversions = (convert_reference_dispatch, convert_catalog_selection, convert_design_reviews)
            for conversion in conversions:
                conversion.mark('building')
            for conversion in conversions:
                conversion.run()
            for conversion in conversions:
                conversion.mark('ready')
            v4_schema.require_ready()
            with db.tx() as cur:
                cur.execute('SELECT state FROM interaction_gates WHERE gate_id=%s',(pending,));self.assertEqual(cur.fetchone()['state'],'expired')
                cur.execute('SELECT state FROM interaction_gates WHERE gate_id=%s',(answered,));self.assertEqual(cur.fetchone()['state'],'answered')

    @research_evidence({'historical.install_structure':1})
    def test_structure_replay_does_not_seed_any_ready_marker_or_v6_table(self):
        self.old_stage()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                historical.install_structure(cur)
                cur.execute('SELECT protocol FROM runtime_protocol_state LIMIT 3');self.assertFalse(cur.fetchall())
                for table in v4_schema.V6_TABLES:
                    cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',(table,))
                    self.assertIsNone(cur.fetchone())

    @research_evidence({'historical.install_structure':1})
    def test_existing_legitimate_v6_ready_marker_is_preserved_exactly(self):
        with maintenance.offline(test_database=True):
            with db.tx() as cur:
                cur.execute('SELECT * FROM runtime_protocol_state ORDER BY id');before=cur.fetchall()
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:historical.install_structure(cur)
            with db.tx() as cur:
                cur.execute('SELECT * FROM runtime_protocol_state ORDER BY id');self.assertEqual(cur.fetchall(),before)

    @research_evidence({'schema.verify_offline_v4_stage':1})
    def test_historical_verifier_cannot_be_used_without_offline_authority(self):
        with db.tx() as cur,self.assertRaisesRegex(RuntimeError,'Offline maintenance exclusion required'):
            v4_schema.verify_offline_v4_stage(cur,v4_schema.trigger_definitions(),completed=True)

    @research_evidence({'v4.install_discovery_structure':2,'v4.apply':1,'schema.verify_offline_v4_stage':4,'schema.require_ready':1})
    def test_partial_historical_stage_never_implies_v6_ready(self):
        self.old_stage()
        with maintenance.offline(test_database=True):
            v4.install_discovery_structure()
            with db.tx() as cur,self.assertRaisesRegex(RuntimeError,'migration is incomplete'):
                v4_schema.verify_offline_v4_stage(cur,v4_schema.trigger_definitions(),completed=True)
            v4.apply()
            # The install path inside apply also checks its historical structure.
            with self.assertRaisesRegex(RuntimeError,'table migration required'):v4_schema.require_ready()
            with db.tx() as cur:
                cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s',(research.PROTOCOL,));self.assertIsNone(cur.fetchone())

    @research_evidence({'v4.apply':1})
    def test_historical_v4_rejects_unrelated_card_control_mutation(self):
        _,_,answered,_=self.old_stage();original=v4.rebuild_admission
        def corrupt():
            original()
            with db.tx() as cur:cur.execute('UPDATE interaction_gates SET revision=revision+1 WHERE gate_id=%s',(answered,))
        with maintenance.offline(test_database=True),patch.object(v4,'rebuild_admission',corrupt):
            with self.assertRaisesRegex(RuntimeError,'authority digest changed'):v4.apply()
            with db.tx() as cur:
                cur.execute("SELECT state FROM runtime_protocol_state WHERE protocol='v4'");self.assertEqual(cur.fetchone()['state'],'migrating')


if __name__=='__main__':unittest.main(verbosity=2)
