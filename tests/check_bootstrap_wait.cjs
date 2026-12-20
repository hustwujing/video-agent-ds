const contract=require('./browser_contract_trace.cjs').frontend(__filename,['conversations'],[]);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=contract.page(await browser.newPage());await page.clock.install();let busy=true,lists=0;const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/**',route=>{
   const path=new URL(route.request().url()).pathname;
   if(path.endsWith('/conversations')){lists++;if(busy)return route.fulfill({status:503,headers:{'Retry-After':'30'},json:{detail:'busy'}});return route.fulfill({json:{items:[{id:'ready',title:'恢复成功'}],page:1,page_size:24,has_more:false}});}
   if(path.endsWith('/limits'))return route.fulfill({json:{browser:{idle_poll_ms:60000},sandbox_harnesses:[]}});
   if(path.endsWith('/history'))return route.fulfill({json:{events:[],more:false}});
   if(path.endsWith('/activity'))return route.fulfill({json:{running:false,queued:false,cursor:0}});
   if(path.endsWith('/studio/presets'))return route.fulfill({json:{items:[],page:1,has_more:false}});
   return route.fulfill({json:[]});
  });
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');
  await page.waitForFunction(()=>S.bootstrapFailures===1);
  assert.match(await page.locator('.opening-status').innerText(),/等待进入/);
  assert.equal(await page.locator('#entry-wait').isVisible(),true);
  assert.equal(await page.evaluate(()=>getComputedStyle(document.querySelector('.entry-wait__reel')).animationName),'entry-reel');
  assert(await page.locator('#entry-wait-retry').isDisabled(),'manual retry ignored Retry-After');
  await page.locator('#entry-wait-write').click();
  await page.locator('#entry-wait-draft').fill('高峰期输入草稿');
  assert.equal(await page.evaluate(()=>localStorage.getItem('xiaobai:entry-draft')),'高峰期输入草稿');
  busy=false;await page.clock.fastForward(61000);
  await page.waitForFunction(()=>S.bootstrapReady && activeTab()?.lastSyncedAt);
  assert.equal(lists,2,'bootstrap created duplicate retry loops');
  assert.equal(await page.locator('.studio-header-actions a[href="./library.html"]').count(),1,'retry duplicated UI setup');
  assert.equal(await page.evaluate(()=>document.querySelector('#homepage textarea')?.value),'高峰期输入草稿');
  assert.equal(await page.evaluate(()=>S.inputText),'高峰期输入草稿','entry draft did not carry into the composer');
  await page.waitForFunction(()=>document.querySelector('#entry-wait').hidden);
  assert.deepEqual(errors,[]);
  contract.verify();
  console.log('PASS: initial 503 shows waiting, has styled film animation, preserves the editable note, respects retry time and recovers without duplicate setup');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
