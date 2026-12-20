const contract=require('./browser_contract_trace.cjs').frontend(__filename,['events'],[]);
const assert=require('node:assert/strict');
const http=require('node:http');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
const root=path.resolve(__dirname,'../frontend');
let occupied=0,opens=0,rejected=0,closed=0,releaseDelay=3000;
const events=[{seq:1,kind:'turn.queued',turn_id:'fixture-turn',payload:{source:'user',text:'owned fixture'}},{seq:2,kind:'turn.started',turn_id:'fixture-turn',payload:{source:'user',at:Date.now()}}];
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://127.0.0.1');
 if(url.pathname.startsWith('/api/')){
  if(url.pathname.endsWith('/events')){
   if(occupied){rejected++;res.writeHead(429,{'Content-Type':'application/json','Retry-After':'30'});res.end(JSON.stringify({detail:'当前对话已有实时连接'}));return;}
   occupied++;opens++;res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache'});res.write('event: heartbeat\ndata: {}\n\n');
   res.once('close',()=>{closed++;setTimeout(()=>occupied--,releaseDelay).unref();});return;
  }
  let body=[];
  if(url.pathname.endsWith('/limits'))body={max_input_files:8,sandbox_harnesses:[],browser:{idle_poll_ms:60000,queue_poll_ms:15000,sse_reconnect_ms:1000}};
  else if(url.pathname.endsWith('/conversations'))body=[{id:'conversation',title:'owned SSE focus fixture'}];
  else if(url.pathname.endsWith('/history'))body={events:events.filter(x=>x.seq>Number(url.searchParams.get('after'))),more:false,cursor:2};
  else if(url.pathname.endsWith('/activity'))body={running:true,queued:false,cursor:2};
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
 contract.verify();
 console.log('PASS: one real Chromium page preserves healthy SSE on focus, quick hide/show waits for release, error backoff remains; delayed-release HTTP fixture, not production load');
 }finally{if(browser)await browser.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}})().catch(e=>{console.error(e);process.exitCode=1;});
