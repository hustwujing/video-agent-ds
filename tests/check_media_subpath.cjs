const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();const mediaRequests=[];let rootRequests=0;
  await page.route('**/api/**',route=>{
   const url=new URL(route.request().url());
   if(!url.pathname.startsWith('/updream-video-agent-ds/'))rootRequests++;
   if(url.pathname.endsWith('/assets/image')){mediaRequests.push(url.pathname);return route.fulfill({contentType:'image/png',body:png});}
   if(url.pathname.endsWith('/assets/video')){mediaRequests.push(url.pathname);return route.fulfill({status:206,contentType:'video/mp4',headers:{'Content-Range':'bytes 0-0/1','Accept-Ranges':'bytes'},body:Buffer.from([0])});}
   let json=[];
   if(url.pathname.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
   else if(url.pathname.endsWith('/conversations'))json=[{id:'conversation',title:'subpath media'}];
   else if(url.pathname.endsWith('/history'))json={events:[],more:false};
   else if(url.pathname.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   return route.fulfill({json});
  });
  await page.goto(process.env.TEST_BASE);
  await page.waitForFunction(()=>typeof activeTab==='function'&&activeTab()?.lastSyncedAt);
  const resolved=await page.evaluate(()=>{
   const root='./api/conversations/conversation/assets/image';
   const tab=activeTab();tab.history=[{kind:'media',id:'historical',jobStatus:'已完成',items:[
    {type:'image',label:'历史图片',url:root},
    {type:'video',label:'历史视频',url:'./api/conversations/conversation/assets/video'},
   ]}];renderChatStream();
   return {endpoint:fileEndpoint(root)?.pathname,
    image:new URL(resolveMediaSrc(tab.history[0].items[0]),location.href).pathname,
    video:new URL(resolveMediaSrc(tab.history[0].items[1]),location.href).pathname};
  });
  assert.equal(resolved.endpoint,'/updream-video-agent-ds/api/conversations/conversation/assets/image');
  assert.match(resolved.image,/\/updream-video-agent-ds\/api\/conversations\/conversation\/assets\/image$/);
  assert.match(resolved.video,/\/updream-video-agent-ds\/api\/conversations\/conversation\/assets\/video$/);
  await page.waitForFunction(()=>document.querySelector('.media-card-img')?.naturalWidth>0);
  await page.waitForFunction(()=>document.querySelector('.video-box video')?.readyState>=1||performance.getEntriesByType('resource').some(r=>r.name.endsWith('/assets/video')));
  assert.equal(rootRequests,0,'historical media escaped the deployed application prefix');
  assert(mediaRequests.some(path=>path.endsWith('/assets/image')));
  assert(mediaRequests.some(path=>path.endsWith('/assets/video')));
  console.log('PASS: migrated relative image/video URLs stay under the deployed subpath');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
