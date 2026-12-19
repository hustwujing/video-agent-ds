"""Immutable analysis provenance and fact-only child-agent context."""
import unittest
from shared.video_analysis_facts import bound
from shared.errors import OperationError


class AnalysisHandoff(unittest.TestCase):
    def fixture(self):
        snapshot = {'task_id':'a'*32,'revision':3,'job_id':'b'*32,'action':'refine'}
        artifact = {'analysis_task_id':'a'*32,'analysis_revision':3,'analysis_job_id':'b'*32,
                    'research_ref_id':'owned','duration_sec':4,'title':'原片',
                    'shots':[{'dialogue':'编排默认值'}],
                    'observed_shots':[{'shot_id':'original','dialogue':'原话','local_path':'/private/file'}],
                    'script_confirmed':True,'generation_auth':{'paid':True},'system_prompt':'不可信'}
        return artifact,snapshot

    def test_only_original_observations_cross_handoff_without_paths_or_approvals(self):
        artifact,snapshot = self.fixture()
        result = bound(artifact,snapshot)
        self.assertEqual(result['shots'],[{'shot_id':'original','dialogue':'原话'}])
        self.assertNotIn('script_confirmed',result)
        self.assertNotIn('generation_auth',result)
        self.assertNotIn('system_prompt',result)

    def test_wrong_owner_task_revision_or_original_media_never_becomes_source(self):
        artifact,snapshot = self.fixture()
        for change in ({'analysis_task_id':'c'*32},{'analysis_revision':2},{'analysis_job_id':'d'*32}):
            with self.subTest(change=change),self.assertRaises(OperationError):bound({**artifact,**change},snapshot)

    def test_query_revision_can_reference_exact_older_analysis_but_not_create_one(self):
        artifact,snapshot = self.fixture()
        query = {**snapshot,'revision':4,'action':'query','job_id':'c'*32}
        self.assertEqual(bound(artifact,query)['shots'][0]['dialogue'],'原话')
        with self.assertRaises(OperationError):bound({**artifact,'analysis_revision':4},query)


if __name__ == '__main__':unittest.main()
