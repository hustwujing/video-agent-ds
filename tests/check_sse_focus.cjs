const contract=require('./browser_contract_trace.cjs').frontend(__filename,['events'],[]);
const assert=require('node:assert/strict');
const http=require('node:http');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
const root=path.resolve(__dirname,'../frontend');
let capacity=1,activity=0,occupied=0,opens=0,rejected=0,closed=0,releaseDelay=3000;
const events=[{seq:1,kind:'turn.queued',turn_id:'fixture-turn',payload:{source:'user',text:'owned fixture'}},{seq:2,kind:'turn.started',turn_id:'fixture-turn',payload:{source:'user',at:Date.now()}}];
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://127.0.0.1');
 if(url.pathname.startsWith('/api/')){
  if(url.pathname.endsWith('/events')){
   if(occupied>=capacity){rejected++;res.writeHead(429,{'Content-Type':'application/json','Retry-After':'30'});res.end(JSON.stringify({detail:'当前对话已有实时连接'}));return;}
   occupied++;opens++;res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache'});res.write('event: heartbeat\ndata: {}\n\n');
   res.once('close',()=>{closed++;setTimeout(()=>occupied--,releaseDelay).unref();});return;
  }
  let body=[];
  if(url.pathname.endsWith('/limits'))body={max_input_files:8,sandbox_harnesses:[],browser:{idle_poll_ms:60000,queue_poll_ms:capacity===1?15000:700,sse_retry_ms:capacity===1?30000:3500,sse_reconnect_ms:1000}};
  else if(url.pathname.endsWith('/conversations'))body=[{id:'conversation',title:'owned SSE focus fixture'}];
  else if(url.pathname.endsWith('/history'))body={events:events.filter(x=>x.seq>Number(url.searchParams.get('after'))),more:false,cursor:2};
  else if(url.pathname.endsWith('/activity')){activity++;body={running:true,queued:false,cursor:2};}
  res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(body));return;
 }
 const file=path.resolve(root,'.'+decodeURIComponent(url.pathname==='/'?'/index.html':url.pathname));
 if(!file.startsWith(root+path.sep)||!fs.existsSync(file)||!fs.statSync(file).isFile()){res.writeHead(404);res.end();return;}
 const types={'.html':'text/html','.js':'text/javascript','.css':'text/css','.svg':'image/svg+xml'};res.writeHead(200,{'Content-Type':types[path.extname(file)]||'application/octet-stream'});fs.createReadStream(file).pipe(res);
});
(async()=>{let browser;try{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});const page=contract.page(await browser.newPage());
 await page.goto('http://127.0.0.1:'+server.address().port+'/');await page.waitForFunction(()=>S.sseConnected,{timeout:10000});
 await page.evaluate(()=>window.dispatchEvent(new Event('focus')));await page.waitForTimeout(3500);
 
 assert.equal(closed,0,'focus closed a healthy stream');assert.equal(opens,1);assert.equal(rejected,0);
 releaseDelay=750;
 await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'));});
 await page.waitForFunction(()=>!S.eventSource);
 await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,get:()=>false});document.dispatchEvent(new Event('visibilitychange'));window.dispatchEvent(new Event('focus'));});
 await page.waitForFunction(()=>S.sseConnected,{timeout:6000});assert.equal(opens,2);assert.equal(rejected,0,'foreground raced the released slot');
 await page.evaluate(()=>S.eventSource.onerror(new Event('error')));
 const retryAt=await page.evaluate(()=>activeTab().sseRetryAt);
 await page.evaluate(async()=>{await refreshForeground();await refreshForeground();});
 assert.equal(await page.evaluate(()=>activeTab().sseRetryAt),retryAt,'focus shortened error backoff');assert.equal(opens,2);
 await page.close();
 async function waitForRelease(){
  for(let i=0;occupied && i<100;i++)await new Promise(resolve=>setTimeout(resolve,50));
  assert.equal(occupied,0);
 }
 await waitForRelease();
 capacity=2;releaseDelay=2500;
 const context=await browser.newContext();
 async function subscribe(){
  const tab=contract.page(await context.newPage());
  await tab.goto('http://127.0.0.1:'+server.address().port+'/');
  await tab.waitForFunction(()=>S.sseConnected,null,{timeout:6000});
  return tab;
 }
 const first=await subscribe(),second=await subscribe();
 assert.equal(occupied,2);
 const hints=await first.evaluate(()=>streamHintKeys.map(key=>JSON.parse(localStorage.getItem(key))));
 assert.equal(hints.length,2);
 for(const hint of hints){
  assert.deepEqual(Object.keys(hint).sort(),['nonce','until']);
  assert(Number.isSafeInteger(hint.until));
 }
 assert.notEqual(hints[0].nonce,hints[1].nonce);
 const prior=activity;
 await second.reload();
 await second.waitForFunction(()=>S.sseConnected,null,{timeout:10000});
 assert.equal(rejected,0,'reload raced the other tab and a draining stream');
 assert.equal(opens,5);
 assert(activity>=prior+2,'missed activity fallback while waiting for release');
 assert(await first.evaluate(()=>S.sseConnected));
 await first.evaluate(()=>{
  const key=streamHint.key;
  localStorage.setItem(key,'replaced');
  suspendLiveSse();
  if(localStorage.getItem(key)!=='replaced')throw new Error('another page hint was overwritten');
 });
 await context.close();await waitForRelease();
 const blocked=contract.page(await browser.newPage());
 await blocked.addInitScript(()=>Object.defineProperty(window,'localStorage',{get(){throw new Error('storage disabled');}}));
 await blocked.goto('http://127.0.0.1:'+server.address().port+'/');
 await blocked.waitForFunction(()=>S.sseConnected,null,{timeout:6000});
 assert.equal(opens,6);assert.equal(rejected,0);
 await blocked.close();await waitForRelease();
 contract.verify();
 console.log('PASS: Chromium tabs share delayed release hints, preserve healthy SSE on focus, quick hide/show waits for release, error backoff remains; delayed-release HTTP fixture, not production load');
 }finally{if(browser)await browser.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}})().catch(e=>{console.error(e);process.exitCode=1;});
