"""Offline unit data only. No Chromium, HTTP, test services or production selectors."""
import json
from pathlib import Path
import subprocess
import unittest

from scripts.real_machine_acceptance import ProcessCollector, evaluate_collected

ROOT = Path(__file__).resolve().parents[1]
PREAMBLE = r"""
const assert = require('node:assert/strict');
const {downloadChecks, failed} = require('./tests/browser_fixture_checks.cjs');
const {begin, frontend} = require('./tests/browser_contract_trace.cjs');
const kinds = ['attachment', 'text', 'workspace', 'image', 'package', 'package', 'example', 'export'];
const reads = kinds.map(redirect=>({method:'GET', redirect}));
const remote = kinds.map((kind,index)=>({kind, sequence:index+1}));
const completed = ['attachment', 'workspace', 'package', 'example', 'export'];
"""


class BrowserFixtureChecks(unittest.TestCase):
    def node(self, script):
        return subprocess.run(['node', '-e', PREAMBLE + script], cwd=ROOT, capture_output=True, timeout=5)

    def test_redirect_checks_reject_wrong_request_duplicate_and_incomplete_delivery(self):
        run = self.node("""
const checks=()=>downloadChecks(reads, remote, completed, []);
assert.throws(()=>downloadChecks(reads, remote, completed, ['private']).route());
assert.throws(()=>downloadChecks(reads, remote, completed.slice(1), []).route());
reads[0].method='HEAD';
assert.throws(()=>checks().identity());
reads[0].method='POST';
assert.throws(()=>checks().route());
reads[0].method='GET';
remote[1].sequence=remote[0].sequence;
assert.throws(()=>checks().unique());
assert.throws(()=>checks().identity());
remote[1].sequence=0;
assert.throws(()=>checks().identity());
""")
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_unit_events_require_original_phase_and_tool_references(self):
        run = self.node("""
begin('unit-download', 'unit.download')(downloadChecks(reads, remote, completed, []));
const contract=frontend('unit-cross',['history','items','uploads'],['POST uploads']);
const page=contract.page(new (require('node:events').EventEmitter)());
page.url=()=>'http://127.0.0.1:9999/';
page.mainFrame=()=>page;
page.emit('framenavigated',page);
for(const key of ['history','items','uploads']){
  page.emit('request',{url:()=>page.url()+'api/'+key+'?s=PRIVATE',method:()=>key==='uploads'?'POST':'GET'});
}
contract.verify();
""")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(b'PRIVATE', run.stdout)
        collector = ProcessCollector()
        collector.add_source('process_output')
        collector.feed('process_output', run.stdout)
        collector.finish_source('process_output')
        for selector in ('unit-download', 'unit-cross'):
            claim = collector.claims[selector]
            self.assertEqual(claim['collection_scope'], 'isolated_process')
            case = dict(selector=selector, acceptance_policy=dict(schema_version=1, log_phases=['execution'],
                                                                  expected_errors=[], agent_required=False))
            collection = collector.report()
            result = evaluate_collected(case, claim, collection)
            self.assertEqual((result['status'], result['observed_tool_events']), ('passed', 2), result)
            collection['observations'] = [r for r in collection['observations'] if r['event'] != 'tool.end']
            self.assertNotEqual(evaluate_collected(case, claim, collection)['status'], 'passed')

    def test_failure_has_no_private_body_or_location(self):
        run = self.node("""
try {assert.equal('https://files.invalid/?fixtureTicket=PRIVATE', 'PRIVATE');}
catch(error){failed('unit-check.cjs',error);}
""")
        self.assertEqual(run.returncode, 1)
        self.assertNotIn(b'PRIVATE', run.stderr + run.stdout)
        record = json.loads(run.stderr)
        self.assertFalse(record['passed'])
        self.assertEqual(record['reason'], 'assertion')
