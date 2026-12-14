// Actual Chromium, deterministic HTTP transport; no paid provider requests.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page=await browser.newPage(), errors=[], received=[];
    page.on('pageerror',error=>errors.push(error.message));
    const cid='a'.repeat(32);let fail=false;
    await page.route('**/api/**',async route=>{
      const path=new URL(route.request().url()).pathname;let json={};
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
    await page.goto(process.env.TEST_BASE || 'http://127.0.0.1:3460/');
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
    assert.deepEqual(errors,[]);
    console.log('PASS: exact server scope, separate image/video/post cards, escaped content, single concurrent submit, stale confirmation visible');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
