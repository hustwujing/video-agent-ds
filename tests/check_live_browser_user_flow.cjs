const {chromium}=require('playwright');
const assert=require('node:assert/strict');

const base=process.env.XIAOBAI_REAL_BROWSER_URL || 'http://127.0.0.1/updream-video-agent-ds/';
const suffix=Date.now().toString(36)+Math.random().toString(16).slice(2,8);
const username='real-browser-'+suffix,password='Browser-'+suffix+'-pass';

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 const page=await browser.newPage();let cid='';
 try{
  await page.goto(base+'login.html',{waitUntil:'domcontentloaded'});
  await page.locator('#auth-toggle').click();
  await page.locator('input[name=username]').fill(username);
  await page.locator('input[name=password]').fill(password);
  for(let attempt=0;attempt<5&&page.url().includes('login.html');attempt++){
   await page.locator('#auth-submit').click();
   try{await page.waitForURL(url=>!url.pathname.endsWith('/login.html'),{timeout:4000});}
   catch{await page.waitForTimeout(1000+attempt*100);}
  }
  assert(!page.url().includes('login.html'),await page.locator('body').innerText());
  console.log(JSON.stringify({case:'live_browser_identity',username}));
  await page.waitForFunction(()=>typeof S!=='undefined'&&S.mode==='live'&&S.bootstrapReady===true,undefined,{timeout:60000});
  const created=await page.evaluate(async()=>{
   for(let attempt=0;attempt<6;attempt++){
    const r=await fetch('./api/conversations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'真实浏览器验收'})});const body=await r.json();
    if(r.status!==503||!body.waiting||attempt===5)return [r.status,body];
    await new Promise(resolve=>setTimeout(resolve,Math.max(1000,Number(r.headers.get('Retry-After')||1)*1000)+attempt*50));
   }
  });
  assert.equal(created[0],201,JSON.stringify(created[1]));cid=created[1].id;
  console.log(JSON.stringify({case:'live_browser_setup',username,conversation_id:cid}));
  await page.goto(base+'?conversation='+encodeURIComponent(cid),{waitUntil:'domcontentloaded'});
  await page.waitForFunction(expected=>typeof activeTab==='function'&&activeTab()?.id===expected&&typeof S!=='undefined'&&S.bootstrapReady===true,cid,{timeout:60000});
  await page.waitForSelector('#message #text');
  const prompt='你好，这是真实浏览器主路径验收。请只简单介绍你能做什么，不要创建方案或任务。';
  await page.locator('#message #text').fill(prompt);await page.locator('#message button[type=submit]').click();
  await page.waitForFunction(()=>{
   const tab=activeTab();return tab&&!tab.busy&&!tab.queued&&tab.history.some(item=>item.kind==='assistant'&&item.text);
  },undefined,{timeout:180000});
  let text=await page.locator('#chat').innerText();
  assert(text.includes('你好'));assert(!/Traceback|KeyError|\/data\/|run-view|Landlock|程序执行异常/.test(text),text);
  await page.goto(base+'?conversation='+encodeURIComponent(cid),{waitUntil:'domcontentloaded'});
  await page.waitForFunction(expected=>typeof activeTab==='function'&&activeTab()?.id===expected&&activeTab().history.some(item=>item.kind==='assistant'&&item.text),cid,{timeout:60000});
  text=await page.locator('#chat').innerText();assert(text.includes('你好'));
  const deletion=await page.evaluate(async id=>{const r=await fetch('./api/conversations/'+id,{method:'DELETE'});return [r.status,await r.json()]},cid);
  assert.equal(deletion[0],200);
  const logout=await page.evaluate(async()=>{const r=await fetch('./api/logout',{method:'POST'});return r.status});
  assert.equal(logout,200);
  console.log(JSON.stringify({case:'live_browser_user_flow',passed:true,username,conversation_id:cid,session_revoked:true,visible_chars:text.length}));
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
