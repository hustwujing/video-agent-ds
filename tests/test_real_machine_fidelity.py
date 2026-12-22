"""Release evidence must say whether it uses mocks and keep no-mock gates honest."""

import json
from pathlib import Path
import re
import unittest


ROOT=Path(__file__).resolve().parents[1]


class RealMachineFidelity(unittest.TestCase):
    def test_source_tracking_includes_new_cases_in_existing_suites(self):
        from scripts.build_real_machine_manifest import SOURCE_TODOS_EXTENSIONS
        cases=json.loads((ROOT/'tests/real_machine_cases.json').read_text())['cases']
        group=[case for case in cases if 'source_todos' in case['impacts']]
        selected={(case['suite_command'],case['selector']) for case in group}
        self.assertFalse(SOURCE_TODOS_EXTENSIONS - selected)
        from scripts.build_real_machine_manifest import isolated_extension
        isolated = [c for c in group if isolated_extension(c)]
        limits = [case for case in cases if case['suite_command']=='tests/check_v6_material_export_limit.py']
        self.assertEqual(len(limits), 4)
        for case in limits:
            self.assertEqual(case['suite_args'], ['MaterialExportLimit.' + case['selector'], '-v'])
        self.assertEqual(len(isolated), 11)
        self.assertIn('RM-NEXT-QUOTE-003', {case['id'] for case in isolated})
        for case in isolated:
            self.assertEqual(case['suite_args'],isolated_extension(case))
            self.assertEqual(case['suite_args'][0].split('.')[-1],case['selector'])
        self.assertEqual(len([case for case in group if case['fidelity']=='end_to_end_no_mock']),10)
        self.assertEqual(len(group),len({case['id'] for case in group}))

    def test_source_review_maps_unique_cases_and_every_live_gate(self):
        cases = json.loads((ROOT/'tests/real_machine_cases.json').read_text())['cases']
        catalog = {case['id']: case for case in cases}
        matrix = (ROOT/'deploy/SOURCE_TODOS_CASES.md').read_text()
        rows = re.findall(r'\| `(RM-[^`]+)` \| `([^`]+)` \|', matrix)
        self.assertEqual(len(rows), 84)
        self.assertEqual(len(dict(rows)), 84)
        for key, selector in rows:
            self.assertEqual(catalog[key]['selector'], selector)
        live = {c['id'] for c in cases if 'source_todos' in c['impacts']
                and c['fidelity'] == 'end_to_end_no_mock'}
        self.assertEqual({key for key, _ in rows
                          if catalog[key]['fidelity'] == 'end_to_end_no_mock'}, live)

    def test_every_catalog_case_declares_fidelity(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        allowed={'end_to_end_no_mock','real_dependency','real_dependency_with_fault_injection','browser_contract','isolated_capacity'}
        self.assertEqual({case.get('fidelity') for case in manifest['cases']}-allowed,set())

    def test_end_to_end_release_gates_do_not_import_mocking(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        cases=[case for case in manifest['cases'] if case['fidelity']=='end_to_end_no_mock']
        additions={'RM-V6-LIVE-STORYBOARD-001', 'RM-V6-LIVE-REFERENCE-001',
                   'RM-V6-LIVE-DESIGN-001','RM-V6-LIVE-DESIGN_VIDEO-001','RM-V6-LIVE-DELIVERY-001','RM-V6-LIVE-RECOVERY-001',
                   'RM-V6-LIVE-ANALYSIS-001', 'RM-V6-LIVE-ANALYSIS_QUERY-001', 'RM-V6-LIVE-ANALYSIS_REFINE-001',
                   'RM-V6-LIVE-WRITER-001', 'RM-V6-LIVE-WRITER_REVISION-001', 'RM-V6-LIVE-WRITER_STORYBOARD-001',
                   'RM-V6-REAL-VIDEO-CONTINUATION-001', 'RM-V6-REAL-VIDEO-45S-001'}
        self.assertTrue(additions <= {case['id'] for case in cases})
        self.assertEqual(len([case for case in cases if case['id'] not in additions]),61)
        files={case['suite_command'] for case in cases}|{'tests/run_real_material_shoot.py','tests/live_writer_workflow.py','tests/live_analysis_workflow.py','tests/live_generation_workflow.py','tests/media_restart_proof.py','tests/v6_workflow_acceptance.py'}
        forbidden=re.compile(r'from unittest\.mock|import unittest\.mock|\b(?:patch|Mock|MagicMock)\s*\(')
        for name in sorted(files):
            with self.subTest(file=name):self.assertIsNone(forbidden.search((ROOT/name).read_text()),name)

    def test_new_alphabetical_case_cannot_renumber_historical_results(self):
        from scripts.build_real_machine_manifest import preserve_case_ids
        cases=json.loads((ROOT/'tests/real_machine_cases.json').read_text())['cases']
        inserted={**cases[0],'selector':'test_aaa_future_insertion'}
        rebuilt=preserve_case_ids([inserted,*cases])
        self.assertEqual([case['id'] for case in rebuilt[:-1]],[case['id'] for case in cases])
        self.assertNotIn(rebuilt[-1]['id'],{case['id'] for case in cases})
        self.assertEqual(rebuilt[-1]['selector'],'test_aaa_future_insertion')

    def test_paid_and_heavy_cases_are_exclusive_and_cleanup_preserves_accepted_tasks(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        paid=[case for case in manifest['cases'] if 'XIAOBAI_RUN_PAID_MATERIAL_SHOOT' in case.get('requires_env',[])]
        self.assertTrue(paid);self.assertTrue(all(case.get('execution_class')=='exclusive' for case in paid))
        for case_id in ('RM-100K-001','RM-ULTIMATE-100K-001'):
            self.assertEqual(next(case for case in manifest['cases'] if case['id']==case_id).get('execution_class'),'exclusive')
        cleanup=(ROOT/'tests/run_real_material_shoot.py').read_text()
        self.assertIn("status IN ('queued','running')",cleanup)
        self.assertIn("state IN ('submitting','accepted','unknown','collecting')",cleanup)
        self.assertIn('real_case.cleanup_deferred',cleanup)
        ultimate=(ROOT/'tests/run_ultimate_100k.py').read_text()
        self.assertIn("with owned_files(os.environ['ULTIMATE_WORK'], api=True)",ultimate)
        self.assertIn("with owned_files(os.environ['ULTIMATE_WORK']):",ultimate)
        self.assertNotIn("XIAOBAI_BOS_ENDPOINT=",ultimate)
        self.assertNotIn("key.startswith(('XIAOBAI_DB_','XIAOBAI_BOS_'",ultimate)
        self.assertNotIn("server.replace('/updream-video-agent-ds/','/')",ultimate)
        self.assertIn("127.0.0.1:{ingress}/updream-video-agent-ds'",ultimate)
        self.assertIn("request(base,'/healthz')",ultimate)
        self.assertIn('endpoint=urlsplit(base)',ultimate)
        self.assertIn("POST {prefix}/api/conversations/",ultimate)
        self.assertIn("r'/api/conversations/([0-9a-f]{32})/messages$'",ultimate)
        self.assertIn("environment.setdefault('NODE_PATH'",ultimate)
        self.assertIn("environment.setdefault('CHROME_PATH'",ultimate)
        browser=(ROOT/'tests/check_ultimate_arrival_client.cjs').read_text()
        self.assertIn('new URL(completedEvent.items[0].url,page.url())',browser)


if __name__=='__main__':unittest.main()
