const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const {BrowserJournal}=require('./browser_case_journal.cjs');

(async()=>{
 const journal=new BrowserJournal(process.env.XIAOBAI_BROWSER_JOURNAL_DIR,process.env.XIAOBAI_BROWSER_NONCE);
 const {base,username,password}=journal.initial;
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 const context=await browser.newContext({serviceWorkers:'block'}),page=await context.newPage();
 let active=null,settled=Promise.resolve(),rejectFailure;const entries=new WeakMap();
 const failed=new Promise((_,reject)=>{rejectFailure=reject});failed.catch(()=>{});
 function stop(entry,error){
  if(entry?.done)return;
  journal.fail(entry?.record,error);
  if(entry){entry.done=true;clearTimeout(entry.timer);entry.release()}
  rejectFailure(error);
 }
 function finish(entry){entry.done=true;clearTimeout(entry.timer);entry.release()}
 const interrupted=()=>stop(active&&!active.done?active:null,Error('Original browser child interrupted'));
 process.once('SIGTERM',interrupted);process.once('SIGINT',interrupted);
 await context.route('**/*',async route=>{
  const request=route.request();if(['GET','HEAD','OPTIONS'].includes(request.method()))return route.continue();
  let entry;
  try{
   await settled;
   const record=journal.begin(request.method(),request.url(),request.postData()||'');
   let release;settled=new Promise(resolve=>{release=resolve});
   entry={request,record,release,done:false};active=entry;entries.set(request,entry);
   entry.timer=setTimeout(()=>stop(entry,Error('Original browser response deadline expired')),60000);
   // Avoid compressed response length ambiguity. No credentials are copied to the journal.
   await route.continue({headers:{...request.headers(),'accept-encoding':'identity'}});
  }catch(error){stop(entry,error);try{await route.abort('failed')}catch{}}
 });
 context.on('response',response=>{
  const entry=entries.get(response.request());if(!entry||entry.done)return;
  (async()=>{
   try{
    const headers=response.headers(),length=headers['content-length'];
    if(!/^\d+$/.test(length||'')||Number(length)>2*1024*1024||!['identity',undefined].includes(headers['content-encoding']))throw Error('Original browser response has no safe byte bound');
    if(entry.record.operation==='register'&&response.status()===201){
     // login.js navigates as soon as headers arrive. 201 is returned only after
     // accounts.create commits; do not invent a body the page never consumes.
     journal.registrationHeaders(entry.record,201,{status:201,content_length:Number(length),content_type:headers['content-type']||''});finish(entry);return;
    }
    const bytes=await response.body();
    if(entry.done)return;
    if(bytes.length!==Number(length))throw Error('Original browser response length mismatch');
    entry.record.response_bytes=bytes.length;entry.record.response_sha256=require('node:crypto').createHash('sha256').update(bytes).digest('hex');
    journal.resolve(entry.record,response.status(),JSON.parse(bytes.toString('utf8')));finish(entry);
   }catch(error){stop(entry,error)}
  })();
 });
 context.on('requestfailed',request=>{
  const entry=entries.get(request);if(!entry)return;
  if(entry.done){
   // A later navigation/body abort does not erase an already observed 201.
   if(entry.record.operation==='register'&&entry.record.receipt_kind==='headers_only'){
    entry.record.late_transport_failure=true;try{journal.save()}catch(error){stop(null,error)}
   }
   return;
  }
  stop(entry,Error('Original browser transport outcome unknown'));
 });
 const flushed=async stage=>{await settled;if(journal.blocked||journal.state.blocked||journal.state.stage!==stage)throw Error('Original browser receipt incomplete')};
 async function business(){
  await page.goto(base+'login.html',{waitUntil:'domcontentloaded'});
  await page.locator('#auth-toggle').click();
  await page.locator('input[name=username]').fill(username);
  await page.locator('input[name=password]').fill(password);
  // One actual UI click. A URL timeout never grants permission to register again.
  await page.locator('#auth-submit').click();
  await page.waitForURL(url=>!url.pathname.endsWith('/login.html'),{timeout:60000});
  assert(!page.url().includes('login.html'),'Original registration did not navigate');
  console.log(JSON.stringify({case:'live_browser_identity',username,nonce:journal.state.nonce}));
  await page.waitForFunction(()=>typeof S!=='undefined'&&S.mode==='live'&&S.bootstrapReady===true,undefined,{timeout:60000});
  await flushed(2);
  // Bootstrap itself creates the first conversation. Do not create a second one.
  const cid=journal.state.conversation_id;
  assert.equal(await page.evaluate(()=>activeTab()?.id),cid);
  console.log(JSON.stringify({case:'live_browser_setup',username,conversation_id:cid,nonce:journal.state.nonce}));
  await page.goto(base+'?conversation='+encodeURIComponent(cid),{waitUntil:'domcontentloaded'});
  await page.waitForFunction(expected=>typeof activeTab==='function'&&activeTab()?.id===expected&&typeof S!=='undefined'&&S.bootstrapReady===true,cid,{timeout:60000});
  await page.waitForSelector('#message #text');
  const prompt='你好，这是真实浏览器主路径验收。请只简单介绍你能做什么，不要创建方案或任务。';
  await page.locator('#message #text').fill(prompt);await page.locator('#message button[type=submit]').click();
  await page.waitForFunction(()=>{
   const tab=activeTab();return tab&&!tab.busy&&!tab.queued&&tab.history.some(item=>item.kind==='assistant'&&item.text);
  },undefined,{timeout:180000});
  await flushed(3);
  const reply=()=>page.evaluate(()=>activeTab().history.filter(item=>item.kind==='assistant'&&item.text).map(item=>item.text));
  const original=await reply();
  assert(original.length>0&&original.join('').trim().length>0);
  let text=await page.locator('#chat').innerText();
  assert(text.includes('你好'));assert(!/Traceback|KeyError|\/data\/|run-view|Landlock|程序执行异常/.test(text),'Unexpected internal diagnostic visible in chat');
  await page.goto(base+'?conversation='+encodeURIComponent(cid),{waitUntil:'domcontentloaded'});
  await page.waitForFunction(expected=>typeof activeTab==='function'&&activeTab()?.id===expected&&activeTab().history.some(item=>item.kind==='assistant'&&item.text),cid,{timeout:60000});
  text=await page.locator('#chat').innerText();assert(text.includes('你好'));
  assert.deepEqual(await reply(),original,'Reload changed the original director reply');
  const terminal=await page.evaluate(async ([id,tid])=>{
   const response=await fetch('./api/conversations/'+id+'/turns/'+tid,{signal:AbortSignal.timeout(10000)});
   if(!response.ok)throw Error('Original turn unavailable');
   return (await response.json()).status;
  },[cid,journal.state.turn_id]);
  assert.equal(terminal,'completed');
  const deletion=await page.evaluate(async id=>{const r=await fetch('./api/conversations/'+id,{method:'DELETE'});return r.status},cid);
  assert.equal(deletion,200);await flushed(4);
  const logout=await page.evaluate(async()=>{const r=await fetch('./api/logout',{method:'POST'});return r.status});
  assert.equal(logout,200);await flushed(5);
  journal.complete(text.length);
  console.log(JSON.stringify({case:'live_browser_user_flow',passed:true,username,conversation_id:cid,turn_id:journal.state.turn_id,nonce:journal.state.nonce,session_revoked:true,turn_status:terminal,reply_reloaded:true,visible_chars:text.length}));
 }
 let timer;
 try{await Promise.race([business(),failed,new Promise((_,reject)=>{timer=setTimeout(()=>{journal.fail(active&&!active.done?active.record:null,Error('Browser total deadline'));reject(Error('Browser total deadline'))},230000)})])}
 catch(error){journal.fail(active&&!active.done?active.record:null,error);throw error}
 finally{clearTimeout(timer);if(active)clearTimeout(active.timer);await browser.close();process.removeListener('SIGTERM',interrupted);process.removeListener('SIGINT',interrupted)}
})().catch(error=>{console.error(JSON.stringify({event:'browser.case.failed',error_type:error?.name||'Error',reason:'Original browser case failed; reconcile private journal without replay'}));process.exitCode=1});
