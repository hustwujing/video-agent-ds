// Actual browser UI, controlled pre-admission rejection; no real import/model calls.
const {chromium}=require('playwright');const assert=require('node:assert/strict');
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage({serviceWorkers:'block'}),base=new URL(process.env.TEST_BASE);
 assert.equal(base.hostname,'127.0.0.1');let reads=0,writes=0,blocked=0;const errors=[],submitted=[],accepted=[];
 page.on('pageerror',error=>errors.push(error.message));
 await page.route('**/*',route=>{if(new URL(route.request().url()).origin!==base.origin){blocked++;return route.abort()}return route.continue()});
 await page.route('**/api/**',async route=>{
  const r=route.request(),url=new URL(r.url());
  if(r.method()==='POST'){
   assert(url.pathname.endsWith('/api/library/uploads'));writes++;
   const name=url.searchParams.get('filename');submitted.push(name);
   if(name==='uncertain.zip')return route.fulfill({status:503,json:{waiting:true,detail:'上传结果尚未确认',error:{phase:'execution',side_effect_state:'unknown'}}});
   if(name==='second.zip'&&submitted.filter(n=>n===name).length===1)return route.fulfill({status:503,headers:{'Retry-After':'2'},json:{waiting:true,detail:'素材上传名额暂满，本次文件尚未接收',error:{code:'api_upload_capacity',message:'素材上传名额暂满，本次文件尚未接收',phase:'admission',side_effect_state:'none',retryable:true,guidance:'请稍后再次上传，无需修改素材包',reference:'c'.repeat(32)}}});
   accepted.push(name);return route.fulfill({status:201,json:{id:name,upload_id:'attempt-'+writes,revision:writes}});
  }
  assert.equal(r.method(),'GET');reads++;
  if(url.pathname.includes('/items/'))return route.fulfill({json:{id:url.pathname.split('/').at(-1),tags:[],file_index:[],kind:'character',file_count:0}});
  return route.fulfill({json:url.pathname.endsWith('/limits')?{}:{items:[],counts:{blueprint:0,character:0,squad:0,shared:0},revision:1,has_more:false}});
 });
 await page.goto(new URL('library.html',base).href);await page.waitForFunction(()=>document.querySelector('#revision')?.textContent==='版本 1');
 await page.evaluate(()=>document.querySelector('#upload').showModal());
 const files=['first.zip','second.zip','third.zip'].map(name=>({name,mimeType:'application/zip',buffer:Buffer.from('owned fixture')}));
 await page.locator('#zip-file').setInputFiles(files);
 await page.waitForFunction(()=>!uploading&&uploadRetry.length===2);
 assert.deepEqual(submitted,['first.zip','second.zip']);assert.deepEqual(accepted,['first.zip']);
 const text=await page.locator('#upload-progress').innerText();
 assert.match(text,/名额暂满/);assert.match(text,/尚未接收/);assert.match(text,/无需修改/);assert.match(text,/排查编号 c{32}/);assert(!text.includes('修改后重试'));
 assert.equal(await page.locator('#zip-file').evaluate(n=>n.files.length),3);
 assert(await page.locator('#retry-upload').isVisible());assert(await page.locator('#zip-file').isEnabled());
 await page.waitForTimeout(150);assert.equal(writes,2,'Admission denial automatically repeated POST');
 await page.locator('#retry-upload').click();await page.waitForFunction(()=>!uploading&&document.querySelector('#upload-progress').textContent.includes('已完成 2 个'));
 assert.deepEqual(submitted,['first.zip','second.zip','second.zip','third.zip']);
 assert.deepEqual(accepted,['first.zip','second.zip','third.zip']);assert.equal(new Set(accepted).size,3);
 assert(await page.locator('#retry-upload').isHidden());assert.equal(await page.locator('#zip-file').evaluate(n=>n.files.length),0);
 await page.locator('#zip-file').setInputFiles({name:'uncertain.zip',mimeType:'application/zip',buffer:Buffer.from('owned unknown fixture')});
 await page.waitForFunction(()=>!uploading&&document.querySelector('#upload-progress').textContent.includes('尚未确认'));
 assert(await page.locator('#retry-upload').isHidden());assert.equal(await page.evaluate(()=>uploadRetry.length),0);
 assert.match(await page.locator('#upload-progress').innerText(),/先在上传记录中核对/);await page.waitForTimeout(150);assert.equal(writes,5);
 assert.deepEqual(errors,[]);assert.equal(blocked,0);
 const selector='library_upload_wait',execution=process.env.V6_BROWSER_EXECUTION_ID;
 for(const row of [
  {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
  {operation:'no_duplicate_side_effects',submit_count:writes,result_count:accepted.length},
  {operation:'original_identity_preserved',matched_count:1,upload_requests:writes,accepted_files:accepted.length,manual_retry:true,no_duplicate_accepted:true,unknown_not_retried:true},
 ])console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed',...row}));
 console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,blocked_external_requests:blocked,writes,reads}));
}finally{await browser.close()}})().catch(error=>{console.error(error);process.exitCode=1});
