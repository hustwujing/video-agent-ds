const {chromium}=require('playwright');const assert=require('node:assert/strict');
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage({serviceWorkers:'block'});let historyEvents=[],reads=0,blocked=0;const errors=[];
 const base=new URL(process.env.TEST_BASE||'http://127.0.0.1:3460/');assert.equal(base.hostname,'127.0.0.1');
 page.on('pageerror',error=>errors.push(error.message));
 await page.route('**/*',route=>{
  if(new URL(route.request().url()).origin!==base.origin){blocked++;return route.abort();}
  return route.continue();
 });
 await page.route('**/api/**',route=>{
  assert.equal(route.request().method(),'GET');reads++;
  const path=new URL(route.request().url()).pathname;let json=[];
  if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
  else if(path.endsWith('/conversations'))json=[{id:'conversation',title:'图片识别进度'}];
  else if(path.endsWith('/history'))json={events:historyEvents,more:false};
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
 await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:12,kind:'job.completed',turn_id:'review',payload:{job_id:'generation',kind:'run_generation',queue_wait_ms:4000,processing_elapsed_ms:90000,result:{ok:true,title:'结果已保存',plan_update:'unavailable'},assets:[]}}));
 const completed=page.locator('[data-job-card="generation"]');assert.match(await completed.innerText(),/处理用时 01:30/);
 assert.match(await completed.innerText(),/未能同步到拍摄方案，请勿重复生成/);
 const retained = await page.evaluate(()=>generationOutputAssets({kind:'run_generation',
  result:{plan_update:'attached',design_results:[{status:'completed',asset_id:'delivered'},{status:'failed',asset_id:'other'}]}},
  [{id:'other'},{id:'delivered'}]));
 assert.deepEqual(retained,{outputs:[{id:'delivered'}],retained:true});
 const at=Date.now();
 const counts={video:{completed:0,pending:2,failed:2,reasons:['生成积分不足']}};
 historyEvents=[
  {seq:13,kind:'job.queued',turn_id:'partial',payload:{job_id:'partial',kind:'run_generation',queued_at:at}},
  {seq:14,kind:'job.started',turn_id:'partial',payload:{job_id:'partial',at}},
  {seq:15,kind:'job.progress',turn_id:'partial',payload:{job_id:'partial',at,stage:'provider_rejected',item_id:'shot_04',generation_counts:counts}},
 ];
 await page.evaluate(events=>events.forEach(event=>applyStudioEvent(activeTab(),event)),historyEvents);
 const partial=page.locator('[data-live-job="partial"]');
 assert.match(await partial.innerText(),/2 个镜头仍在处理/);
 assert.match(await partial.innerText(),/第4镜.*未受理/);
 assert.match(await partial.innerText(),/2 个镜头未完成：生成积分不足/);
 const polling={seq:16,kind:'job.progress',turn_id:'partial',payload:{job_id:'partial',at:at+1000,stage:'provider_waiting',item_id:'shot_01',percent:40,generation_counts:counts}};
 historyEvents.push(polling);
 await page.evaluate(event=>applyStudioEvent(activeTab(),event),polling);
 assert.match(await partial.innerText(),/2 个镜头未完成：生成积分不足/);
 await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 assert.match(await partial.innerText(),/2 个镜头仍在处理/);
 assert.match(await partial.innerText(),/2 个镜头未完成：生成积分不足/);
 for(const width of [320,390,1280]) {
  await page.setViewportSize({width,height:900});
  assert(await partial.evaluate(node=>node.scrollWidth<=node.clientWidth+1),'Partial failure card overflows');
 }
 const origin=Date.now()-90000;
 let seq=17;
 const event=(kind,payload)=>({seq:seq++,kind,turn_id:'details',payload:{job_id:'details',...payload}});
 const queue=event('job.queued',{kind:'run_generation',queued_at:origin-2000});
 const begin=event('job.started',{kind:'run_generation',processing_started_at:origin,queue_wait_ms:2000});
 const progress=(stage,item_id,seconds,extra={})=>event('job.progress',{
   at:origin+1000*seconds,display_phase:'generating',phase_started_at:origin,stage,item_id,
   message:'private detail https://private.invalid/secret',...extra,
 });
 const send=entry=>page.evaluate(e=>applyStudioEvent(activeTab(),e),entry);
 const details=page.locator('[data-live-job="details"]');
 const step=details.locator(':scope > p').first();
 const since=()=>step.locator('[data-progress-since]').getAttribute('data-progress-since');
 const readsBefore=reads;
 await send(queue);await send(begin);
 await send(progress('workspace_preparing',null,1,{message:'正在准备素材（1/5）'}));
 assert.match(await step.innerText(),/准备.*素材（1\/5）/);
 await send(progress('processing_inputs',null,2));assert.match(await step.innerText(),/读取.*素材/);
 await send(progress('provider_submitting','shot_01',4,{percent:45}));
 assert.match(await step.innerText(),/第1镜.*提交.*等待确认是否受理/);
 assert.doesNotMatch(await step.innerText(),/已受理|%/);
 await send(progress('provider_accepted','shot_01',6));
 assert.equal(await since(),String(origin+6000),'acceptance inherited submission clock');
 assert.match(await step.innerText(),/已受理/);
 await send(progress('provider_waiting','shot_01',9,{percent:31}));
 assert.match(await step.innerText(),/等待生成结果.*31%/);
 await send(progress('provider_waiting','shot_02',20,{percent:200}));
 assert.doesNotMatch(await step.innerText(),/%/);
 assert.equal(await since(),String(origin+20000));
 await send(progress('provider_waiting','shot_01',21,{percent:33}));
 assert.equal(await since(),String(origin+9000),'other shot reset waiting clock');
 await send(progress('provider_status_unavailable','shot_01',22,{percent:88}));
 assert.match(await step.innerText(),/已受理.*暂时查不到/);
 assert.doesNotMatch(await step.innerText(),/%|失败/);
 await send(progress('workspace_preparing',null,23));
 assert.equal(await since(),String(origin+22000),'worker recovery reset a known wait');
 await send(progress('provider_waiting_response','design_02',30));
 assert.match(await step.innerText(),/第2张参考图.*等待图片返回.*尚未确认/);
 const unconfirmed=progress('provider_unconfirmed','design_02',48,{stage_started_at:origin+35000,percent:100,generation_counts:{image:{pending:3,unconfirmed:1}}});
 await send(unconfirmed);
 assert.equal(await since(),String(origin+35000));
 await send(progress('provider_unconfirmed','design_02',49,{stage_started_at:origin+49000}));
 assert.equal(await since(),String(origin+35000),'a repeated sample restarted the stage');
 assert.doesNotMatch(await details.innerText(),/private|secret|自动重试|重新提交/);
 assert.equal(reads,readsBefore,'progress caused extra API requests');
 historyEvents.push(queue,begin,unconfirmed);
 await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 assert.match(await step.innerText(),/尚未确认.*请勿重复提交/);
 assert.match(await details.innerText(),/1 张图片结果待确认/);
 assert.match(await details.innerText(),/2 张图片仍在处理/);
 assert.doesNotMatch(await step.innerText(),/%|正在核查|已受理|private|secret/);
 assert.equal(await since(),String(origin+35000),'history tail did not restore the original stage time');
 for(const [stage,expected] of [['artifact_pending',/已生成，等待取回结果/],
                                ['artifact_downloading',/下载生成结果/],['artifact_verifying',/检查生成结果/],
                                ['publishing',/保存并准备交付/]]){
   await send(progress(stage,'shot_02',52));
   assert.match(await step.innerText(),expected);
 }
 await send(progress('provider_waiting','shot_02',55,{revision:1}));
 await send(progress('provider_waiting','shot_02',61,{revision:2}));
 await send(progress('provider_failed','shot_02',62,{revision:1}));
 assert.equal(await since(),String(origin+61000),'revised request used old timing or stale update');
 await send(event('job.cancel_requested',{kind:'run_generation',at:origin+65000}));
 await send(progress('provider_waiting','shot_02',72));
 assert.match(await step.innerText(),/已收到取消请求/);
 assert.equal(await since(),String(origin+65000));
 await send(progress('provider_waiting','shot_02',73,{cancel_notice:'true'}));
 await send(progress('provider_failed','shot_02',74,{cancel_notice:true}));
 assert.match(await step.innerText(),/已收到取消请求/);
 const notice=progress('provider_waiting','shot_02',75,{cancel_notice:true,stage_started_at:origin+61000});
 await send(notice);
 await send(event('job.cancel_requested',{kind:'run_generation',at:origin+76000}));
 await send(progress('provider_waiting','shot_02',77));
 assert.match(await step.innerText(),/第2镜.*无法取消.*按交付结果结算/);
 assert.equal(await since(),String(origin+61000));
 assert.doesNotMatch(await details.innerText(),/private|secret|取消处理中/);
 // The bounded history context can omit the earlier cancel_requested event.
 historyEvents.push(notice);
 await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 assert.match(await step.innerText(),/第2镜.*无法取消.*按交付结果结算/);
 assert.equal(await since(),String(origin+61000));
 assert(await details.getByRole('button',{name:'已受理项无法取消'}).isDisabled());
 assert.doesNotMatch(await details.innerText(),/private|secret|取消处理中/);
 await send(event('job.cancelled',{kind:'run_generation',result:{message:'生成任务已取消'}}));
 await send(progress('provider_waiting','shot_02',80));
 assert.equal(await details.count(),0,'late progress revived a cancelled request');
 assert.match(await page.locator('[data-job-card="details"]').innerText(),/已取消/);
 assert.deepEqual(errors,[]);assert.equal(blocked,0);
 assert.equal(await partial.getAttribute('data-live-job'),'partial');
 const selector='provider_partial_progress',execution=process.env.V6_BROWSER_EXECUTION_ID;
 for(const check of [
  {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
  {operation:'no_duplicate_side_effects',submit_count:0,result_count:1},
  {operation:'original_identity_preserved',matched_count:1,job_id:'partial',failed_count:2,pending_count:2,reload_checked:true},
 ])console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed',...check}));
 console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,
  blocked_external_requests:blocked,writes:0,reads}));
 console.log('PASS: per-target stage and elapsed time survive alternating updates and replay; cancellation and unknown responses do not submit or leak details');
 console.log('PASS: partial rejection reason persists beside pending count through later progress and history reload; mobile/desktop widths; no extra submission');
 console.log('PASS: visible ordinal and verified total, system queue versus processing, generation/slot wait/result phases, replay uses original phase time, repeated events keep clock, new images reset clock, completed task retains its queue and processing times');
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1});
