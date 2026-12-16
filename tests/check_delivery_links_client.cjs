const {chromium}=require('playwright');const assert=require('node:assert/strict');
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage({serviceWorkers:'block'}),cid='a'.repeat(32),aid='b'.repeat(32),reference='c'.repeat(32);
 const base=new URL(process.env.TEST_BASE);assert.equal(base.hostname,'127.0.0.1');
 let reads=0,blocked=0,downloads=0;const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const url=`./api/conversations/${cid}/assets/${aid}`,expected=new URL(url+'?download=true',base).href;
 const events=[
  {seq:1,kind:'job.completed',turn_id:'original',payload:{job_id:'delivery',kind:'run_generation',result:{video_results:[{local_path:'{conversation-workspace}/runs/run_example/generated/shot_03_v1.mp4'}]},assets:[
   {id:reference,name:'1234abcd-0-shot_03_silent_up.mp4',media_type:'video/mp4',url:`./api/conversations/${cid}/assets/${reference}`},
   {id:aid,name:'1234abcd-1-shot_03_v1.mp4',media_type:'video/mp4',url},
  ]}},
  {seq:2,kind:'assistant.message',turn_id:'original',payload:{text:`成片已保存。\n\n[下载视频 1](${url}?download=true)`}},
 ];
 await page.route('**/*',route=>{
  if(new URL(route.request().url()).origin!==base.origin){blocked++;return route.abort();}
  return route.continue();
 });
 await page.route('**/api/**',route=>{
  assert(['GET','HEAD'].includes(route.request().method()));reads++;const target=new URL(route.request().url()),path=target.pathname;let json=[];
  if(path.includes('/assets/')){
   assert(path.endsWith(aid),'Reference preprocessing file was exposed');
   if(target.searchParams.get('download')==='true'){
    return route.fulfill({status:200,body:Buffer.from('owned-download-fixture'),headers:{'Content-Type':'application/octet-stream','Content-Disposition':'attachment; filename="result.mp4"'}});
   }
   return route.fulfill({status:200,body:Buffer.alloc(0),headers:{'Content-Type':'video/mp4'}});
  }
  if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
  else if(path.endsWith('/conversations'))json=[{id:cid,title:'成片下载'}];
  else if(path.endsWith('/history'))json={events,more:false};
  else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
  return route.fulfill({json});
 });
 await page.goto(base.href);await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 const card=page.locator('[data-job-card="delivery"]'),link=page.locator('.director-body .chat-markdown a').filter({hasText:'下载视频 1'});
 assert.equal(await card.locator('video').count(),1);
 assert.equal(await card.locator('.file-download').getAttribute('href'),expected);
 assert.equal(await link.getAttribute('href'),url+'?download=true');
 assert.equal(await page.locator('.director-body code').count(),0);
 const [download]=await Promise.all([page.waitForEvent('download'),card.locator('.file-download').click()]);
 downloads++;
 assert.equal(download.suggestedFilename(),'result.mp4');assert.equal(await download.failure(),null);assert.equal(download.url(),expected);
 assert.equal(require('node:fs').readFileSync(await download.path(),'utf8'),'owned-download-fixture');
 await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 assert.equal(await card.locator('.file-download').getAttribute('href'),expected);assert.equal(await link.count(),1);
 for(const width of [320,390,1280]){
  await page.setViewportSize({width,height:900});
  assert(await card.evaluate(node=>node.scrollWidth<=node.clientWidth+1));
 }
 assert.deepEqual(errors,[]);assert.equal(blocked,0);
 const selector='delivery_links',execution=process.env.V6_BROWSER_EXECUTION_ID;
 for(const check of [
  {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
  {operation:'no_duplicate_side_effects',submit_count:0,result_count:1},
  {operation:'original_identity_preserved',matched_count:1,conversation_id:cid,asset_id:aid,download_count:downloads,reload_checked:true},
 ])console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed',...check}));
 console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,blocked_external_requests:blocked,writes:0,reads}));
 console.log('PASS: saved generated video only, clickable response and card download, real browser download event, history reload and mobile widths; controlled download bytes, no paid/model calls');
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1});
