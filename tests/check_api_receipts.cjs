// Real browser UI with controlled replies. All writes stay on loopback.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const base=new URL(process.env.TEST_BASE);
  assert.equal(base.hostname,'127.0.0.1');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try{
    const page=await browser.newPage({serviceWorkers:'block'});
    page.setDefaultTimeout(5000);
    const errors=[], requests=[], headers={'X-Trace-Id':'owned-trace'};
    page.on('pageerror',e=>errors.push(e.message));
    const jobs=[
      {id:'original',status:'running',total:1,processed:0,scope:'all'},
      {id:'done',status:'completed',total:1,processed:1,scope:'all',download_url:'https://unexpected.invalid/foreign'},
    ];
    await page.route('**/*',route=>{
      const req=route.request(), url=new URL(req.url());
      if(url.origin!==base.origin||url.pathname.endsWith('/wrong')){errors.push('unexpected navigation');return route.abort();}
      if(!url.pathname.includes('/api/'))return route.continue();
      requests.push([req.method(),url.pathname]);
      const path=url.pathname;
      if(path.endsWith('/exports'))return route.fulfill({json:{owner_id:'owner',items:jobs,poll_seconds:120}});
      if(path.endsWith('/cancel'))return route.fulfill({headers,json:{id:'other',status:'cancelled'}});
      if(path.endsWith('/done'))return route.fulfill({headers,json:{id:'other',status:'completed',download_url:'./wrong'}});
      if(path.endsWith('/login')||path.endsWith('/register'))
        return route.fulfill({status:path.endsWith('/register')?201:200,headers,json:{username:'other'}});
      return route.fulfill({json:{items:[],revision:1,counts:{}}});
    });
    await page.goto(new URL('library.html',base).href);
    await page.click('#open-export-center');
    page.on('dialog',dialog=>dialog.accept());
    await page.click('[data-job-id="original"] [data-cancel]');
    await page.waitForFunction(()=>document.querySelector('#toast').textContent.includes('owned-trace'));
    assert.equal(await page.getAttribute('[data-job-id="original"]','data-status'),'running');
    await page.evaluate(()=>document.querySelector('#toast').textContent='');
    await page.click('[data-job-id="done"] [data-download]');
    await page.waitForFunction(()=>document.querySelector('#toast').textContent.includes('owned-trace'));
    assert.equal(await page.getAttribute('[data-job-id="done"] [data-download]','href'),'./api/library/exports/done/download');
    assert.equal(requests.filter(([,path])=>path.endsWith('/cancel')).length,1);
    assert.equal(requests.filter(([,path])=>path.endsWith('/done')).length,1);
    const result=await page.evaluate(async()=>{
      window.S={browser:{request_timeout_ms:3000,action_poll_ms:1,action_timeout_ms:2000}};
      const client=BackendAdapter;
      const create=()=>client.createConversation({request_id:'request-1',copy_from:'original'});
      const transfer=file=>()=>client.transferFile('cid',file,'https://example.invalid','test');
      const cases=[
        [create,201,{id:'original',title:'copy'}],
        [create,201,{title:'missing'}],
        [transfer(null),201,{id:'asset'}],
        [transfer({id:'asset',size_bytes:10}),200,{size_bytes:11}],
        [transfer({path:'p',size_bytes:10}),200,{size_bytes:'10'}],
        [()=>client.json('conversations/cid'),200,{id:'other'}],
        [()=>client.json('conversations/cid/activity'),200,{running:false}],
        [()=>client.json('conversations/cid/history'),200,{events:null}],
        [()=>client.json('conversations/cid/history'),200,{events:[{seq:1,kind:'turn.failed',payload:null}]}],
        [()=>client.json('conversations/cid/history'),200,{events:[2,1].map(seq=>({seq,kind:'turn.started',payload:{}}))}],
        [()=>client.json('conversations/cid/history'),200,{events:[],context:[null]}],
        [()=>client.json('conversations/cid/history'),200,{events:[],state:{turns:[],jobs:[null],approvals:[]}}],
        [()=>client.json('conversations/cid/history'),200,{events:[{seq:2,kind:'turn.started',payload:{}}],cursor:1}],
        [()=>client.getRunView('run','cid'),200,{run_id:'other'}],
        [()=>client.listFiles('cid'),200,{assets:[],workspace:[{path:'p'}]}],
        [()=>client.respondInteraction('cid','gate',{revision:3,action:'refresh'},()=>true),202,
          {id:'gate',status:'refreshing',revision:3,turn_id:'turn'}],
      ];
      let calls=0, rejected=0;
      for(const [invoke,status,wrong] of cases){
        for(const [code,body] of [[status,{}],[status,null],[status,wrong],[206,wrong],
            [503,{error:{message:'明确拒绝',retryable:false}}]]){
          let count=0;
          window.fetch=async()=>{
            if(++count>1)throw Error('duplicate');
            calls++;
            return Response.json(body,{status:code,headers:{'X-Trace-Id':'receipt-id'}});
          };
          try{await invoke();}
          catch(e){
            if(e.reference!=='receipt-id'||(code===503?!e.message.includes('明确拒绝'):e.code!=='invalid_receipt'))throw e;
            rejected++;
          }
        }
      }
      const before=calls;
      try{await client.json('unknown',{method:'POST'});}catch(e){if(!e.message.includes('尚未提交'))throw e;}
      if(calls!==before)throw Error('unregistered mutation');
      window.fetch=async()=>Response.json({size_bytes:0});
      await transfer({id:'empty',size_bytes:0})();
      window.fetch=async()=>Response.json({id:'created',title:'copy'},{status:201});
      await create();
      window.fetch=async()=>Response.json({id:'asset',name:'test'},{status:201});
      await transfer(null)();
      window.fetch=async url=>url.endsWith('studio-actions')?Response.json({turn_id:'turn'},{status:202}):
        Response.json({status:'failed',error:{message:'原任务具体原因',reference:'original-trace'}});
      let terminal;
      try{await client.action('cid','revise_approval',{},'original');}catch(e){terminal=e.message;}
      return {rejected,calls,terminal};
    });
    assert.equal(result.calls,80);
    assert.equal(result.rejected,result.calls);
    assert.match(result.terminal,/原任务具体原因.*original-trace/);
    await page.goto(new URL('login.html',base).href);
    await page.fill('[name=username]','owner');
    for(const register of [false,true]){
      if(register)await page.click('#auth-toggle');
      await page.fill('[name=password]','owned-fixture-only');
      await page.click('#auth-submit');
      await page.waitForFunction(()=>document.querySelector('[role=alert]').textContent.includes('owned-trace'));
      assert(page.url().endsWith('/login.html'));
    }
    assert.deepEqual(errors,[]);
    console.log('PASS: 80 receipt faults, no replays, zero bytes, failed turn cause, account and export identity');
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
