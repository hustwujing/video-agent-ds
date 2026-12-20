const contract=require('./browser_contract_trace.cjs').frontend(__filename,['exports'],[]);
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try {
  const ref='1234567890abcdef1234567890abcdef';
  const messages={session_missing:'未携带登录凭证',session_invalid:'登录凭证格式异常',session_expired:'登录已过期',session_revoked:'登录凭证已撤销',session_not_found:'登录凭证已失效'};
  for(const [code,message] of Object.entries(messages)){
   const page=contract.page(await browser.newPage());
   await page.route('**/api/**',route=>route.fulfill({status:401,headers:{'X-Trace-Id':ref},json:{error:{code,message,reference:ref}}}));
   await page.goto(process.env.TEST_BASE+'?conversation=owned-auth');
   await page.waitForURL('**/login.html?**');
   await page.waitForFunction(()=>document.querySelector('#login .error').textContent.includes('排查编号'));
   const text=await page.locator('#login .error').innerText();
   assert(text.includes(message));assert(text.includes(ref));
   assert.equal(new URL(page.url()).searchParams.get('conversation'),'owned-auth');
   await page.close();
  }
  const page=contract.page(await browser.newPage());
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/library/**',route=>route.fulfill({status:401,json:{error:{code:'session_expired',reference:ref}}}));
  await page.goto(process.env.TEST_BASE+'library.html');
  await page.waitForURL('**/login.html?**');
  await page.waitForFunction(()=>document.querySelector('#login .error').textContent.includes('登录已过期'));
  assert((await page.locator('#login .error').innerText()).includes(ref));
  await page.goto(process.env.TEST_BASE+'login.html?reason='+encodeURIComponent('<img src=x onerror=alert(1)>')+'&reference=unsafe');
  assert.equal(await page.locator('#login .error').innerText(),'需要登录后继续操作');
  assert.equal(await page.locator('#login .error img').count(),0);
  await page.goto(process.env.TEST_BASE+'login.html');
  assert.equal(await page.locator('#login .error').innerText(),'');
  const noRedirect=await page.evaluate(async()=>{
   const result=await responseError(new Response(JSON.stringify({error:{code:'session_state_timeout',message:'读取登录状态超时'}}),{status:503,headers:{'Content-Type':'application/json'}}));
   return result.message;
  });
  assert(noRedirect.includes('读取登录状态超时'));
  assert(!new URL(page.url()).searchParams.has('reason'));
  await page.evaluate(async ref=>responseError(new Response(null,{status:401,headers:{'X-Auth-Reason':'session_expired','X-Trace-Id':ref}})),ref);
  await page.waitForURL('**/login.html?**');
  await page.waitForFunction(()=>document.querySelector('#login .error').textContent.includes('登录已过期'));
  assert((await page.locator('#login .error').innerText()).includes(ref));
  await page.unroute('**/api/library/**');
  await page.route('**/api/library/**',route=>{
   const path=new URL(route.request().url()).pathname;
   if(path.endsWith('/exports'))return route.fulfill({status:401,json:{error:{code:'session_not_found',reference:ref}}});
   return route.fulfill({json:{items:[],counts:{},revision:1}});
  });
  await page.goto(process.env.TEST_BASE+'library.html');
  await page.locator('#open-export-center').click();
  await page.waitForURL('**/login.html?**');
  await page.waitForFunction(()=>document.querySelector('#login .error').textContent.includes('登录凭证已失效'));
  const before=page.url();
  await page.evaluate(async()=>responseError(new Response(JSON.stringify({detail:'账号或密码有误'}),{status:401}),{redirectUnauthorized:false}));
  assert.equal(page.url(),before);
  assert.deepEqual(errors,[]);
  contract.verify();
  console.log('PASS auth reasons: Studio/library redirects, reference, conversation, safe text, service failure, login rejection');
 } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
