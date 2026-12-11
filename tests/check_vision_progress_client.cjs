const {chromium}=require('playwright');const assert=require('node:assert/strict');
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage();
 await page.route('**/api/**',route=>{
  const path=new URL(route.request().url()).pathname;let json=[];
  if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
  else if(path.endsWith('/conversations'))json=[{id:'conversation',title:'图片识别进度'}];
  else if(path.endsWith('/history'))json={events:[],more:false};
  else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
  return route.fulfill({json});
 });
 await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 const start=Date.now()-45000;
 await page.evaluate(at=>{
  const tab=activeTab();applyStudioEvent(tab,{seq:1,kind:'turn.queued',turn_id:'review',payload:{source:'user',text:'检查这五张图',queued_at:at-5000}});
  applyStudioEvent(tab,{seq:2,kind:'turn.started',turn_id:'review',payload:{source:'user',at,processing_started_at:at,queued_at:at-5000,queue_wait_ms:5000}});
  applyStudioEvent(tab,{seq:3,kind:'turn.progress',turn_id:'review',payload:{at,phase_started_at:at,phase:'waiting_response',stage:'image_waiting_response',file_read_id:'image-a',image_index:3,image_total:5,message:'第3/5张 · 正在识别参考图1，等待结果',stage_status:'running'}});
 },start);
 assert.match(await page.locator('#chat-active-status').innerText(),/第3\/5张.*等待结果/);
 const inference=start+20000;
 await page.evaluate(at=>applyStudioEvent(activeTab(),{seq:4,kind:'turn.progress',turn_id:'review',payload:{at:Date.now(),phase_started_at:at,phase:'inference',stage:'image_inference',file_read_id:'image-a',image_index:3,image_total:5,message:'第3/5张 · 推理中，正在分析参考图1的内容和细节',stage_status:'running'}}),inference);
 assert.match(await page.locator('#chat-active-status').innerText(),/第3\/5张.*推理中/);
 assert.equal(await page.evaluate(()=>activeTab().turnStageAt),inference,'phase timer started at replay receipt instead of original stage time');
 await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:5,kind:'turn.progress',turn_id:'review',payload:{at:Date.now(),phase_started_at:Date.now(),phase:'inference',stage:'image_inference',file_read_id:'image-a',message:'第3/5张 · 推理中，正在分析参考图1的内容和细节',stage_status:'running'}}));
 assert.equal(await page.evaluate(()=>activeTab().turnStageAt),inference,'same phase reset elapsed time');
 const next=Date.now();
 await page.evaluate(at=>applyStudioEvent(activeTab(),{seq:6,kind:'turn.progress',turn_id:'review',payload:{at,phase_started_at:at,phase:'inference',stage:'image_inference',file_read_id:'image-b',image_index:4,image_total:5,message:'第4/5张 · 推理中，正在分析参考图2的内容和细节',stage_status:'running'}}),next);
 assert.equal(await page.evaluate(()=>activeTab().turnStageAt),next,'new image inherited previous image clock');
 assert.equal(await page.evaluate(()=>activeTab().history.find(item=>item.id==='review').stageAt),next);
 await page.evaluate(()=>{
  const tab=activeTab(),queued=Date.now()-5000,started=queued+4000;
  applyStudioEvent(tab,{seq:7,kind:'job.queued',turn_id:'review',payload:{job_id:'generation',kind:'run_generation',queued_at:queued}});
 });
 const card=page.locator('[data-live-job="generation"]');
 assert.match(await card.innerText(),/系统排队中/);assert.doesNotMatch(await card.innerText(),/已处理/);
 await page.evaluate(()=>{
  const tab=activeTab(),started=Date.now()-1000;
  applyStudioEvent(tab,{seq:8,kind:'job.started',turn_id:'review',payload:{job_id:'generation',processing_started_at:started,queue_wait_ms:4000}});
  applyStudioEvent(tab,{seq:9,kind:'job.progress',turn_id:'review',payload:{job_id:'generation',at:Date.now(),stage:'provider_capacity_wait',display_phase:'waiting_capacity',message:'正在等待生成名额'}});
 });
 assert.match(await card.innerText(),/系统排队 00:04/);assert.match(await card.innerText(),/已处理/);assert.match(await card.innerText(),/等待生成名额/);
 await page.evaluate(()=>{
  const tab=activeTab();applyStudioEvent(tab,{seq:10,kind:'job.progress',turn_id:'review',payload:{job_id:'generation',at:Date.now(),stage:'provider_waiting',display_phase:'generating',item_id:'shot_02',generation_counts:{video:{completed:1,pending:2}}}});
 });
 assert.match(await card.innerText(),/第2镜/);assert.match(await card.innerText(),/已生成 1 个镜头/);
 await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:11,kind:'job.progress',turn_id:'review',payload:{job_id:'generation',at:Date.now(),stage:'publishing',display_phase:'publishing'}}));
 const currentStep=card.locator(':scope > p').first();assert.match(await currentStep.innerText(),/正在保存并准备交付/);assert.doesNotMatch(await currentStep.innerText(),/正在生成画面/);
 await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:12,kind:'job.completed',turn_id:'review',payload:{job_id:'generation',kind:'run_generation',queue_wait_ms:4000,processing_elapsed_ms:90000,result:{ok:true,title:'结果已保存'},assets:[]}}));
 const completed=page.locator('[data-job-card="generation"]');assert.match(await completed.innerText(),/处理用时 01:30/);
 console.log('PASS: visible ordinal and verified total, system queue versus processing, generation/slot wait/result phases, replay uses original phase time, repeated events keep clock, new images reset clock, completed task retains its queue and processing times');
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1});
