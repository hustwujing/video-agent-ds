const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, args:['--no-sandbox']});
  try {
    const page = await browser.newPage();
    let phase = 'idle', streams = 0;
    const errors=[];
    page.on('pageerror', error => errors.push(error.message));
    const queued = {seq:1,kind:'turn.queued',turn_id:'task',payload:{source:'user',text:'draft',request_id:'request-test'}};
    const started = {seq:2,kind:'turn.started',turn_id:'task',payload:{source:'user',at:Date.now()}};
    const answer = {seq:3,kind:'assistant.message',turn_id:'task',payload:{text:'final delivery'}};
    const finished = {seq:4,kind:'turn.completed',turn_id:'task',payload:{}};
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url());
      let json = [];
      if (url.pathname.endsWith('/limits')) json={max_input_files:8,browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if (url.pathname.endsWith('/conversations')) json=[{id:'conversation',title:'live test',media_seq:0}];
      else if (url.pathname.endsWith('/history')) {
        const events = phase==='idle'?[]:phase==='queued'?[queued]:phase==='running'?[queued,started]:[queued,started,answer,finished];
        json={events:events.filter(e=>e.seq>Number(url.searchParams.get('after'))),more:false};
      } else if (url.pathname.endsWith('/activity')) {
        json={running:phase==='running',queued:phase==='queued',cursor:{idle:0,queued:1,running:2,done:4}[phase]};
      } else if (url.pathname.endsWith('/events')) {
        streams++;
        if (streams===1) return route.fulfill({status:503,json:{detail:'SSE busy'}});
        if (streams===2) return route.fulfill({contentType:'text/event-stream',body:
          'event: reconnect\ndata: {"retry_after_ms":1000}\n\n'});
        phase='done';
        return route.fulfill({contentType:'text/event-stream',body:
          `id: 3\ndata: ${JSON.stringify(answer)}\n\nid: 4\ndata: ${JSON.stringify(finished)}\n\nevent: activity\ndata: {"running":false,"queued":false,"cursor":4}\n\n`});
      }
      return route.fulfill({json});
    });
    await page.goto(process.env.TEST_BASE || 'http://127.0.0.1:3459/');
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt && !activeTab().historyPending);
    assert.equal(streams,0,'idle page opened SSE');
    await page.waitForFunction(()=>activeTab()?.liveStatusOk);
    assert(await page.locator('#conversation-connection').isHidden(), 'idle view falsely reported disconnect');
    phase='queued';
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab()?.cursor===1);
    assert.equal(streams,0,'queued task opened SSE');
    phase='running';
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab()?.sseRetryAt>Date.now() && !S.eventSource);
    assert.equal(streams,1,'rejected stream immediately retried');
    await page.evaluate(()=>{connectLiveSse();connectLiveSse();});
    await page.waitForTimeout(100);
    assert.equal(streams,1,'manual watcher restart bypassed backoff');
    await page.evaluate(()=>{activeTab().sseRetryAt=0;connectLiveSse();});
    await page.waitForFunction(()=>activeTab()?.sseRetryAt>Date.now() && !S.eventSource && activeTab().sseFailures===0);
    assert.equal(streams,2,'normal rotation did not close the stream');
    await page.evaluate(()=>{activeTab().sseRetryAt=0;connectLiveSse();});
    await page.waitForFunction(()=>activeTab()?.cursor===4 && !S.eventSource);
    assert.equal(streams,3,'running task did not reconnect after backoff');
    assert(await page.evaluate(()=>activeTab().history.some(item=>item.text==='final delivery')));
    await page.reload();
    await page.waitForFunction(()=>activeTab()?.cursor===4 && !activeTab().historyPending);
    assert.equal(streams,3,'refresh of completed task opened SSE');
    await page.evaluate(()=>document.querySelector('#studio').close());
    assert(await page.evaluate(()=>!S.eventSource));
    assert.deepEqual(errors,[]);
    console.log('PASS: idle/queued have no SSE; running opens once; final delivery closes stream; refresh restores history');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
