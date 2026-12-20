const contract=require('./browser_contract_trace.cjs').frontend(__filename,['activity'],[]);
const assert=require('node:assert/strict');
const {chromium}=require('playwright');

(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page=contract.page(await browser.newPage());
    let pending=false,failure=false,running=false,streamFailure=false,reads=0,streams=0;
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    const policy={state:'refreshing',retry_after_ms:1000,retry_limit:3,retry_fallback_ms:30000};
    await page.route('**/api/**',async route=>{
      const path=new URL(route.request().url()).pathname;
      let json=[];
      if(path.endsWith('/limits'))json={max_input_files:8,browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:'refresh-owned',title:'保留已有内容',media_seq:0}];
      else if(path.endsWith('/history'))json={events:[],more:false};
      else if(path.endsWith('/activity')){
        reads++;
        if(pending)return route.fulfill({status:202,json:policy});
        if(failure)return route.fulfill({status:503,headers:{'Retry-After':'30'},json:{error:{
          code:'state_cache_timeout',message:'读取任务进度超时',phase:'state_read',
          guidance:'正在自动重试；请保留当前内容',reference:'owned-state-reference'}}});
        json={running,queued:false,cursor:0};
      }else if(path.endsWith('/events')){
        streams++;
        if(streamFailure)return route.fulfill({contentType:'text/event-stream',body:'event: state_unavailable\ndata: '+JSON.stringify({
          retry_after:30,error:{code:'state_cache_unavailable',message:'暂时无法连接任务进度服务',reference:'owned-stream-reference'}})+'\n\n'});
        if(streams<3)return route.fulfill({contentType:'text/event-stream',body:'event: refresh_pending\ndata: '+JSON.stringify(policy)+'\n\n'});
        running=false;
        return route.fulfill({contentType:'text/event-stream',body:'event: activity\ndata: {"running":false,"queued":false,"cursor":0}\n\n'});
      }
      return route.fulfill({json});
    });
    await page.goto(process.env.TEST_BASE);
    await page.waitForFunction(()=>activeTab()?.liveStatusOk && !activeTab().historyPending);
    await page.clock.install();
    await page.evaluate(()=>{Math.random=()=>0;activeTab().inputText='保留用户草稿';});
    pending=true;
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab().refreshAttempts===1);
    assert((await page.locator('#conversation-connection').innerText()).includes('正在刷新进度'));
    assert.equal(await page.evaluate(()=>Boolean(activeTab().liveSyncError)),false);
    for(const [delay,count] of [[1000,2],[2000,3],[4000,4]]){
      await page.clock.fastForward(delay);
      await page.waitForFunction(n=>activeTab().refreshAttempts===n,count);
    }
    const boundedReads=reads;
    const pendingDeadline=await page.evaluate(()=>activeTab().refreshRetryAt);
    assert(await page.evaluate(()=>activeTab().refreshRetryAt-Date.now()>29500));
    await page.evaluate(()=>{connectLiveSse();connectLiveSse();});
    await page.clock.fastForward(1000);
    assert.equal(reads,boundedReads,'watcher restart reset contention budget');
    assert.equal(await page.evaluate(()=>activeTab().refreshRetryAt),pendingDeadline,'watcher restart changed the retry deadline');
    await page.evaluate(()=>Object.defineProperty(document,'hidden',{configurable:true,get:()=>true}));
    await page.clock.fastForward(30000);
    assert.equal(reads,boundedReads,'hidden tab queried activity');
    await page.evaluate(()=>Object.defineProperty(document,'hidden',{configurable:true,get:()=>false}));
    pending=false;
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>!activeTab().refreshPending && activeTab().refreshAttempts===0);
    assert.equal(await page.evaluate(()=>activeTab().inputText),'保留用户草稿');

    failure=true;
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab().liveSyncError);
    const text=await page.locator('#conversation-connection').innerText();
    assert(text.includes('读取任务进度超时'));assert(text.includes('owned-state-reference'));
    const failedReads=reads;
    await page.evaluate(()=>{connectLiveSse();connectLiveSse();});
    await page.clock.fastForward(1000);
    assert.equal(reads,failedReads,'real failure bypassed Retry-After');
    failure=false;running=true;
    await page.clock.fastForward(30000);
    await page.waitForFunction(()=>activeTab().sseRefreshPending && activeTab().refreshAttempts===1);
    assert.equal(streams,1);
    await page.clock.fastForward(1000);
    await page.waitForFunction(()=>activeTab().refreshAttempts===2);
    assert.equal(streams,2,'SSE handshake reset short retry budget');
    await page.clock.fastForward(2000);
    await page.waitForFunction(()=>!activeTab().refreshPending && activeTab().refreshAttempts===0 && !S.eventSource);
    assert.equal(streams,3);
    assert.equal(await page.evaluate(()=>activeTab().inputText),'保留用户草稿');
    running=true;streamFailure=true;
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab().liveSyncError && !S.eventSource);
    const streamError=await page.locator('#conversation-connection').innerText();
    assert(streamError.includes('暂时无法连接任务进度服务') && streamError.includes('owned-stream-reference'));
    const streamReads=reads;
    await page.evaluate(()=>connectLiveSse());
    await page.clock.fastForward(1000);
    assert.equal(reads,streamReads,'stream dependency failure bypassed Retry-After');
    await page.evaluate(()=>Object.defineProperty(navigator,'onLine',{configurable:true,get:()=>false}));
    await page.clock.fastForward(30000);
    assert.equal(reads,streamReads,'offline tab queried activity');
    running=false;streamFailure=false;
    await page.evaluate(()=>{Object.defineProperty(navigator,'onLine',{configurable:true,get:()=>true});connectLiveSse();});
    await page.waitForFunction(()=>activeTab().liveStatusOk && !activeTab().liveSyncError);
    assert.deepEqual(errors,[]);
    contract.verify();
    console.log('PASS: activity contention preserves state, bounds retries across restarts, pauses hidden tabs, exposes exact errors and recovers SSE');
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
