const contract=require('./browser_contract_trace.cjs').frontend(__filename,['history'],[]);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=contract.page(await browser.newPage());let imageRequests=0,failRequests=0,release;
  const pending=new Promise(resolve=>release=resolve);
  await page.route('**/api/**',async route=>{
   const u=new URL(route.request().url());let json=[];
   if(u.pathname.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
   else if(u.pathname.endsWith('/conversations'))json=[{id:'conversation',title:'media refresh'}];
   else if(u.pathname.endsWith('/history'))json={events:[],more:false};
   else if(u.pathname.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   await route.fulfill({json});
  });
  await page.route('**/preview-fixture.png',async route=>{imageRequests++;await pending;await route.fulfill({contentType:'image/png',body:png})});
  await page.route('**/preview-next.png',route=>route.fulfill({contentType:'image/png',body:png}));
  await page.route('**/assets/fail*',route=>{failRequests++;return route.fulfill(failRequests===1?{status:404,body:'missing'}:{contentType:'image/png',body:png})});
  await page.route('**/video-fixture.mp4',route=>route.fulfill({contentType:'video/mp4',body:fs.readFileSync('.data/sample.mp4')}));
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');
  await page.waitForFunction(()=>typeof activeTab==='function'&&activeTab()?.lastSyncedAt);
  const requiredStages=['agent_reading','agent_writing','agent_running','agent_activity','agent_checking','agent_applying_update',
    'initialization','session_restore','working','checkpoint','recovering','workspace_preparing','processing_inputs','editing',
    'sandbox_allocating','sandbox_observation_retry','sandbox_allocation_checking','sandbox_retrying','sandbox_probing','sandbox_input_transfer',
    'sandbox_running','edit_analyzing','edit_transforming','edit_rendering','edit_checking','sandbox_collecting','provider_accepted',
    'provider_capacity_wait','provider_submitting','provider_waiting_response','provider_waiting','provider_status_unavailable',
    'provider_unconfirmed','provider_rejected','artifact_pending','artifact_downloading','artifact_verifying','publishing','archive_retry'];
  const progressTexts=await page.evaluate(stages=>stages.map(stage=>[stage,progressText(stage)]),requiredStages);
  assert.deepEqual(progressTexts.filter(([,text])=>!text),[],'backend stage lacks user-facing text');
  assert.deepEqual(progressTexts.filter(([,text])=>/SQL|SDK|provider|workspace|进程|堆栈/i.test(text)),[],'progress text exposes implementation details');
  const turnOnly=new Set(['initialization','session_restore','working','checkpoint']);
  const duplicatedStages=await page.evaluate(stages=>{
   const tab=activeTab(),duplicates=[];
   const display=stage=>stage==='provider_capacity_wait'?'waiting_capacity':stage.startsWith('provider_')?'generating':
    ['workspace_preparing','processing_inputs'].includes(stage)?'preparing':
    ['artifact_downloading','sandbox_collecting'].includes(stage)?'collecting':
    ['agent_running','agent_activity','sandbox_running'].includes(stage)?'executing':stage;
   for(const [index,stage] of stages.entries()) {
    const id='stage-audit-'+index,at=Date.now();
    tab.jobs.set(id,{job_id:id,kind:'agent_edit',phase:'执行任务',status:'running',started_at:at,
      latest_message:'任务已进入队列',currentProgressLogPhase:'queued',progress_log:[{phase:'queued',message:'任务已进入队列',at}]});
    const payload={job_id:id,stage,display_phase:display(stage),at,item_id:stage.startsWith('provider_')?'shot_01':null};
    if(stage==='agent_activity')payload.activity={operations:1,current:{id:'operation',kind:'execute',elapsed_ms:10},recent:[]};
    applyStudioEvent(tab,{seq:8000+index,kind:'job.progress',payload});
    const job=tab.jobs.get(id),card=document.querySelector(`[data-live-job="${id}"]`),message=job.latest_message;
    const occurrences=message&&card ? card.innerText.split(message).length-1 : 0;
    if(occurrences>1)duplicates.push([stage,message,occurrences]);
    tab.jobs.delete(id);renderStudioEvents(tab);
   }
   return duplicates;
  },requiredStages.filter(stage=>!turnOnly.has(stage)));
  assert.deepEqual(duplicatedStages,[],'current status is duplicated elsewhere in a job card');
  await page.evaluate(()=>{
   const tab=activeTab();tab.history=[...Array.from({length:24},(_,i)=>({kind:'assistant',id:'history-'+i,text:'历史消息 '.repeat(20)})),{kind:'media',id:'completed-image',title:'生成参考图',jobStatus:'已完成',items:[{type:'image',label:'ref_img_01_v1.png',url:'./preview-fixture.png'}]}];
   tab.view={overview:{title:'镜头刷新',total_shots:1},readable_shots:[],bound_characters:[],artifacts:[{id:'cover',kind:'image',label:'封面',url:'./preview-fixture.png'}]};
   tab.jobs.set('generation',{job_id:'generation',kind:'run_generation',phase:'生成镜头',status:'running',started_at:Date.now(),progress_log:[{phase:'seed',message:'日志1'}]});
   renderStudioEvents(tab);renderArchiveStrip();
   const chat=document.querySelector('#chat');chat.scrollTop=Math.max(0,chat.scrollHeight-chat.clientHeight-120);window.savedProgressScroll=chat.scrollTop;
   window.savedImages=[...document.querySelectorAll('#chat img,#archive img')];window.mediaRemovals=0;
   window.savedProgress=document.querySelector('.progress-steps');
   new MutationObserver(records=>{for(const record of records)for(const node of record.removedNodes)if(savedImages.some(img=>node===img||node.contains?.(img)))window.mediaRemovals++}).observe(document.querySelector('#studio'),{childList:true,subtree:true});
  });
  await page.waitForTimeout(100);const initialRequests=imageRequests;assert(initialRequests>0);
  for(let i=0;i<10;i++)await page.evaluate(n=>applyStudioEvent(activeTab(),{seq:9000+n,kind:'job.progress',payload:{job_id:'generation',stage:'provider_waiting',display_phase:'generating',phase_started_at:Date.now()-1000,at:Date.now(),item_id:n%2?'shot_02':'shot_01',percent:25,generation_counts:{video:{completed:0,pending:2}}}}),i);
  assert.equal(await page.evaluate(()=>document.querySelector('#chat').scrollTop),await page.evaluate(()=>savedProgressScroll),'progress refresh changed the reading position');
  assert.equal(await page.evaluate(()=>activeTab().jobs.get('generation').progress_log.filter(row=>row.phase?.startsWith('generating:')).length),2,'alternating unchanged items appended duplicate progress rows');
  for(let i=0;i<20;i++)await page.evaluate(n=>{
   const tab=activeTab(),media=tab.history.find(item=>item.id==='completed-image');tab.jobs.get('generation').latest_message='正在生成第'+n+'镜';media.title='生成参考图 · '+n;tab.view.artifacts[0].label='封面 · '+n;
   tab.jobs.get('generation').progress_log.push({message:'日志'+n});
   renderChatStream();renderArchiveStrip();
  },i);
  assert(await page.evaluate(()=>savedImages.every(img=>img.isConnected)),'refresh detached a pending image');
  assert.equal(await page.evaluate(()=>mediaRemovals),0,'media ancestor was removed');assert.equal(imageRequests,initialRequests,'refresh restarted image requests');
  assert(await page.evaluate(()=>savedProgress?.isConnected),'refresh replaced the progress steps container');
  release();await page.waitForFunction(()=>savedImages.every(img=>img.complete&&img.naturalWidth>0));
  await page.evaluate(()=>{window.savedCardImage=document.querySelector('.media-card-img');activeTab().history.find(item=>item.id==='completed-image').items[0].url='./preview-next.png';renderChatStream()});
  assert(await page.evaluate(()=>document.querySelector('.media-card-img')!==savedCardImage),'changed source reused stale image');
  await page.evaluate(()=>{activeTab().history.find(item=>item.id==='completed-image').items[0].url='./api/conversations/conversation/assets/fail';renderChatStream()});
  await page.getByRole('button',{name:'重新加载',exact:true}).waitFor();assert.equal(failRequests,1);
  await page.evaluate(()=>{for(let i=0;i<5;i++)renderChatStream()});assert.equal(failRequests,1,'failed image entered automatic retry loop');
  await page.getByRole('button',{name:'重新加载',exact:true}).click();await page.waitForFunction(()=>document.querySelector('.media-card-img')?.naturalWidth>0);assert.equal(failRequests,2);
  await page.evaluate(()=>{activeTab().history.push({kind:'media',id:'video',jobStatus:'已完成',items:[{type:'video',label:'sample',url:'./video-fixture.mp4'}]});renderChatStream()});
  const video=page.locator('#entry-video video');await video.evaluate(async v=>{v.muted=true;v.loop=true;await v.play();window.savedVideo=v});
  await page.evaluate(()=>{for(let i=0;i<20;i++){activeTab().history.at(-1).title='样片 '+i;renderChatStream()}});
  assert(await page.evaluate(()=>document.querySelector('#entry-video video')===savedVideo&&!savedVideo.paused),'refresh reset video playback');
  contract.verify();
  console.log('PASS: progress refresh preserves scroll; 20 pending-image refreshes preserve nodes/requests, manual retry is bounded, video playback stays connected');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
