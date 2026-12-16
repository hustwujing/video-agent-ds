// Real Chromium and real UI rendering; every API response is an owned fixture.
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
  const base=new URL(process.env.TEST_BASE);
  assert.equal(base.hostname,'127.0.0.1');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
  try {
    const page=await browser.newPage({serviceWorkers:'block'}),errors=[],requests=[];
    let reads=0,blocked=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==base.origin){blocked++;errors.push('unexpected external request');return route.abort();}
      return route.continue();
    });
    const first='a'.repeat(32),second='b'.repeat(32);
    const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1kAAAAASUVORK5CYII=','base64');
    await page.route('**/api/**',async route=>{
      const url=new URL(route.request().url());assert.equal(url.origin,base.origin);
      assert.equal(route.request().method(),'GET','fixture must never submit work');
      reads++;
      const p=url.pathname;let json={};
      if(p.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(p.endsWith('/conversations'))json=[{id:first,title:'当前会话'},{id:second,title:'另一个会话'}];
      else if(p.endsWith('/history'))json={events:[],more:false};
      else if(p.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      else if(p.endsWith('/studio/library')||p.endsWith('/workspace-media')||p.endsWith('/preview')){
        requests.push(url.href);return route.fulfill({contentType:'image/png',body:png});
      }
      return route.fulfill({json});
    });
    await page.goto(base.href);await page.waitForFunction(()=>typeof activeTab==='function'&&activeTab()?.lastSyncedAt);
    const result=await page.evaluate(({first,second})=>{
      S.activeTabId=first;
      S.catalogLoaded=true;S.catalogFilter='all';S.catalogQuery='';
      S.catalogCharacters=[{title:'未绑定角色',entity_type:'character',preview_local:'library:characters/unbound/portrait.png'},
        {title:'集中素材预览',entity_type:'character',preview_local:null,preview_url:'./api/library/items/'+'c'.repeat(32)+'/preview'}];
      S.catalogBlueprints=[];S.modal={type:'catalog'};renderLayer();
      const catalog=document.querySelector('.catalog-avatar img').getAttribute('src');
      const storedPreview=document.querySelectorAll('.catalog-avatar img')[1].getAttribute('src');
      const conversation=resolveImgSrc({local_path:'library:characters/bound/portrait.png'});
      S.modal=null;renderLayer();
      for(const tab of S.tabs)tab.view={artifacts:[{local_path:'workspace:own-cover.png'}]};
      hydrateHomepageProjects();
      const covers=[...document.querySelectorAll('[data-conv-card]')].map(node=>({id:node.dataset.convCard,src:node.querySelector('img').getAttribute('src')}));
      const progress=renderProgressCardsHtml(S.tabs.find(tab=>tab.id===second),[{job_id:'owned',status:'running',started_at:Date.now()}]);
      return {catalog,storedPreview,conversation,covers,progress};
    },{first,second});
    assert.equal(new URL(result.catalog,base).searchParams.has('conversation_id'),false,'catalog inherited unrelated conversation scope');
    assert.equal(result.storedPreview,'./api/library/items/'+'c'.repeat(32)+'/preview','central preview was lost or given a conversation scope');
    assert.equal(new URL(result.conversation,base).searchParams.get('conversation_id'),first,'bound preview lost exact conversation scope');
    assert.equal(result.covers.length,2);
    for(const cover of result.covers)assert(new URL(cover.src,base).pathname.includes('/conversations/'+cover.id+'/'),'cover borrowed another conversation');
    assert(result.progress.includes('/conversations/'+second+'/'),'progress cover borrowed active conversation');
    await page.waitForFunction(()=>[...document.querySelectorAll('[data-conv-card] img')].every(image=>image.complete&&image.naturalWidth>0));
    assert.deepEqual(errors,[]);
    const selector='library_preview_scope',execution=process.env.V6_BROWSER_EXECUTION_ID;
    assert.match(execution,/^[a-f0-9]{32}$/);
    for(const row of [
      {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
      {operation:'no_duplicate_side_effects',submit_count:0,result_count:1},
      {operation:'original_identity_preserved',matched_count:1,conversation_id:first,preview_conversation_id:second,scope_checks:4},
    ])console.log(JSON.stringify({...row,event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed'}));
    console.log(JSON.stringify({passed:true,case:selector,fidelity:'browser_contract',checks:4,requests:requests.length,sql_calls:0,model_calls:0,reads,writes:0,blocked_external_requests:blocked}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
