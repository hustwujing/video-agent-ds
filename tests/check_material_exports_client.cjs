/* Real Chromium contract with controlled HTTP responses; not a live API claim. */
const {chromium}=require('playwright');
const {redirectedDownload}=require('./material_export_browser_download.cjs');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const http=require('node:http');
const {begin}=require('./browser_contract_trace.cjs');
(async()=>{
 const root=path.resolve(__dirname,'../frontend');
 let ownedPath=null,redirects=0,downloads=0;
 const server=http.createServer((request,response)=>{
  // Native new-window downloads may bypass Playwright page.route in Chromium.
  if(request.method==='GET'&&ownedPath&&request.url===ownedPath){
   redirects++;
   response.writeHead(307,{Location:privateObject,'Cache-Control':'no-store'}).end();return;
  }
  if(request.method==='GET'&&request.url==='/private/owned.zip'){
   downloads++;
   response.writeHead(200,{'Content-Disposition':'attachment; filename="owned.zip"','Content-Type':'application/zip'});
   response.end(Buffer.from('PK-owned-test'));return;
  }
  const name=new URL(request.url,'http://localhost').pathname.replace(/^\//,'')||'library.html';
  if(!/^[a-zA-Z0-9.-]+$/.test(name)){response.writeHead(404).end();return}
  const file=path.join(root,name);if(!fs.existsSync(file)){response.writeHead(404).end();return}
  response.setHeader('Content-Type',name.endsWith('.js')?'application/javascript':name.endsWith('.css')?'text/css':'text/html');response.end(fs.readFileSync(file));
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const privateObject='http://127.0.0.1:'+server.address().port+'/private/owned.zip';
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server','--host-resolver-rules=MAP export.insecure.test 127.0.0.1']});
 try{
  const page=await browser.newPage({viewport:{width:1440,height:1050},hasTouch:true}),errors=[];page.setDefaultTimeout(20000);
  page.on('pageerror',error=>errors.push(String(error)));
  const a='a'.repeat(32),b='b'.repeat(32),owner='f'.repeat(32);let jobs=[],posts=[],rejectFirst=true,cancellations=0,reads=0,delayList=false,detailReads=0,rejectList=false;
  function verify(finish, submissions, expectedJobs, canceled, details) {
   finish({
    route(){
      assert(reads>0&&reads<120);
      assert.equal(detailReads,details);
      assert.deepEqual(errors,[]);
      return reads+detailReads;
    },
    unique(){
      assert.equal(posts.length,submissions);
      assert.equal(cancellations,canceled);
      assert.equal(jobs.length,expectedJobs);
      assert.equal(new Set(posts.map(post=>post.request_id)).size,expectedJobs);
      return jobs.length;
    },
    identity(){
      assert.deepEqual(posts[0],posts[1]);
      assert.deepEqual(posts[1].item_ids,[a,b]);
      assert.deepEqual(jobs.map(job=>job.request),posts.slice(1).reverse().map(post=>post.request_id));
      return posts.length;
    }
   });
  }
  const submittedAt=[];
  const material=(id,kind,title)=>({id,kind,title,description:'完整保留原始文件和版本',tags:['示例'],readiness:'ready',file_count:6,size_bytes:20480,preview_url:null});
  await page.route('**/api/**',async route=>{
   const request=route.request(),url=new URL(request.url()),pathname=url.pathname;
   if(pathname==='/api/limits')return route.fulfill({json:{pagination:{default_page_size:24,max_page_size:100}}});
   if(pathname==='/api/library/items')return route.fulfill({json:{items:url.searchParams.has('cursor')?[material(b,'shared','共享声音与平台资源')]:[material(a,'blueprint','雨夜的小故事')],counts:{blueprint:1,shared:1},revision:8,has_more:!url.searchParams.has('cursor'),next_cursor:url.searchParams.has('cursor')?null:'page2'}});
   if(pathname==='/api/library/exports'&&request.method()==='POST'){
    const body=request.postDataJSON();posts.push(body);submittedAt.push(Date.now());
    if(rejectFirst){rejectFirst=false;return route.fulfill({status:429,headers:{'Retry-After':'5'},json:{error:{message:'导出任务较多，请稍后重试；你的选择会保留',code:'export_queue_full',phase:'material_export',side_effect_state:'none',retryable:true}}})}
    let job=jobs.find(job=>job.request===body.request_id);
    if(!job){job={id:String(jobs.length+1).padStart(32,'0'),request:body.request_id,scope:body.scope,total:body.scope==='all'?2:body.item_ids.length,processed:0,byte_count:0,status:'queued',phase:'queued',created_at:new Date().toISOString()};jobs.unshift(job)}
    return route.fulfill({status:202,json:job});
   }
   if(pathname==='/api/library/exports'){
    reads++;if(rejectList){rejectList=false;return route.fulfill({status:503,headers:{'Retry-After':'5'},json:{detail:'controlled unavailable'}})}
    const items=structuredClone(url.searchParams.has('cursor')?[]:jobs);
    if(delayList){delayList=false;await new Promise(resolve=>setTimeout(resolve,800))}
    return route.fulfill({json:{owner_id:owner,items,poll_seconds:1,selection_limit:500,has_more:items.length>0,next_cursor:items.length?'1':null}});
   }
   if(/^\/api\/library\/exports\/[a-f0-9]{32}$/.test(pathname)&&request.method()==='GET'){detailReads++;const job=jobs.find(job=>job.id===pathname.split('/').at(-1));return route.fulfill({json:{...job,download_url:'.'+pathname+'/download'}})}
   if(pathname.endsWith('/cancel')){cancellations++;const id=pathname.split('/').at(-2),job=jobs.find(job=>job.id===id);job.status='cancelled';job.phase='cancelled';return route.fulfill({json:job})}
   return route.fulfill({status:404,json:{detail:'not found'}});
  });
  const base='http://export.insecure.test:'+server.address().port;
  const finish1=begin('cross_page_selection_idempotent_waiting','chromium.material_exports');
  await page.goto(base+'/library.html');await page.locator('[data-export-id="'+a+'"]').check();
  assert.equal(await page.locator('#detail[open]').count(),0,'select opened item detail');
  await page.locator('[data-page="2"]').click();await page.locator('[data-export-id="'+b+'"]').check();
  assert.match(await page.locator('#export-selection-count').textContent(),/2 份/);
  assert.equal(await page.evaluate(()=>isSecureContext),false);
  assert.equal(await page.evaluate(()=>typeof crypto.randomUUID),'undefined');
  const finish0=begin('ordinary_http_submit_and_visible_local_failure','chromium.material_exports');
  await page.locator('#export-selected').click();
  await page.evaluate(()=>{window.savedExportRandom=crypto.getRandomValues;crypto.getRandomValues=()=>{throw Error('controlled unavailable random')}});
  await page.locator('#export-confirm-submit').click();
  await page.locator('#export-confirm-error:visible').waitFor();assert.equal(posts.length,0);
  assert.match(await page.locator('#export-confirm-error').textContent(),/已选素材仍然保留/);
  await page.evaluate(()=>{crypto.getRandomValues=window.savedExportRandom;delete window.savedExportRandom});
  await page.locator('#export-confirm-submit').click();
  await page.locator('#export-center-notice').filter({hasText:'导出任务较多'}).waitFor();assert.equal(posts.length,1);
  await page.waitForTimeout(1800);assert.equal(posts.length,1,'retry ignored Retry-After');
  // Focus resumes and manual checks must reuse the original retry deadline.
  await page.evaluate(()=>{window.oldRandom=Math.random;Math.random=()=>0.95});
  for(let i=0;i<16&&posts.length===1;i++){
   await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
   await page.waitForTimeout(350);
  }
  await page.evaluate(()=>{Math.random=window.oldRandom;delete window.oldRandom});
  await page.locator('[data-job-id]').waitFor({timeout:2000});
  assert(submittedAt[1]-submittedAt[0]>=4900,'export retried before Retry-After');
  assert(submittedAt[1]-submittedAt[0]<8500,'focus postponed the original retry deadline');
  assert.equal(posts.length,2);assert.deepEqual(posts[0],posts[1]);assert.deepEqual(posts[1].item_ids,[a,b]);
  assert.match(posts[0].request_id,/^[a-f0-9]{32}$/);
  verify(finish0,2,1,0,0);
  assert.equal(await page.locator('#export-center [data-download]:visible').count(),0);
  verify(finish1,2,1,0,0);
  const finish2=begin('task_center_progress_reload_download_and_stable_dom','chromium.material_exports');
  jobs[0]={...jobs[0],status:'running',phase:'packing',processed:1,byte_count:10240};
  const autoStart=Date.now();
  await page.locator('[data-progress]').filter({hasText:'1 / 2'}).waitFor({timeout:3000});assert(Date.now()-autoStart<3000,'progress did not refresh automatically');
  const node=await page.locator('[data-job-id]').evaluate(element=>{element.dataset.identity='stable';return element.dataset.identity});assert.equal(node,'stable');
  jobs[0]={...jobs[0],status:'completed',phase:'completed',processed:2,completed_at:new Date().toISOString()};
  await page.locator('#export-center [data-download]:visible').waitFor();assert.equal(await page.locator('[data-job-id]').getAttribute('data-identity'),'stable');
  assert.match(await page.locator('[data-progress]').textContent(),/总耗时 \d+ 秒/);
  const doneReads=reads;await page.waitForTimeout(2200);assert.equal(reads,doneReads,'completed task continued polling');
  assert.equal(await page.locator('#export-center [data-download]').getAttribute('href'),'./api/library/exports/'+jobs[0].id+'/download');
  await page.reload();await page.locator('#open-export-center').click();await page.locator('#export-center [data-download]:visible').waitFor();
  const before=reads;await page.locator('[data-close="export-center"]').click();await page.waitForTimeout(1000);assert.equal(reads,before);
  verify(finish2,2,1,0,0);
  const finish3=begin('same_origin_private_download','chromium.material_exports');
  jobs[0]={...jobs[0],download_url:'https://unexpected.invalid/foreign'};
  ownedPath='/api/library/exports/'+jobs[0].id+'/download';
  await page.route(base+ownedPath,route=>route.continue());
  await page.locator('#open-export-center').click();
  await page.locator('#export-center [data-download]:visible').waitFor();
  assert.equal(await page.locator('#export-center [data-download]').getAttribute('href'),'.'+ownedPath);
  const download=await redirectedDownload(page,page.locator('#export-center [data-download]'),base+ownedPath);
  assert.equal(download.url(),privateObject);assert.equal(detailReads,1);assert.equal(redirects,1);
  assert.equal(downloads,1);assert.equal(download.suggestedFilename(),'owned.zip');
  assert.deepEqual(fs.readFileSync(await download.path()),Buffer.from('PK-owned-test'));
  verify(finish3,2,1,0,1);
  await page.locator('[data-close="export-center"]').click();
  const finish4=begin('all_library_cancel_failure_pagination_and_mobile','chromium.material_exports');
  await page.locator('#export-all').click();delayList=true;await page.locator('#export-confirm-submit').click();
  await page.locator('[data-title]').filter({hasText:'全库素材导出'}).waitFor();assert.equal(posts.at(-1).scope,'all');assert.deepEqual(posts.at(-1).item_ids,[]);
  page.once('dialog',dialog=>dialog.accept());await page.locator('[data-cancel]:visible').click();
  await page.locator('[data-state]').filter({hasText:'已取消'}).waitFor();assert.equal(cancellations,1);
  jobs[0]={...jobs[0],status:'failed',phase:'failed',error:{message:'素材原包校验失败，未生成可下载导出包'}};
  await page.locator('#export-refresh').click();await page.locator('[data-error]:visible').waitFor();
  assert.match(await page.locator('[data-error]:visible').textContent(),/校验失败/);
  await page.screenshot({path:process.env.EXPORT_SCREENSHOT||path.resolve(__dirname,'../.data/export-center-desktop.png'),fullPage:true});
  await page.setViewportSize({width:390,height:844});assert(await page.locator('#export-center').evaluate(element=>element.getBoundingClientRect().width<=window.innerWidth));
  await page.screenshot({path:process.env.EXPORT_MOBILE_SCREENSHOT||path.resolve(__dirname,'../.data/export-center-mobile.png'),fullPage:true});
  await page.locator('#export-next').click();await page.locator('.export-empty').waitFor();await page.locator('#export-prev').click();await page.locator('[data-job-id]').first().waitFor();
  assert.deepEqual(errors,[]);verify(finish4,3,2,1,1);
  const finish5=begin('one_second_polling_pauses_and_failure_backoff','chromium.material_exports');
  jobs[0]={...jobs[0],status:'queued',phase:'queued',error:null,completed_at:null};
  await page.locator('#export-refresh').click();await page.locator('[data-progress]').filter({hasText:'等待开始打包'}).waitFor();
  const activeReads=reads;await page.waitForTimeout(2400);assert(reads>=activeReads+2&&reads<=activeReads+3,'polling was not approximately once per second');
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'))});
  const hiddenReads=reads;await page.waitForTimeout(1600);assert.equal(reads,hiddenReads,'hidden page kept polling');
  await page.evaluate(()=>{delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))});
  await page.waitForTimeout(1500);assert(reads>hiddenReads,'visible page did not resume');
  await page.context().setOffline(true);await page.waitForTimeout(200);
  const offlineReads=reads;await page.waitForTimeout(1600);assert.equal(reads,offlineReads,'offline page kept polling');
  await page.context().setOffline(false);await page.waitForTimeout(1500);
  rejectList=true;await page.locator('#export-refresh').click();await page.locator('#export-center-notice').filter({hasText:'进度暂未同步'}).waitFor();
  const failedReads=reads;
  await page.evaluate(()=>{for(let i=0;i<5;i++)window.dispatchEvent(new Event('focus'))});
  await page.waitForTimeout(2400);assert.equal(reads,failedReads,'failure/focus bypassed backoff');
  await page.locator('#export-refresh').click();await page.locator('#export-refresh').waitFor({state:'visible'});
  await page.locator('[data-close="export-center"]').click();const closedReads=reads;await page.waitForTimeout(1600);assert.equal(reads,closedReads,'closed center kept polling');
  assert.deepEqual(errors,[]);verify(finish5,3,2,1,1);
  const finish6=begin('mobile_confirmation_visible_actions_and_scroll','chromium.material_exports');
  for(const viewport of [{width:320,height:568},{width:390,height:844},{width:667,height:280},{width:320,height:260}]){
   await page.setViewportSize(viewport);await page.locator('#export-all').click();
   const geometry=await page.locator('#export-confirm').evaluate(dialog=>{
    const r=dialog.getBoundingClientRect(),button=dialog.querySelector('#export-confirm-submit'),b=button.getBoundingClientRect(),body=dialog.querySelector('.export-confirm-body');
    return {inside:r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight,buttonInside:b.left>=r.left&&b.right<=r.right&&b.top>=r.top&&b.bottom<=r.bottom,hit:document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button,overflow:body.scrollHeight>body.clientHeight};
   });
   assert(geometry.inside&&geometry.buttonInside&&geometry.hit,JSON.stringify({viewport,geometry}));
   if(viewport.height<=280){
    assert(geometry.overflow,'short viewport must allow scrolling the copy');
    await page.locator('.export-confirm-body').evaluate(element=>{element.scrollTop=element.scrollHeight});
    assert(await page.locator('.export-confirm-body').evaluate(element=>element.scrollTop>0),'confirmation copy cannot scroll');
   }
   if(viewport.width===320&&viewport.height===568)await page.screenshot({path:path.resolve(__dirname,'../.data/export-confirm-mobile-fixed.png')});
   const submitted=posts.length;await page.locator('#export-confirm-submit').tap();
   await page.waitForFunction(()=>document.querySelector('#export-center[open]'));
   await page.waitForTimeout(200);assert.equal(posts.length,submitted+1,'touch submission did not send POST');
   await page.locator('[data-close="export-center"]').click();
  }
  assert.deepEqual(errors,[]);verify(finish6,7,6,1,1);


 }finally{await browser.close();await new Promise(resolve=>server.close(resolve))}
})().catch(error=>{console.error(error);process.exitCode=1});
