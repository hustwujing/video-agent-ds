const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const busy = {waiting:true,error:{phase:'admission',retryable:true,side_effect_state:'none',message:'controlled waiting'}};
const {chromium} = require('playwright');

async function chromiumRetry() {
  const base = new URL(process.env.TEST_BASE);
  assert.equal(base.hostname, '127.0.0.1');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  const calls = [];
  try {
    const page = await browser.newPage({serviceWorkers:'block'});
    await page.route('**/waiting.html', route => route.fulfill({contentType:'text/html',body:'<main></main>'}));
    await page.route('**/api/**', async route => {
      const req = route.request(), url = new URL(req.url());
      assert.equal(url.origin, base.origin);
      assert.equal(req.method(), 'POST');
      calls.push({path:url.pathname, id:req.headers()['x-client-message-id'], body:req.postDataJSON(), time:Date.now()});
      assert(calls.length <= 5);
      if (url.pathname === '/api/conversations') return route.fulfill({status:201,json:{id:'owned',title:'新对话'}});
      const status = [201,503,202,429,202][calls.length-1];
      return route.fulfill({status, headers:{'Retry-After':'1'},
        json:status===202 ? {turn_id:'accepted'} : busy});
    });
    await page.goto(new URL('waiting.html',base).href);
    await page.addScriptTag({url:new URL('backend.js',base).href});
    const messages = await page.evaluate(async()=>{
      window.S = {browser:{request_timeout_ms:5000}};
      window.describeFailure = (_,message)=>message;
      const chat = await BackendAdapter.createConversation();
      const turns = [];
      for (const id of ['first-key','second-key']) {
        const reply = await BackendAdapter.sendPrompt(chat.id,'draft',['asset'],id);
        turns.push(reply.turn_id);
      }
      const stopped = await BackendAdapter.sendPrompt(chat.id,'cancel',[],'cancel-key',null,()=>{},()=>false);
      return {turns,stopped};
    });
    assert.deepEqual(messages.turns,['accepted','accepted']);
    assert.equal(messages.stopped.waiting_cancelled,true);
    return calls;
  } finally {
    await browser.close();
  }
}

const {begin}=require('./browser_contract_trace.cjs');
async function check(status) {
  const requests = [],targets=[];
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
      targets.push(url);
      requests.push(JSON.parse(options.body));
      const code = attempts++ ? 202 : status;
      return {ok: code === 202, status: code, headers: {get: name => name==='Retry-After'?'1':null},
              json: async () => code === 202 ? {turn_id: 'accepted-task'} : busy};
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
  return {requests,targets,waiting,result,delays};
}

(async () => {
  const finish=begin('check_waiting_client.cjs','chromium.send_prompt');
  const actual=await chromiumRetry();
  const cases=[await check(503),await check(429)];
  finish({
    route(){
      const paths=cases.flatMap(row=>row.targets);
      assert.equal(paths.length,4);
      assert(paths.every(path=>path.endsWith('/conversations/conversation/messages')));
      assert.equal(actual[0].path,'/api/conversations');
      assert.deepEqual(actual[0].body,{});
      assert(actual.slice(1).every(row=>row.path==='/api/conversations/owned/messages'));
      return actual.length+paths.length;
    },
    unique(){
      for(const row of cases){
        assert.equal(row.waiting,1);
        assert.equal(row.delays.length,1);
        assert.equal(row.requests.length,2);
      }
      assert.equal(actual.length,5);
      for(const i of [1,3])assert(actual[i+1].time-actual[i].time>=4900);
      return cases.length;
    },
    identity(){
      for(const row of cases){
        assert.deepEqual(row.requests[0],row.requests[1]);
        assert.equal(row.requests[0].request_id,'same-key');
        assert.equal(row.result.turn_id,'accepted-task');
      }
      for(const [i,id] of [[1,'first-key'],[3,'second-key']]){
        assert.equal(actual[i].id,id);
        assert.equal(actual[i+1].id,id);
        assert.equal(actual[i].body.request_id,id);
        assert.deepEqual(actual[i].body,actual[i+1].body);
      }
      return cases.length;
    }
  });
  console.log('PASS: waiting retries preserve request and attachments; cancellation prevents submission');
})().catch(error => { console.error(error); process.exitCode = 1; });
