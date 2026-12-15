// Actual Chromium, deterministic HTTP transport; no paid provider requests.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const http=require('node:http');
const fs=require('node:fs/promises');
const path=require('node:path');
const selector='image_video_post_exact_scope_double_submit_and_stale_confirmation';
async function ownedStatic(){
  const root=await fs.realpath(path.join(__dirname,'../frontend')),sockets=new Set();
  const server=http.createServer({maxHeaderSize:4096},async(req,res)=>{
    try {
      if(req.method!=='GET'||req.url.length>2048){res.writeHead(400).end();return;}
      const pathname=decodeURIComponent(new URL(req.url,'http://127.0.0.1').pathname);
      const target=await fs.realpath(path.join(root,pathname==='/'?'index.html':pathname));
      if(!target.startsWith(root+path.sep)){res.writeHead(403).end();return;}
      const stat=await fs.stat(target);
      if(!stat.isFile()||stat.size>4*1024*1024){res.writeHead(413).end();return;}
      const mime={'.html':'text/html','.js':'application/javascript','.css':'text/css','.svg':'image/svg+xml','.png':'image/png','.woff2':'font/woff2'}[path.extname(target)]||'application/octet-stream';
      res.writeHead(200,{'Content-Type':mime,'Content-Length':stat.size});res.end(await fs.readFile(target));
    } catch {if(!res.headersSent)res.writeHead(404);res.end();}
  });
  server.requestTimeout=5000;server.headersTimeout=5000;server.keepAliveTimeout=1000;
  server.on('connection',socket=>{
    if(sockets.size>=16){socket.destroy();return;}
    sockets.add(socket);socket.setTimeout(5000,()=>socket.destroy());
    socket.once('close',()=>sockets.delete(socket));
  });
  await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
  return {base:'http://127.0.0.1:'+server.address().port+'/',async close(){
    await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(new Error('owned static server close deadline')),5000);
      server.close(error=>{clearTimeout(timer);error?reject(error):resolve();});
      server.closeAllConnections();
    });
    assert.equal(server.listening,false);assert.equal(sockets.size,0);
  }};
}
(async()=>{
  const owned=await ownedStatic();let browser,completed=false;
  try {
    browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
    const page=await browser.newPage({serviceWorkers:'block'}), errors=[], received=[];
    let external=0;
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==new URL(owned.base).origin){external++;return route.abort();}
      return route.continue();
    });
    page.on('pageerror',error=>errors.push(error.message));
    const cid='a'.repeat(32);let fail=false;
    await page.route('**/api/**',async route=>{
      const url=new URL(route.request().url());
      if(url.origin!==new URL(owned.base).origin){external++;return route.abort();}
      const path=url.pathname;let json={};
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,request_timeout_ms:10000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'分域确认'}];
      else if(path.endsWith('/history'))json={events:[],more:false,cursor:0};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      else if(path.includes('/approvals/')){
        received.push(path);
        if(fail)return route.fulfill({status:409,json:{detail:'当前生成内容已变化，请确认最新范围'}});
        // Hold briefly so a second click exercises the actual in-flight guard.
        await new Promise(resolve=>setTimeout(resolve,100));
        return route.fulfill({status:202,json:{status:'approved',turn_id:'c'.repeat(32)}});
      }
      await route.fulfill({json});
    });
    await page.goto(owned.base);
    await page.waitForFunction(()=>typeof activeTab==='function' && activeTab()?.lastSyncedAt);
    let seq=0;
    async function card(domain,phase,id){
      await page.evaluate(({domain,phase,id,seq})=>{
        applyStudioEvent(activeTab(),{seq,kind:'approval.required',payload:{id,phase,summary:'明确范围 <script>bad()</script>',
          quote:{domain,phase,aspect_ratio:'16:9',resolution:domain==='video'?'720p':null,enable_audio:domain==='video',
                 estimated_credits:25,items:[{id:'approved_one',name:'唯一对象',credits:25,duration_sec:domain==='video'?12:null}]}}});
      },{domain,phase,id,seq:++seq});
      return page.locator('#gate-'+id);
    }
    const image=await card('image','design','1'.repeat(32));
    assert.match(await image.innerText(),/图片生成确认/);
    assert.match(await image.innerText(),/1 张图片/);
    assert(!(await image.innerText()).includes('试拍'));
    assert.equal(await image.locator('script').count(),0);
    await page.evaluate(async()=>{await Promise.all([confirmGateWithSchemeA('1'.repeat(32)),confirmGateWithSchemeA('1'.repeat(32))]);});
    assert.equal(received.length,1,'double confirmation created more than one request');
    const video=await card('video','repair','2'.repeat(32));
    assert.match(await video.innerText(),/视频生成确认/);assert.match(await video.innerText(),/12 秒/);
    assert.match(await video.innerText(),/approved_one/);assert.match(await video.innerText(),/确认视频返修/);
    fail=true;
    await video.getByRole('button',{name:'确认视频返修'}).click();
    await page.waitForFunction(()=>activeTab().pendingGates.find(row=>row.id==='2'.repeat(32))?.draft?.submitting!==true);
    assert.equal(await video.count(),1,'stale approval must remain available with visible error');
    await page.getByText('当前生成内容已变化，请确认最新范围',{exact:true}).waitFor();
    const post=await card('post','post','3'.repeat(32));
    assert.match(await post.innerText(),/后期合片确认/);assert.match(await post.innerText(),/1 部成片/);
    assert.deepEqual(errors,[]);assert.equal(external,0,'unexpected external request');
    completed=true;
    console.log('PASS: exact server scope, separate image/video/post cards, escaped content, single concurrent submit, stale confirmation visible');
  } finally {try {if(browser)await browser.close();}finally{await owned.close();}}
  assert(completed);
  console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',owned_server_closed:true,sql_calls:0,model_calls:0}));
})().catch(error=>{console.error(error);process.exitCode=1;});
