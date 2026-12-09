const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

async function check(status) {
  const requests = [];
  let attempts = 0, waiting = 0;
  const delays=[];
  const context = vm.createContext({
    URL, AbortSignal, Math, Error, navigator: {onLine: true}, document: {hidden: false},
    location: {href: 'http://test/updream-video-agent-ds/', search: '', replace() {}},
    uid: () => 'stable-request', S: {browser: {request_timeout_ms: 1000}},
    describeFailure: (_, message) => message,
    setTimeout: (resolve,ms) => { delays.push(ms); resolve(); return 0; },
    fetch: async (url, options) => {
      assert(!url.endsWith('admission'),'waiting retry probed admission instead of protected submission');
      requests.push(JSON.parse(options.body));
      const code = attempts++ ? 202 : status;
      return {ok: code === 202, status: code, headers: {get: name => name==='Retry-After'?'1':null},
              json: async () => code === 202 ? {turn_id: 'accepted-task'} : {detail: 'busy'}};
    },
  });
  vm.runInContext(fs.readFileSync('frontend/backend.js', 'utf8') + '\nglobalThis.adapter = BackendAdapter;', context);
  const result = await context.adapter.sendPrompt('conversation', 'draft', ['asset'], 'same-key', null, () => waiting++);
  assert.equal(result.turn_id, 'accepted-task');
  assert.equal(waiting, 1);
  assert.equal(requests.length, 2);
  assert.equal(requests[0].request_id, requests[1].request_id);
  assert.equal(requests[1].asset_ids[0], 'asset');
  assert.equal(delays.length,1);assert(delays[0]>=5000 && delays[0]<10000,'retry lost minimum delay/jitter');
  const cancelled = await context.adapter.sendPrompt('conversation', 'draft', [], 'cancel-key', null, () => {}, () => false);
  assert.equal(cancelled.waiting_cancelled, true);
  assert.equal(requests.length, 2, 'cancelled waiting must never submit');
}

(async () => {
  await check(503);
  await check(429);
  console.log('PASS: waiting retries preserve request and attachments; cancellation prevents submission');
})().catch(error => { console.error(error); process.exitCode = 1; });
