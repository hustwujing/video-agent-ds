const {chromium}=require('playwright');const assert=require('node:assert/strict');const fs=require('node:fs');const path=require('node:path');
const fixture=fs.readFileSync(path.join(__dirname,'fixtures/chat-preview.mp4'));
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage({serviceWorkers:'block'}),base=new URL(process.env.TEST_BASE),cid='a'.repeat(32),asset='b'.repeat(32);
 assert.equal(base.hostname,'127.0.0.1');let reads=0,blocked=0,mediaReads=0;const errors=[];
 const url=`./api/conversations/${cid}/assets/${asset}`;
 page.on('pageerror',error=>errors.push(error.message));
 await page.route('**/*',route=>{if(new URL(route.request().url()).origin!==base.origin){blocked++;return route.abort()}return route.continue()});
 await page.route('**/api/**',async route=>{
  const request=route.request();assert.equal(request.method(),'GET');reads++;
  const pathname=new URL(request.url()).pathname;let json=[];
  if(pathname.includes('/assets/')){assert.equal(pathname,`/api/conversations/${cid}/assets/${asset}`);mediaReads++;return route.fulfill({contentType:'video/mp4',body:fixture});}
  if(pathname.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
  else if(pathname.endsWith('/conversations'))json=[{id:cid,title:'视频时长回归'}];
  else if(pathname.endsWith('/history'))json={events:[{seq:1,kind:'assistant.message',turn_id:'delivery',payload:{text:'已生成',assets:[{id:asset,name:'sample.mp4',media_type:'video/mp4',url}]}}],more:false};
  else if(pathname.endsWith('/activity'))json={running:false,queued:false,cursor:0};
  return route.fulfill({json});
 });
 await page.goto(base.href);await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 const player=page.locator('.director-body video');
 await page.waitForFunction(()=>document.querySelector('.director-body video')?.duration===1);
 assert.deepEqual(await player.evaluate(v=>({duration:v.duration,current:v.currentTime,paused:v.paused,preload:v.preload})),{duration:1,current:0,paused:true,preload:'metadata'});
 // Both established task output and uploaded attachment use the same player.
 await page.evaluate(({url,asset})=>{const tab=activeTab();tab.history.push(
  {kind:'media',id:'legacy',jobStatus:'已完成',items:[{type:'video',label:'原任务视频',url}]},
  {kind:'user',id:'uploaded',text:'上传的视频',attachments:[{asset_id:asset,kind:'video',filename:'sample.mp4',url}]});renderChatStream();},{url,asset});
 await page.waitForFunction(()=>[...document.querySelectorAll('#chat video')].length===3&&[...document.querySelectorAll('#chat video')].every(v=>v.duration===1));
 assert(await page.locator('#chat video').evaluateAll(videos=>videos.every(v=>v.preload==='metadata'&&v.paused&&v.currentTime===0)));
 await player.evaluate(async v=>{v.muted=true;await v.play()});
 await page.waitForFunction(()=>document.querySelector('.director-body video')?.currentTime>.2);
 await player.evaluate(v=>{v.pause();window.savedDurationPlayer=v;window.savedDurationTime=v.currentTime});
 const before=mediaReads;
 await page.evaluate(()=>{for(let i=0;i<20;i++)renderChatStream(true)});
 await page.waitForTimeout(150);
 assert.equal(mediaReads,before,'progress refresh reloaded video');
 const preserved=await player.evaluate(v=>({same:v===savedDurationPlayer,duration:v.duration,current:v.currentTime,saved:savedDurationTime}));
 assert(preserved.same&&preserved.duration===1&&Math.abs(preserved.current-preserved.saved)<.01,JSON.stringify(preserved));
 await page.locator('.director-body .attachment-open').click();
 await page.waitForFunction(()=>document.querySelector('.fullpreview video')?.duration===1);
 assert.equal(await page.locator('.fullpreview video').getAttribute('preload'),'metadata');
 await page.locator('#layer button[data-a="closeLayer"]').click();
 await page.reload();await page.waitForFunction(()=>document.querySelector('.director-body video')?.duration===1);
 assert.equal(await player.evaluate(v=>v.currentTime),0);
 assert.deepEqual(errors,[]);assert.equal(blocked,0);assert(mediaReads<12);
 const selector='chat_video_duration',execution=process.env.V6_BROWSER_EXECUTION_ID;
 for(const row of [
  {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
  {operation:'no_duplicate_side_effects',submit_count:0,result_count:1},
  {operation:'original_identity_preserved',matched_count:1,conversation_id:cid,asset_id:asset,duration_seconds:1,player_paths:3,before_play:true,refresh_preserved:true,reload_checked:true},
 ])console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed',...row}));
 console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,blocked_external_requests:blocked,writes:0,reads}));
}finally{await browser.close()}})().catch(error=>{console.error(error);process.exitCode=1});
