/* Live Nginx, API, worker and object store; no route interception or fixtures. */
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
(async()=>{
 const base=process.env.XIAOBAI_REAL_FRONTEND||'http://127.0.0.1/updream-video-agent-ds';
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const context=await browser.newContext({viewport:{width:320,height:568},hasTouch:true,isMobile:true,acceptDownloads:true});
  await context.addCookies(JSON.parse(process.env.EXPORT_TEST_COOKIES).map(cookie=>({...cookie,url:base+'/'})));
  const page=await context.newPage(),errors=[],polls=[];let interval=null;
  page.on('response',async response=>{if(response.request().method()==='GET'&&new URL(response.url()).pathname.endsWith('/api/library/exports')){const body=await response.json().catch(()=>null);if(body){interval=body.poll_seconds;polls.push(Date.now())}}});
  page.on('pageerror',error=>errors.push(String(error)));
  await page.goto(base+'/library.html#exports');
  const ordinaryHttp=await page.evaluate(()=>!isSecureContext&&typeof crypto.randomUUID==='undefined');
  if(process.env.EXPORT_TEST_REQUIRE_ORDINARY_HTTP==='1')assert(ordinaryHttp,'Live acceptance must use an ordinary HTTP origin');
  await page.locator('[data-job-id="'+process.env.EXPORT_TEST_JOB+'"][data-status="completed"]').waitFor();
  await page.locator('[data-close="export-center"]').click();
  await page.locator('[data-export-id]').first().check();
  await page.locator('#export-selected').click();
  const mobileGeometry=await page.locator('#export-confirm').evaluate(dialog=>{
   const r=dialog.getBoundingClientRect(),button=dialog.querySelector('#export-confirm-submit'),b=button.getBoundingClientRect();
   return {viewport:innerWidth,width:r.width,inside:r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight,button_visible:b.left>=0&&b.right<=innerWidth&&b.top>=0&&b.bottom<=innerHeight&&document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button};
  });
  assert(mobileGeometry.inside&&mobileGeometry.button_visible,'live mobile submit button is outside the viewport');
  await page.screenshot({path:process.env.EXPORT_TEST_SCREENSHOT.replace(/\.png$/, '-confirm.png')});
  const accepted=page.waitForResponse(response=>response.url().endsWith('/api/library/exports')&&response.request().method()==='POST'&&response.status()===202);
  await page.locator('#export-confirm-submit').tap();const job=await (await accepted).json();
  const row=page.locator('[data-job-id="'+job.id+'"]');
  await row.locator('[data-download]:visible').waitFor({timeout:180000});
  assert.equal(interval,1,'live API did not advertise one-second progress');
  const automaticPolls=polls.slice(1).map((time,index)=>time-polls[index]).filter(gap=>gap>=900&&gap<2500);
  assert(automaticPolls.length,'live task did not automatically poll at about one second');
  assert.match(await row.locator('[data-progress]').textContent(),/总耗时 \d+ 秒/);
  await page.reload(); // #exports restores the modal automatically.
  await row.locator('[data-download]:visible').waitFor();
  const downloaded=page.waitForEvent('download',{timeout:120000});await row.locator('[data-download]').click();
  const download=await downloaded;assert.equal(await download.failure(),null);
  const file=await download.path(),sha=crypto.createHash('sha256');let size=0;
  for await(const block of fs.createReadStream(file)){sha.update(block);size+=block.length}
  const digest=sha.digest('hex');await download.delete();
  await page.screenshot({path:process.env.EXPORT_TEST_SCREENSHOT,fullPage:true});
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({job_id:job.id,sha256:digest,size,history_restored:true,download_scratch_removed:true,ordinary_http:ordinaryHttp,mobile_confirmation:mobileGeometry,poll_seconds:interval,automatic_poll_intervals_ms:automaticPolls}));
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
