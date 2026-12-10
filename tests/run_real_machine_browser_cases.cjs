const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();const fileQueries=[];let listFailure=false;
  await page.route('**/api/**',route=>{
   const url=new URL(route.request().url()),path=url.pathname;let json={};let status=200;
   if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,history_max_items:100,history_catchup_pages:2},sandbox_harnesses:[]};
   else if(path.endsWith('/conversations')&&listFailure){status=503;json={detail:'服务暂时繁忙，请稍后重试'};listFailure=false;}
   else if(path.endsWith('/conversations'))json={items:[{id:'complex',title:'复杂链路'}],has_more:false,next_cursor:null};
   else if(path.endsWith('/conversations/complex'))json={id:'complex',title:'复杂链路'};
   else if(path.endsWith('/history'))json={events:[],more:false,cursor:0,state:{turns:[],jobs:[],approvals:[]}};
   else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   else if(path.endsWith('/files')){fileQueries.push(Object.fromEntries(url.searchParams));json=fileQueries.length===1?
      {assets:[{id:'a',name:'唯一附件',media_type:'image/png',size_bytes:1}],workspace:[{path:'w1',size_bytes:1}],has_more:true,assets_done:true,workspace_done:false,next_workspace_cursor:'next'}:
      {assets:[],workspace:[{path:'w2',size_bytes:1}],has_more:false,assets_done:true,workspace_done:true};}
   return route.fulfill({status,json});
  });
  await page.route('**/fixture.png',route=>route.fulfill({contentType:'image/png',body:png}));
  await page.route('**/fixture.mp4',route=>route.fulfill({contentType:'video/mp4',body:Buffer.alloc(64)}));
  await page.goto(process.env.TEST_BASE+'?conversation=complex');await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  await page.evaluate(()=>{const tab=activeTab();tab.history=[{kind:'media',id:'mixed',jobStatus:'已完成',items:[{type:'image',label:'图',url:'./fixture.png'},{type:'video',label:'视频',url:'./fixture.mp4'}]}];renderChatStream()});
  assert.equal(await page.locator('#chat img').count(),1);assert.equal(await page.locator('#chat video').count(),1);
  console.log('REAL_CASE mixed_media_preview PASS');
  await page.evaluate(async()=>{await BackendAdapter.listFiles('complex',1);await BackendAdapter.listFiles('complex',2)});
  assert.equal(fileQueries.length,2);assert.equal(fileQueries[1].assets_done,'1');
  console.log('REAL_CASE combined_cursor_exhaustion PASS');
  listFailure=true;await page.evaluate(()=>loadConversationPage(1));await page.waitForFunction(()=>S.listSyncError);assert.match(await page.locator('body').innerText(),/繁忙|稍后|刷新/);
  await page.evaluate(()=>loadConversationPage(1));await page.waitForFunction(()=>!S.listSyncError);
  console.log('REAL_CASE dependency_recovery_banner PASS');
  await page.evaluate(()=>{const tab=activeTab();tab.busy=true;tab.queued=false;tab.lastSyncedAt=0;document.dispatchEvent(new Event('visibilitychange'))});
  await page.waitForFunction(()=>activeTab().lastSyncedAt>0);console.log('REAL_CASE complex_background_return PASS');

  const library=await browser.newPage();let failedUpload=false;
  await library.route('**/api/**',route=>{const url=new URL(route.request().url());let status=200,json={};
   if(url.pathname.endsWith('/limits'))json={pagination:{default_page_size:24,max_page_size:100}};
   else if(url.pathname.endsWith('/library/items'))json={items:[],counts:{},revision:0,has_more:false};
   else if(url.pathname.endsWith('/library/uploads')&&route.request().method()==='POST'){failedUpload=true;status=422;json={detail:'ZIP 内没有 manifest.json。请下载角色示例包补全后重试'};}
   return route.fulfill({status,json});});
  await library.goto(process.env.TEST_BASE+'library.html');await library.locator('#open-upload').click();
  await library.locator('#zip-file').setInputFiles({name:'bad.zip',mimeType:'application/zip',buffer:Buffer.from('PK bad')});
  await library.waitForFunction(()=>document.querySelector('#upload-progress').textContent.includes('manifest.json'));
  assert(failedUpload);assert.match(await library.locator('#upload-progress').innerText(),/示例|补全|修改/);
  console.log('REAL_CASE invalid_material_guidance PASS');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
