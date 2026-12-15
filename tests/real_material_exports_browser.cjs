/* Live Nginx, API, worker and object store; no route interception or fixtures. */
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
(async()=>{
 const base=process.env.XIAOBAI_REAL_FRONTEND||'http://127.0.0.1/updream-video-agent-ds';
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const context=await browser.newContext({viewport:{width:1440,height:1000},acceptDownloads:true});
  await context.addCookies(JSON.parse(process.env.EXPORT_TEST_COOKIES).map(cookie=>({...cookie,url:base+'/'})));
  const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(String(error)));
  await page.goto(base+'/library.html#exports');
  await page.locator('[data-job-id="'+process.env.EXPORT_TEST_JOB+'"][data-status="completed"]').waitFor();
  await page.locator('[data-close="export-center"]').click();
  await page.locator('[data-export-id]').first().check();
  await page.locator('#export-selected').click();
  const accepted=page.waitForResponse(response=>response.url().endsWith('/api/library/exports')&&response.request().method()==='POST'&&response.status()===202);
  await page.locator('#export-confirm-submit').click();const job=await (await accepted).json();
  const row=page.locator('[data-job-id="'+job.id+'"]');
  await row.locator('[data-download]:visible').waitFor({timeout:180000});
  await page.reload();await page.locator('#open-export-center').click();
  await row.locator('[data-download]:visible').waitFor();
  const downloaded=page.waitForEvent('download',{timeout:120000});await row.locator('[data-download]').click();
  const download=await downloaded;assert.equal(await download.failure(),null);
  const file=await download.path(),sha=crypto.createHash('sha256');let size=0;
  for await(const block of fs.createReadStream(file)){sha.update(block);size+=block.length}
  const digest=sha.digest('hex');await download.delete();
  await page.screenshot({path:process.env.EXPORT_TEST_SCREENSHOT,fullPage:true});
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({job_id:job.id,sha256:digest,size,history_restored:true,download_scratch_removed:true}));
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
