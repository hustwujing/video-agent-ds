const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();let imageRequests=0,failRequests=0,release;
  const pending=new Promise(resolve=>release=resolve);
  await page.route('**/api/**',async route=>{
   const u=new URL(route.request().url());let json=[];
   if(u.pathname.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
   else if(u.pathname.endsWith('/conversations'))json=[{id:'conversation',title:'media refresh'}];
   else if(u.pathname.endsWith('/history'))json={events:[],more:false};
   else if(u.pathname.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   await route.fulfill({json});
  });
  await page.route('**/preview-fixture.png',async route=>{imageRequests++;await pending;await route.fulfill({contentType:'image/png',body:png})});
  await page.route('**/preview-next.png',route=>route.fulfill({contentType:'image/png',body:png}));
  await page.route('**/assets/fail*',route=>{failRequests++;return route.fulfill(failRequests===1?{status:404,body:'missing'}:{contentType:'image/png',body:png})});
  await page.route('**/video-fixture.mp4',route=>route.fulfill({contentType:'video/mp4',body:fs.readFileSync('.data/sample.mp4')}));
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');
  await page.waitForFunction(()=>typeof activeTab==='function'&&activeTab()?.lastSyncedAt);
  await page.evaluate(()=>{
   const tab=activeTab();tab.history=[{kind:'media',id:'completed-image',title:'生成参考图',jobStatus:'已完成',items:[{type:'image',label:'ref_img_01_v1.png',url:'./preview-fixture.png'}]}];
   tab.view={overview:{title:'镜头刷新',total_shots:1},readable_shots:[],bound_characters:[],artifacts:[{id:'cover',kind:'image',label:'封面',url:'./preview-fixture.png'}]};
   tab.jobs.set('generation',{job_id:'generation',kind:'run_generation',phase:'生成镜头',status:'running',started_at:Date.now(),progress_log:[{message:'日志1'}]});
   renderChatStream();renderArchiveStrip();
   window.savedImages=[...document.querySelectorAll('#chat img,#archive img')];window.mediaRemovals=0;
   window.savedDetails=document.querySelector('.progress-logs');savedDetails.open=true;
   new MutationObserver(records=>{for(const record of records)for(const node of record.removedNodes)if(savedImages.some(img=>node===img||node.contains?.(img)))window.mediaRemovals++}).observe(document.querySelector('#studio'),{childList:true,subtree:true});
  });
  await page.waitForTimeout(100);const initialRequests=imageRequests;assert(initialRequests>0);
  for(let i=0;i<20;i++)await page.evaluate(n=>{
   const tab=activeTab();tab.jobs.get('generation').latest_message='正在生成第'+n+'镜';tab.history[0].title='生成参考图 · '+n;tab.view.artifacts[0].label='封面 · '+n;
   tab.jobs.get('generation').progress_log.push({message:'日志'+n});
   renderChatStream();renderArchiveStrip();
  },i);
  assert(await page.evaluate(()=>savedImages.every(img=>img.isConnected)),'refresh detached a pending image');
  assert.equal(await page.evaluate(()=>mediaRemovals),0,'media ancestor was removed');assert.equal(imageRequests,initialRequests,'refresh restarted image requests');
  assert(await page.evaluate(()=>savedDetails.isConnected&&savedDetails.open),'refresh reset expanded details');
  release();await page.waitForFunction(()=>savedImages.every(img=>img.complete&&img.naturalWidth>0));
  await page.evaluate(()=>{window.savedCardImage=document.querySelector('.media-card-img');activeTab().history[0].items[0].url='./preview-next.png';renderChatStream()});
  assert(await page.evaluate(()=>document.querySelector('.media-card-img')!==savedCardImage),'changed source reused stale image');
  await page.evaluate(()=>{activeTab().history[0].items[0].url='./api/conversations/conversation/assets/fail';renderChatStream()});
  await page.getByRole('button',{name:'重新加载',exact:true}).waitFor();assert.equal(failRequests,1);
  await page.evaluate(()=>{for(let i=0;i<5;i++)renderChatStream()});assert.equal(failRequests,1,'failed image entered automatic retry loop');
  await page.getByRole('button',{name:'重新加载',exact:true}).click();await page.waitForFunction(()=>document.querySelector('.media-card-img')?.naturalWidth>0);assert.equal(failRequests,2);
  await page.evaluate(()=>{activeTab().history.push({kind:'media',id:'video',jobStatus:'已完成',items:[{type:'video',label:'sample',url:'./video-fixture.mp4'}]});renderChatStream()});
  const video=page.locator('#entry-video video');await video.evaluate(async v=>{v.muted=true;v.loop=true;await v.play();window.savedVideo=v});
  await page.evaluate(()=>{for(let i=0;i<20;i++){activeTab().history.at(-1).title='样片 '+i;renderChatStream()}});
  assert(await page.evaluate(()=>document.querySelector('#entry-video video')===savedVideo&&!savedVideo.paused),'refresh reset video playback');
  console.log('PASS: 20 pending-image refreshes preserve nodes/requests, new source replaces image, failure offers bounded manual retry, video playback stays connected');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
