/* Live Nginx, API, worker and object store; no mocked response or replacement submission. */
const {chromium}=require('playwright');
const {redirectedDownload}=require('./material_export_browser_download.cjs');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
const path=require('node:path');
function privateRead(file){
 const stat=fs.lstatSync(file);assert(stat.isFile()&&!stat.isSymbolicLink()&&stat.size<=131072&&(stat.mode&0o077)===0);
 return JSON.parse(fs.readFileSync(file,'utf8'));
}
function original(file,value){
 const raw=JSON.stringify(value)+'\n';assert(Buffer.byteLength(raw)<=131072);
 const fd=fs.openSync(file,fs.constants.O_WRONLY|fs.constants.O_CREAT|fs.constants.O_EXCL|fs.constants.O_NOFOLLOW,0o600);
 try{fs.writeFileSync(fd,raw);fs.fsyncSync(fd)}finally{fs.closeSync(fd)}
 const parent=fs.openSync(path.dirname(file),fs.constants.O_RDONLY|fs.constants.O_DIRECTORY|fs.constants.O_NOFOLLOW);
 try{fs.fsyncSync(parent)}finally{fs.closeSync(parent)}
}
(async()=>{
 const base=process.env.XIAOBAI_REAL_FRONTEND||'http://127.0.0.1/updream-video-agent-ds';
 const owned=process.env.EXPORT_TEST_PRIVATE_DIR;assert(owned&&path.isAbsolute(owned));
 const directory=fs.lstatSync(owned);assert(directory.isDirectory()&&!directory.isSymbolicLink()&&(directory.mode&0o077)===0);
 const session=privateRead(path.join(owned,'session.json'));
 assert(/^[a-f0-9]{32}$/.test(session.owner_id)&&session.cookies.length===1&&session.cookies[0].name==='xiaobai_session');
 const maxBytes=Number(process.env.EXPORT_TEST_MAX_BYTES);assert(Number.isSafeInteger(maxBytes)&&maxBytes>0&&maxBytes<=2**40+512*1024**2);
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox'],downloadsPath:owned});
 try{
  const context=await browser.newContext({viewport:{width:320,height:568},hasTouch:true,isMobile:true,acceptDownloads:true});
  await context.addCookies(session.cookies.map(cookie=>({...cookie,url:base+'/'})));
  const page=await context.newPage(),errors=[],polls=[];let interval=null;
  let exportPosts=0,intent=null,intentFailure=false;
  const readOnly=process.env.EXPORT_TEST_READ_ONLY==='1';
  // Request-only journal barrier. Continue the exact browser request unchanged;
  // no response mocking, request-ID rewriting, retry or alternate submission.
  await page.route('**/api/library/exports',async route=>{
   const request=route.request();if(request.method()!=='POST')return route.continue();
   try{
    assert(++exportPosts===1&&!readOnly,'unexpected extra export submission');
    const raw=request.postData();assert(raw&&Buffer.byteLength(raw)<=65536);
    intent=JSON.parse(raw);assert(/^[A-Za-z0-9_-]{8,80}$/.test(intent.request_id));
    assert(intent.scope==='selected'&&Array.isArray(intent.item_ids)&&intent.item_ids.length===1&&/^[a-f0-9]{32}$/.test(intent.item_ids[0]));
    original(path.join(owned,'browser-intent.json'),{owner_id:session.owner_id,body:intent});
    await route.continue();
   }catch(error){intentFailure=true;await route.abort('aborted')}
  });
  page.on('response',async response=>{if(response.request().method()==='GET'&&new URL(response.url()).pathname.endsWith('/api/library/exports')){const body=await response.json().catch(()=>null);if(body){interval=body.poll_seconds;polls.push(Date.now())}}});
  page.on('pageerror',error=>errors.push(String(error)));
  await page.goto(base+'/library.html#exports');
  const ordinaryHttp=await page.evaluate(()=>!isSecureContext&&typeof crypto.randomUUID==='undefined');
  if(process.env.EXPORT_TEST_REQUIRE_ORDINARY_HTTP==='1')assert(ordinaryHttp,'Live acceptance must use an ordinary HTTP origin');
  await page.locator('[data-job-id="'+process.env.EXPORT_TEST_JOB+'"][data-status="completed"]').waitFor();
  let job={id:process.env.EXPORT_TEST_JOB},row=page.locator('[data-job-id="'+process.env.EXPORT_TEST_JOB+'"]');
  let mobileGeometry=null,automaticPolls=[];
  if(!readOnly){
   await page.locator('[data-close="export-center"]').click();
   await page.locator('[data-export-id]').first().check();
   await page.locator('#export-selected').click();
   mobileGeometry=await page.locator('#export-confirm').evaluate(dialog=>{
    const r=dialog.getBoundingClientRect(),button=dialog.querySelector('#export-confirm-submit'),b=button.getBoundingClientRect();
    return {viewport:innerWidth,width:r.width,inside:r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight,button_visible:b.left>=0&&b.right<=innerWidth&&b.top>=0&&b.bottom<=innerHeight&&document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button};
   });
   assert(mobileGeometry.inside&&mobileGeometry.button_visible,'live mobile submit button is outside the viewport');
   await page.screenshot({path:process.env.EXPORT_TEST_SCREENSHOT.replace(/\.png$/, '-confirm.png')});
   const accepted=page.waitForResponse(response=>response.url().endsWith('/api/library/exports')&&response.request().method()==='POST'&&response.status()===202);
   await page.locator('#export-confirm-submit').tap();job=await (await accepted).json();
   assert(!intentFailure&&intent&&/^[a-f0-9]{32}$/.test(job.id));
   original(path.join(owned,'browser-receipt.json'),{owner_id:session.owner_id,request_id:intent.request_id,job_id:job.id});
   row=page.locator('[data-job-id="'+job.id+'"]');
   await row.locator('[data-download]:visible').waitFor({timeout:180000});
   assert.equal(interval,1,'live API did not advertise one-second progress');
   automaticPolls=polls.slice(1).map((time,index)=>time-polls[index]).filter(gap=>gap>=900&&gap<2500);
   assert(automaticPolls.length,'live task did not automatically poll at about one second');
  }
  assert.match(await row.locator('[data-progress]').textContent(),/总耗时 \d+ 秒/);
  await page.reload(); // #exports restores the modal automatically.
  await row.locator('[data-download]:visible').waitFor();
  const downloadPath='./api/library/exports/'+job.id+'/download';
  assert((await row.locator('[data-download]').getAttribute('href'))===downloadPath,'unexpected download entry');
  const download=await redirectedDownload(page,row.locator('[data-download]'),new URL(downloadPath,base+'/').href);
  const target=new URL(download.url());
  assert(target.protocol==='https:'&&target.origin===process.env.EXPORT_TEST_BOSS_ORIGIN&&
         target.searchParams.has('X-Amz-Signature'),'unexpected private object handoff');
  const file=await download.path(),sha=crypto.createHash('sha256');let size=0;
  for await(const block of fs.createReadStream(file)){sha.update(block);size+=block.length;assert(size<=maxBytes,'browser download exceeds configured archive bound')}
  const digest=sha.digest('hex');await download.delete();
  await page.screenshot({path:process.env.EXPORT_TEST_SCREENSHOT,fullPage:true});
  assert.deepEqual(errors,[]);
  assert.equal(exportPosts,readOnly?0:1);
  assert(!intentFailure);
  console.log(JSON.stringify({job_id:job.id,request_id:intent?.request_id,submit_count:exportPosts,sha256:digest,size,history_restored:true,download_scratch_removed:true,ordinary_http:ordinaryHttp,mobile_confirmation:mobileGeometry,poll_seconds:interval,automatic_poll_intervals_ms:automaticPolls.slice(0,300)}));
 }finally{await browser.close()}
})().catch(error=>{console.error(JSON.stringify({event:'export.browser.failed',error_type:error.name,reason:'owned_browser_verification_failed'}));process.exitCode=1});
