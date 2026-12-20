const contract=require('./browser_contract_trace.cjs').frontend(__filename,['conversations'],[]);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=contract.page(await browser.newPage());let failed=false;
  await page.route('**/api/**',route=>{
   const path=new URL(route.request().url()).pathname;
   if(failed && (path.endsWith('/conversations')||path.endsWith('/view')))
    return route.fulfill({status:503,json:{detail:'服务繁忙，请稍后重试'}});
   let json=[];
   if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
   else if(path.endsWith('/conversations'))json=[{id:'conversation',title:'overload UI'}];
   else if(path.endsWith('/history'))json={events:[],more:false};
   else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   else if(path.endsWith('/view'))json={run_id:'fixture',overview:{title:'保留方案'}};
   return route.fulfill({json});
  });
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');
  await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  await page.evaluate(async()=>{await loadRunView('fixture');});
  failed=true;
  await page.evaluate(async()=>{await refreshConversationActivity();await loadRunView('fixture');});
  assert.match(await page.locator('#home-mode-text').innerText(),/列表暂未刷新/);
  assert.match(await page.locator('#conversation-connection').innerText(),/方案暂未刷新/);
  assert.equal(await page.evaluate(()=>activeTab().view.overview.title),'保留方案');
  assert.equal(await page.evaluate(()=>S.tabs.length),1);
  failed=false;
  await page.evaluate(async()=>{await refreshConversationActivity();await loadRunView('fixture');});
  assert(await page.locator('#conversation-connection').isHidden());
  assert.doesNotMatch(await page.locator('#home-mode-text').innerText(),/暂未刷新/);
  const calls=await page.evaluate(async()=>{
   const original=BackendAdapter.json;let polls=0;
   BackendAdapter.json=async(path,options)=>{
    if(options?.method==='POST')return {turn_id:'accepted'};
    if(++polls===1)throw Object.assign(new Error('busy'),{status:503,retryAfter:.001});
    return {status:'completed'};
   };
   const before=S.browser.action_poll_ms;S.browser.action_poll_ms=1;
   try{const result=await BackendAdapter.action('conversation','plan_patch',{});if(result.status!=='completed')throw Error('lost accepted task');}
   finally{BackendAdapter.json=original;S.browser.action_poll_ms=before;}
   return polls;
  });
  assert.equal(calls,2);
  contract.verify();
  console.log('PASS: failed list/plan refresh is visible, existing content remains, recovery clears hint, accepted action survives 503 polling');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
