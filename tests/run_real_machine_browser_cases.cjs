const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const {begin}=require('./browser_contract_trace.cjs');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();const fileQueries=[];let listFailure=false;
  const traffic=[],libraryTraffic=[];
  function record(route, rows) {
    const req=route.request(),url=new URL(req.url());
    assert.equal(url.origin,new URL(process.env.TEST_BASE).origin);
    assert(rows.length<120);
    rows.push({method:req.method(),path:url.pathname});
  }
  function observe(selector,rows=traffic) {
    const finish=begin(selector,'chromium.frontend');
    const offset=rows.length;
    return (expected,verify)=>{
      const calls=rows.slice(offset);
      finish({
        route(){
          assert(calls.length>0);
          for(const req of calls)assert(req.path.startsWith('/api/'));
          return calls.length;
        },
        unique(){
          const writes=calls.filter(req=>req.method!=='GET');
          assert.deepEqual(writes,expected);
          return writes.length;
        },
        identity(){return verify(calls)}
      });
    };
  }
  await page.route('**/api/**',route=>{
   record(route,traffic);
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
  const finish0=observe('mixed_media_preview');
  await page.goto(process.env.TEST_BASE+'?conversation=complex');await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  await page.evaluate(()=>{const tab=activeTab();tab.history=[{kind:'media',id:'mixed',jobStatus:'已完成',items:[{type:'image',label:'图',url:'./fixture.png'},{type:'video',label:'视频',url:'./fixture.mp4'}]}];renderChatStream()});
  assert.equal(await page.locator('#chat img').count(),1);assert.equal(await page.locator('#chat video').count(),1);

  const media=await page.locator('#chat img,#chat video').evaluateAll(nodes=>nodes.map(el=>el.getAttribute('src')));
  finish0([],calls=>{
    assert(calls.some(req=>req.path.includes('/conversations/complex/')));
    assert(media.some(url=>url&&url.endsWith('fixture.png')));
    assert(media.some(url=>url&&url.endsWith('fixture.mp4')));
    return media.length;
  });
  console.log('REAL_CASE mixed_media_preview PASS');
  const finish1=observe('combined_cursor_exhaustion');
  await page.evaluate(async()=>{await BackendAdapter.listFiles('complex',1);await BackendAdapter.listFiles('complex',2)});
  assert.equal(fileQueries.length,2);assert.equal(fileQueries[1].assets_done,'1');

  finish1([],calls=>{
    assert.equal(calls.filter(req=>req.path==='/api/conversations/complex/files').length,2);
    assert.equal(fileQueries[1].workspace_cursor,'next');
    return fileQueries.length;
  });
  console.log('REAL_CASE combined_cursor_exhaustion PASS');
  const finish2=observe('dependency_recovery_banner');
  listFailure=true;await page.evaluate(()=>loadConversationPage(1));await page.waitForFunction(()=>S.listSyncError);assert.match(await page.locator('body').innerText(),/繁忙|稍后|刷新/);
  await page.evaluate(()=>loadConversationPage(1));await page.waitForFunction(()=>!S.listSyncError);

  finish2([],calls=>{
    const loads=calls.filter(req=>req.path==='/api/conversations');
    assert.equal(loads.length,2);
    assert(!listFailure);
    return loads.length;
  });
  console.log('REAL_CASE dependency_recovery_banner PASS');
  const finish3=observe('complex_background_return');
  await page.evaluate(()=>{const tab=activeTab();tab.busy=true;tab.queued=false;tab.lastSyncedAt=0;document.dispatchEvent(new Event('visibilitychange'))});
  await page.waitForFunction(()=>activeTab().lastSyncedAt>0);
  finish3([],calls=>{
    const sync=calls.filter(req=>req.path.startsWith('/api/conversations/complex/'));
    assert(sync.length>0);
    return sync.length;
  });
  console.log('REAL_CASE complex_background_return PASS');

  const library=await browser.newPage();let failedUpload=false;
  await library.route('**/api/**',route=>{record(route,libraryTraffic);const url=new URL(route.request().url());let status=200,json={};
   if(url.pathname.endsWith('/limits'))json={pagination:{default_page_size:24,max_page_size:100}};
   else if(url.pathname.endsWith('/library/items'))json={items:[],counts:{},revision:0,has_more:false};
   else if(url.pathname.endsWith('/library/uploads')&&route.request().method()==='POST'){failedUpload=true;status=422;json={detail:'ZIP 内没有 manifest.json。请下载角色示例包补全后重试'};}
   return route.fulfill({status,json});});
  const finish4=observe('invalid_material_guidance',libraryTraffic);
  await library.goto(process.env.TEST_BASE+'library.html');await library.locator('#open-upload').click();
  await library.locator('#zip-file').setInputFiles({name:'bad.zip',mimeType:'application/zip',buffer:Buffer.from('PK bad')});
  await library.waitForFunction(()=>document.querySelector('#upload-progress').textContent.includes('manifest.json'));
  assert(failedUpload);assert.match(await library.locator('#upload-progress').innerText(),/示例|补全|修改/);

  finish4([{method:'POST',path:'/api/library/uploads'}],calls=>{
    assert(failedUpload);
    assert(calls.some(req=>req.path==='/api/library/items'));
    return calls.filter(req=>req.path==='/api/library/uploads').length;
  });
  console.log('REAL_CASE invalid_material_guidance PASS');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
