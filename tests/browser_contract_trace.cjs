// Isolated controlled-HTTP Chromium suites only. A missing end, assertion or
// matching original stdout digest cannot complete a case.
const {createHash, randomUUID} = require('node:crypto');
const assert = require('node:assert/strict');

function begin(selector, operation) {
  const identities = {execution_id: randomUUID().replaceAll('-', '')};
  const call_id = randomUUID().replaceAll('-', '');
  let closed = false;

  function emit(event, fields) {
    const raw = JSON.stringify({event, case:selector, ...identities, phase:'execution', ...fields}) + '\n';
    assert(Buffer.byteLength(raw) <= 4096);
    process.stdout.write(raw);
    return createHash('sha256').update(raw).digest('hex');
  }

  const phase = emit('case.phase', {outcome:'started'});
  const start = emit('tool.start', {operation, call_id});
  return function finish({route, unique, identity}) {
    assert(!closed);
    closed = true;
    const checks = {};
    for (const [name, verify] of Object.entries({
      dedicated_tools_first:route,
      no_duplicate_side_effects:unique,
      original_identity_preserved:identity
    })) {
      const count = verify();
      assert(Number.isSafeInteger(count) && count >= 0 && count <= 10000);
      const ref = emit('case.assertion', {operation:name, outcome:'passed', matched_count:count});
      checks[name] = {passed:true, evidence:'executed_assertion_with_observed_counts', observation_refs:[ref]};
    }
    const end = emit('tool.end', {operation, call_id, outcome:'completed',
      result_category:'chromium_assertions', result_count:Object.keys(checks).length});
    const completed = emit('case.phase', {outcome:'completed'});
    const acceptance = {
      schema_version:1, collection_scope:'isolated_process', identities,
      process_logs:{complete:true, sources:[{source_id:'process_output'}], phases:['execution'],
        phase_refs:{execution:[phase, completed]}, errors:[]},
      tool_routing:{complete:true, sources:[{source_id:'process_output'}], mode:'direct_tools', checks,
        calls:[{...identities, id:call_id, call_id, name:operation, outcome:'completed',
          observation_ref:end, observation_refs:[start, end]}]}
    };
    console.log(JSON.stringify({case:selector, passed:true, acceptance}));
  };
}
module.exports = {begin};

// Observe the original page's API requests without changing dispatch or retaining bodies.
function frontend(filename, required, writes) {
  const selector = require('node:path').basename(filename);
  const finish = begin(selector, 'chromium.frontend');
  const calls = [], origins = new Set();
  let overflow = false;
  return {
    page(page) {
      page.on('request', request=>{
        const url = new URL(request.url());
        if (!url.pathname.startsWith('/api/') && !url.pathname.startsWith('/updream-video-agent-ds/api/')) return;
        if (calls.length >= 500 || url.pathname.length > 2048) {overflow=true;return}
        calls.push({method:request.method(), path:url.pathname, origin:url.origin});
      });
      page.on('framenavigated', frame=>{
        if (frame===page.mainFrame() && origins.size<8) origins.add(new URL(frame.url()).origin);
      });
      return page;
    },
    verify() {
      finish({
        route(){
          assert(!overflow && calls.length>0);
          for(const row of calls) {
            assert(origins.has(row.origin));
            assert.equal(new URL(row.origin).hostname,'127.0.0.1');
          }
          return calls.length;
        },
        unique(){
          const actual=calls.filter(req=>req.method!=='GET');
          assert.deepEqual(actual.map(req=>req.method+' '+req.path.split('/').at(-1)),writes);
          return actual.length;
        },
        identity(){
          for(const token of required)assert(calls.some(req=>req.path.endsWith('/'+token)),token);
          return calls.filter(req=>required.some(token=>req.path.endsWith('/'+token))).length;
        }
      });
    }
  };
}
module.exports.frontend=frontend;
