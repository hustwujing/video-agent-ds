const contract=require('./browser_contract_trace.cjs').frontend(__filename,['history', 'messages'],['POST messages']);
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, args:['--no-sandbox']});
  try {
    const page = contract.page(await browser.newPage());
    let phase = 'idle', streams = 0, listReads=0, historyReads=0, foregroundEvents=[], historyState=null, activityFails=false, activityReads=0, submissions=0;
    const errors=[];
    page.on('pageerror', error => errors.push(error.message));
    const queued = {seq:1,kind:'turn.queued',turn_id:'task',payload:{source:'user',text:'draft',request_id:'request-test'}};
    const started = {seq:2,kind:'turn.started',turn_id:'task',payload:{source:'user',at:Date.now()}};
    const answer = {seq:3,kind:'assistant.message',turn_id:'task',payload:{text:'final delivery'}};
    const finished = {seq:4,kind:'turn.completed',turn_id:'task',payload:{}};
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url());
      let json = [];
      if (url.pathname.endsWith('/limits')) json={max_input_files:8,browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if (url.pathname.endsWith('/conversations')) {listReads++;json=[{id:'conversation',title:'live test',media_seq:0}];}
      else if (url.pathname.endsWith('/messages')) {
        submissions++;
        return route.fulfill({status:202,json:{turn_id:'storage-accepted'}});
      } else if (url.pathname.endsWith('/history')) {
        historyReads++;
        const events = phase==='idle'?[]:phase==='queued'?[queued]:phase==='running'?[queued,started]:[queued,started,answer,finished];
        json={events:[...events,...foregroundEvents].filter(e=>e.seq>Number(url.searchParams.get('after'))),more:false};
        if (historyState && url.searchParams.has('tail')) json.state=historyState;
      } else if (url.pathname.endsWith('/activity')) {
        activityReads++;
        if (activityFails) return route.fulfill({status:503,headers:{'Retry-After':'30'},json:{detail:'状态服务暂不可用，请稍后重试'}});
        json={running:phase==='running',queued:phase==='queued',cursor:{idle:0,queued:1,running:2,done:4}[phase]};
      } else if (url.pathname.endsWith('/events')) {
        streams++;
        if (streams===1) return route.fulfill({status:503,json:{detail:'SSE busy'}});
        if (streams===2) return route.fulfill({contentType:'text/event-stream',body:
          'event: reconnect\ndata: {"retry_after_ms":1000}\n\n'});
        if(streams===3)return route.fulfill({contentType:'text/event-stream',body:
          'id: 3\ndata: {"seq":3,"kind":"turn.failed","payload":null}\n\nid: 4\ndata: '+JSON.stringify(finished)+'\n\n'});
        phase='done';
        return route.fulfill({contentType:'text/event-stream',body:
          `id: 3\ndata: ${JSON.stringify(answer)}\n\nid: 4\ndata: ${JSON.stringify(finished)}\n\nevent: activity\ndata: {"running":false,"queued":false,"cursor":4}\n\n`});
      }
      return route.fulfill({json});
    });
    await page.goto(process.env.TEST_BASE || 'http://127.0.0.1:3459/');
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt && !activeTab().historyPending);
    assert.equal(streams,0,'idle page opened SSE');
    await page.waitForFunction(()=>activeTab()?.liveStatusOk);
    assert(await page.locator('#conversation-connection').isHidden(), 'idle view falsely reported disconnect');
    phase='queued';
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab()?.cursor===1);
    assert.equal(streams,0,'queued task opened SSE');
    activityFails=true;
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab()?.liveSyncError);
    assert((await page.locator('#chat-active-status').innerText()).includes('进度暂未同步'));
    assert(!(await page.locator('#chat-active-status').innerText()).includes('正在排队'));
    assert.equal(await page.locator('#chat-active-status [data-progress-since]').count(),0,'unknown progress kept counting as queue time');
    const failedReads=activityReads;
    await page.waitForTimeout(150);
    assert.equal(activityReads,failedReads,'status error caused immediate retry');
    activityFails=false;
    phase='running';
    // Advance browser wall time beyond the original failure deadline; restarting
    // a watcher must no longer bypass the activity Retry-After either.
    await page.clock.setFixedTime(Date.now()+31000);
    await page.evaluate(()=>connectLiveSse());
    await page.waitForFunction(()=>activeTab()?.sseRetryAt>Date.now() && !S.eventSource);
    assert.equal(streams,1,'rejected stream immediately retried');
    await page.evaluate(()=>{connectLiveSse();connectLiveSse();});
    await page.waitForTimeout(100);
    assert.equal(streams,1,'manual watcher restart bypassed backoff');
    await page.evaluate(()=>{activeTab().sseRetryAt=0;connectLiveSse();});
    await page.waitForFunction(()=>activeTab()?.sseRetryAt>Date.now() && !S.eventSource && activeTab().sseFailures===0);
    assert.equal(streams,2,'normal rotation did not close the stream');
    await page.evaluate(()=>{activeTab().sseRetryAt=0;connectLiveSse();});
    await page.waitForFunction(()=>activeTab()?.liveSyncError && !S.eventSource,null,{timeout:2500});
    assert.equal(await page.evaluate(()=>activeTab().cursor),2);
    assert.match(await page.evaluate(()=>activeTab().liveSyncDetail),/实时事件/);
    assert.equal(streams,3);
    await page.evaluate(()=>{activeTab().sseRetryAt=0;activeTab().refreshRetryAt=0;connectLiveSse();});
    await page.waitForFunction(()=>activeTab()?.cursor===4 && !S.eventSource);
    assert.equal(streams,4,'running task did not reconnect after backoff');
    assert(await page.evaluate(()=>activeTab().history.some(item=>item.text==='final delivery')));
    await page.clock.setFixedTime(Date.now());
    await page.reload();
    await page.waitForFunction(()=>activeTab()?.cursor===4 && !activeTab().historyPending);
    assert.equal(streams,4,'refresh of completed task opened SSE');
    // Server rotation and completion must not consume the client handover.
    assert.equal(await page.evaluate(()=>sessionStorage.getItem(streamCloseKey)), null);
    const closedAt = await page.evaluate(()=>{
      sessionStorage.setItem(streamCloseKey, 'invalid');
      const first = streamDrainUntil(true);
      const second = streamDrainUntil(true);
      return [first, second, Date.now()];
    });
    assert.deepEqual(closedAt, [0, closedAt[2]+30000, closedAt[2]]);
    await page.reload();
    await page.waitForFunction(()=>activeTab()?.cursor===4 && !activeTab().historyPending);
    assert.equal(await page.evaluate(()=>streamDrainUntil()),closedAt[1]);
    await page.clock.setFixedTime(closedAt[1]);
    assert.equal(await page.evaluate(()=>streamDrainUntil()),0);
    assert.deepEqual(await page.evaluate(()=>{
      sessionStorage.setItem(streamCloseKey, JSON.stringify([Date.now()+60000, false]));
      const set = Storage.prototype.setItem;
      Storage.prototype.setItem = ()=>{ throw new DOMException('disabled', 'SecurityError'); };
      try { return [streamDrainUntil(true), streamDrainUntil(true) - Date.now()]; }
      finally { Storage.prototype.setItem = set; }
    }), [0, 30000]);
    await page.clock.setFixedTime(Date.now());
    const beforeOnline = activityReads;
    await page.evaluate(()=>{
      window.dispatchEvent(new Event('offline'));
      window.dispatchEvent(new Event('online'));
    });
    await page.waitForFunction(()=>!S.foregroundRefresh && !activeTab().historyPending);
    await page.waitForTimeout(150);
    assert(activityReads > beforeOnline, 'returning online did not resume the activity watcher');
    assert.equal(streams, 4, 'resuming an idle page opened a stream');
    const beforeList=listReads,beforeHistory=historyReads;
    await page.evaluate(()=>{
      Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.waitForTimeout(100);
    assert.equal(listReads,beforeList);assert.equal(historyReads,beforeHistory);
    foregroundEvents=[{seq:5,kind:'assistant.message',turn_id:'task',payload:{text:'后台完成后的新消息'}}];
    await page.evaluate(()=>{
      S.lastForegroundRefresh=0;
      Object.defineProperty(document,'hidden',{configurable:true,get:()=>false});
      document.dispatchEvent(new Event('visibilitychange'));
      window.dispatchEvent(new Event('focus'));
      window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));
    });
    await page.waitForFunction(()=>activeTab()?.cursor===5,{timeout:5000});
    assert.equal(listReads,beforeList+1,'foreground events were not coalesced');
    assert.equal(historyReads,beforeHistory+1,'foreground did not immediately sync history');
    const start=Date.now()-90000;
    await page.evaluate(at=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:5,kind:'turn.queued',turn_id:'review',payload:{source:'media',origin_turn_id:'task',job_id:'generated',kind:'run_generation',status:'completed',queued_at:at}});
    },start);
    let status=page.locator('#chat-active-status');
    assert((await status.innerText()).includes('画面已生成，等待主导演验收'));
    assert((await status.innerText()).includes('系统排队'));
    await page.evaluate(at=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:5.1,kind:'turn.queued',turn_id:'studio-wait',payload:{source:'studio',action:'video_read',queued_at:at}});
      applyStudioEvent(tab,{seq:5.2,kind:'turn.queued',turn_id:'copy-wait',payload:{source:'copy',queued_at:at}});
    },start);
    assert((await status.innerText()).includes('验收请求已提交，等待主导演接手'));
    assert((await status.innerText()).includes('复制方案已就绪，等待主导演接手'));
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:5.3,kind:'turn.completed',turn_id:'studio-wait',payload:{}});
      applyStudioEvent(tab,{seq:5.4,kind:'turn.completed',turn_id:'copy-wait',payload:{}});
    });
    await page.evaluate(at=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:6,kind:'turn.started',turn_id:'review',payload:{source:'media',at}});
    },start);
    assert((await status.innerText()).includes('主导演已接手，正在验收生成结果'));
    await page.evaluate(at=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:7,kind:'turn.progress',turn_id:'review',payload:{at,message:'正在检查第8镜画面中的角色和细节',stage_status:'running'}});
    },start);
    assert((await status.innerText()).includes('正在检查第8镜画面中的角色和细节'));
    assert((await status.innerText()).includes('本步骤已用'));
    assert.equal(await page.evaluate(()=>activeTab().turnStageAt),start);
    await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:8,kind:'turn.progress',turn_id:'review',payload:{at:Date.now(),message:'正在检查第8镜画面中的角色和细节',stage_status:'running'}}));
    assert.equal(await page.evaluate(()=>activeTab().turnStageAt),start,'duplicate phase reset its elapsed time');
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:9,kind:'turn.progress',turn_id:'review',payload:{at:Date.now(),message:'第8镜画面检查完成',stage_status:'completed'}});
      applyStudioEvent(tab,{seq:10,kind:'job.queued',turn_id:'review',payload:{job_id:'generation',kind:'run_generation'}});
      applyStudioEvent(tab,{seq:11,kind:'job.progress',turn_id:'review',payload:{at:Date.now(),job_id:'generation',stage:'provider_waiting',item_id:'shot_08',percent:20,generation_counts:{video:{completed:6,pending:3}}}});
    });
    const text=await status.innerText();
    assert(text.includes('第8镜画面检查完成') && text.includes('第8镜'));
    assert(text.includes('已生成 6 个镜头') && text.includes('3 个镜头仍在处理'));
    assert(!text.includes('shot_08') && !text.includes('上游') && !text.includes('沙箱'));
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:12,kind:'job.queued',turn_id:'review',payload:{job_id:'retrying',kind:'agent_edit'}});
      applyStudioEvent(tab,{seq:13,kind:'job.issue',turn_id:'review',payload:{job_id:'retrying',message:'脚本命令执行失败（退出码 1）'}});
      applyStudioEvent(tab,{seq:14,kind:'job.started',turn_id:'review',payload:{job_id:'retrying',at:Date.now()-4000}});
      applyStudioEvent(tab,{seq:15,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'sandbox_allocating',at:Date.now()-3000}});
      applyStudioEvent(tab,{seq:16,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'agent_reading',at:Date.now()-2000}});
      applyStudioEvent(tab,{seq:17,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'agent_writing',at:Date.now()-1000}});
      applyStudioEvent(tab,{seq:17.5,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'agent_retrying',message:'执行方式需要调整，正在自动重试（1/5）',at:Date.now()-500}});
      applyStudioEvent(tab,{seq:18,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'agent_running',at:Date.now()}});
      window.runningStatusCount=(document.querySelector('[data-live-job="retrying"]')?.innerText.match(/正在执行任务/g)||[]).length;
      applyStudioEvent(tab,{seq:19,kind:'job.progress',turn_id:'review',payload:{job_id:'retrying',stage:'agent_activity',revision:0,at:Date.now(),activity:{operations:1,current:{id:'operation-1',kind:'execute',elapsed_ms:100},recent:[]}}});
    });
    assert.equal(await page.locator('#chat .sandbox-issues').count(),0,'transient error shown while running');
    await page.locator('[data-live-job="retrying"] details summary').click();
    const visibleSteps=await page.locator('[data-live-job="retrying"] .progress-steps').innerText();
    assert(visibleSteps.includes('正在准备处理任务') && visibleSteps.includes('正在查看输入和要求'));
    assert(visibleSteps.includes('正在准备执行方案') && !visibleSteps.includes('正在执行任务'));
    assert(visibleSteps.includes('执行方式需要调整，正在自动重试（1/5）'));
    const visibleCard=await page.locator('[data-live-job="retrying"]').innerText();
    assert.equal(await page.evaluate(()=>runningStatusCount),1,'agent running status was not shown exactly once');
    assert((visibleCard.match(/正在执行任务/g)||[]).length<=1,'current execution status was repeated in the history list');
    assert(!visibleSteps.includes('sandbox_') && !visibleSteps.includes('agent_'));
    await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:20,kind:'job.completed',turn_id:'review',payload:{job_id:'retrying',kind:'agent_edit',result:{title:'已恢复成功'}}}));
    assert.equal(await page.locator('#chat .sandbox-issues').count(),0,'recovered error shown after success');
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:21,kind:'job.queued',turn_id:'review',payload:{job_id:'failure',kind:'agent_edit'}});
      applyStudioEvent(tab,{seq:22,kind:'job.issue',turn_id:'review',payload:{job_id:'failure',message:'脚本命令执行失败（退出码 1）'}});
      applyStudioEvent(tab,{seq:23,kind:'job.failed',turn_id:'review',payload:{job_id:'failure',kind:'agent_edit',result:{message:'最终未能完成剪辑'}}});
    });
    assert.equal(await page.locator('#chat .sandbox-issues').count(),0,'intermediate failure history shown after final failure');
    assert((await page.locator('[data-job-card="failure"] [role="alert"]').innerText()).includes('最终未能完成剪辑'));
    assert(!(await page.locator('[data-job-card="failure"]').innerText()).includes('退出码 1'));
    const thumbnail=await page.evaluate(()=>{
      const video={kind:'video',label:'第1镜',local_path:'workspace:runs/test/shot.mp4'};
      const template=document.createElement('template');template.innerHTML=artifactThumbnail(video);
      return {image:resolveImgSrc(video),video:!!template.content.querySelector('video'),brokenImage:!!template.content.querySelector('img')};
    });
    assert.equal(thumbnail.image,'');assert(thumbnail.video && !thumbnail.brokenImage);
    await page.evaluate(()=>{
      const tab=activeTab();
      tab.history=[{kind:'assistant',id:'a',text:'第一句话'},
        {kind:'assistant',id:'b',text:'第二句话'},
        {kind:'user',id:'c',text:'收到'},
        {kind:'assistant',id:'d',text:'新的回复'}];
      renderChatStream();
    });
    assert.equal(await page.locator('#chat .director-icon').count(),2);
    assert.equal(await page.locator('#entry-a .director-body > small').innerText(),'主导演');
    assert.equal(await page.locator('#entry-b .director-icon').count(),0);
    assert.equal(await page.locator('#entry-b .director-body > small').count(),0);
    assert((await page.locator('#entry-b').getAttribute('class')).includes('director-continuation'));
    assert((await page.locator('#entry-b').innerText()).includes('第二句话'));
    // A single cumulative snapshot must reconstruct a generic non-media task on reload.
    const at=Date.now();
    const progress=(seq,revision,kind,id='step')=>({seq,kind:'job.progress',turn_id:'task',payload:{
      job_id:'csv',stage:'agent_activity',revision,at,
      activity:{operations:3,responses:2,current:{id,kind,elapsed_ms:9000},
        recent:[{id:'read-input',kind:'read',duration_ms:1200}],
        reports:[{id:1,text:revision===1?'正在核对素材尺寸，随后调整排版。':'排版已调整，正在检查输出文件。',elapsed_ms:2000}]}}});
    foregroundEvents=[{seq:100,kind:'job.queued',turn_id:'task',payload:{job_id:'csv',kind:'agent_edit'}},
      {seq:101,kind:'job.started',turn_id:'task',payload:{job_id:'csv',at:at-20000}},progress(102,1,'execute')];
    await page.reload();
    await page.waitForFunction(()=>activeTab()?.jobs.get('csv')?.activity?.operations===3);
    const card=page.locator('[data-live-job="csv"]');
    assert((await card.innerText()).includes('正在核对素材尺寸'));
    assert.equal(await card.locator('.task-report-meta > span').innerText(),'剪辑师');
    assert((await card.locator('.eyebrow').innerText()).includes('剪辑师'));
    assert((await card.innerText()).includes('刚刚更新'));
    assert(!(await card.innerText()).includes('已执行 3 次操作'),'operation details should start collapsed');
    await card.locator('details summary').click();
    assert((await card.innerText()).includes('已执行 3 次操作'));
    assert((await card.innerText()).includes('读取内容'));
    assert(!(await card.innerText()).includes('画面') && !(await card.innerText()).includes('声音'));
    const activityStart=await page.evaluate(()=>activeTab().jobs.get('csv').stageAt);
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(103,1,'execute'));
    assert.equal(await page.evaluate(()=>activeTab().jobs.get('csv').stageAt),activityStart,'same operation reset timer');
    assert(await card.locator('details').evaluate(node=>node.open),'progress closed expanded details');
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(104,2,'write','new-step'));
    assert((await card.innerText()).includes('排版已调整'));
    const stale=progress(105,1,'execute');stale.payload.processing_started_at=1;
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),stale);
    assert((await card.innerText()).includes('排版已调整'),'old revision replaced current report');
    assert.notEqual(await page.evaluate(()=>activeTab().jobs.get('csv').processing_started_at),1,'old report changed task clock');
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(103,2,'read','old-seq'));
    assert((await card.innerText()).includes('排版已调整'),'old sequence replaced current report');
    const unsafe=progress(105,2,'write');unsafe.payload.activity.reports[0].text='<img src=x onerror="window.reportXss=true">';
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),unsafe);
    assert.equal(await card.locator('.task-report img').count(),0,'report created markup');
    assert(!(await page.evaluate(()=>window.reportXss)));
    await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:106,kind:'job.progress',turn_id:'task',payload:{job_id:'csv',revision:2,stage:'agent_checking',at:Date.now()}}));
    assert.equal(await card.locator('.task-activity').count(),0,'operation remains active during delivery');
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(107,2,'execute'));
    assert.equal(await card.locator('.task-activity').count(),0,'late report replaced delivery checking');
    await page.evaluate(()=>{activeTab().jobs.get('csv').progressRevision=null;});
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(107,2,'execute'));
    assert.equal(await card.locator('.task-activity').count(),0,'missing earlier revision allowed late report during checking');
    await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:108,kind:'job.failed',turn_id:'task',payload:{job_id:'csv',kind:'agent_edit',result:{message:'任务未完成'}}}));
    await page.evaluate(event=>applyStudioEvent(activeTab(),event),progress(109,2,'execute'));
    assert.equal(await card.count(),0,'late progress resurrected terminal task');
    assert((await page.locator('[data-job-card="csv"] [role="alert"]').innerText()).includes('任务未完成'));
    await page.evaluate(()=>document.querySelector('#studio').close());
    assert(await page.evaluate(()=>!S.eventSource));
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:10001,kind:'turn.queued',turn_id:'priority-message',payload:{source:'user',text:'优先消息验证',request_id:'priority-ui',queue_class:1,queued_at:Date.now()}});
    });
    assert((await page.locator('#chat').innerText()).includes('已收到，优先排队'));
    const queueReads={history:historyReads,activity:activityReads,submissions};
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:10002,kind:'turn.started',turn_id:'earlier-work',payload:{source:'media',at:Date.now()}});
      applyStudioEvent(tab,{seq:10003,kind:'turn.queued',turn_id:'followup-work',payload:{source:'studio',action:'video_read',queued_at:Date.now()}});
    });
    assert((await status.innerText()).includes('已收到，等待本对话当前处理完成'));
    assert((await status.locator('.followup-wait').innerText()).includes('等待本对话当前处理完成'));
    assert(!(await status.innerText()).includes('优先排队'));
    assert(!(await status.innerText()).includes('系统排队'));
    await page.evaluate(()=>{
      const tab=activeTab();tab.liveSyncError=true;renderChatStream();
    });
    const unsynced=status.locator('.message-status').filter({hasText:'已收到，进度暂未同步'});
    assert.equal(await unsynced.count(),1);
    assert.equal(await unsynced.locator('[data-progress-since]').count(),0);
    assert(!(await status.innerText()).includes('等待本对话当前处理完成'));
    await page.evaluate(()=>{
      const tab=activeTab();tab.liveSyncError=false;
      applyStudioEvent(tab,{seq:10004,kind:'turn.completed',turn_id:'earlier-work',payload:{}});
    });
    assert((await status.innerText()).includes('已收到，优先排队'));
    assert(!(await status.innerText()).includes('等待本对话当前处理完成'));
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:10005,kind:'turn.started',turn_id:'followup-work',payload:{source:'studio',at:Date.now()}});
    });
    assert((await status.innerText()).includes('等待本对话当前处理完成'));
    await page.evaluate(()=>applyStudioEvent(activeTab(),{seq:10006,kind:'turn.cancelled',turn_id:'followup-work',payload:{text:'已取消'}}));
    assert(!(await status.innerText()).includes('等待本对话当前处理完成'));
    assert.deepEqual({history:historyReads,activity:activityReads,submissions},queueReads,'queue display introduced remote reads or submissions');
    // Tail state can identify the preceding running turn even when its start is outside the event window.
    foregroundEvents=[{seq:10007,kind:'turn.queued',turn_id:'priority-message',payload:{source:'user',text:'整理表格',queue_class:1,queued_at:Date.now()}}];
    historyState={turns:[{id:'preceding-tail',status:'running'},{id:'priority-message',status:'queued'}],jobs:[],approvals:[]};
    await page.evaluate(async()=>{await recentHistoryPage(activeTab(),{runs:new Set(),changed:false,followSubmission:null});renderChatStream();});
    assert((await status.innerText()).includes('已收到，等待本对话当前处理完成'));
    await page.evaluate(()=>{
      const tab=activeTab();
      applyStudioEvent(tab,{seq:10008,kind:'turn.completed',turn_id:'preceding-tail',payload:{}});
      applyStudioEvent(tab,{seq:10009,kind:'turn.started',turn_id:'priority-message',payload:{source:'user',at:Date.now(),queue_wait_ms:12000}});
    });
    assert((await status.innerText()).includes('主导演已接手'));
    assert(!(await status.innerText()).includes('等待本对话当前处理完成'));
    historyState=null;
    assert.deepEqual(errors,[]);
    const accepted=await page.evaluate(async()=>{
      const tab=activeTab(),key='xiaobai:pending:'+tab.id;
      const item={kind:'user',id:'storage-request',requestId:'storage-request',text:'cache cleanup fixture',uploads:[],sentAt:Date.now(),delivery:'sending'};
      tab.history.push(item);localStorage.setItem(key,JSON.stringify(item));
      const remove=Storage.prototype.removeItem;
      Storage.prototype.removeItem=function(name){if(name===key)throw new DOMException('owned storage fault','SecurityError');return remove.call(this,name);};
      try {await deliverMessage(tab,item);return {delivery:item.delivery,acknowledged:item.acknowledged,id:item.id};}
      finally {Storage.prototype.removeItem=remove;localStorage.removeItem(key);}
    });
    assert.deepEqual(accepted,{delivery:'queued',acknowledged:true,id:'storage-accepted'},'local cleanup changed an accepted message into failure');
    assert.equal(submissions,1,'cache failure resubmitted a user message');
    assert.deepEqual(errors,[]);
    const rejected=await page.evaluate(async()=>{
      const tab=activeTab(),item={kind:'user',id:'refused',requestId:'refused',text:'fixture',uploads:[],sentAt:Date.now()};
      const original=window.fetch;
      window.fetch=async()=>Response.json({error:{side_effect_state:'none',message:'附件已失效',guidance:'请重新选择',reference:'refused-id'}},{status:422});
      try {tab.history.push(item);await deliverMessage(tab,item);return item.sendError;}
      finally {window.fetch=original;}
    });
    assert.match(rejected,/未受理.*附件已失效.*请重新选择.*refused-id/);
    const saved=await page.evaluate(async()=>{
      const tab=activeTab(),key='xiaobai:pending:'+tab.id;
      const item={kind:'user',id:'unconfirmed',requestId:'unconfirmed',text:'unconfirmed fixture',uploads:[],sentAt:Date.now(),delivery:'sending'};
      const old=window.fetch;
      window.fetch=async()=>new Response('invalid',{status:202,headers:{'X-Trace-Id':'receipt-test'}});
      try {tab.history.push(item);await deliverMessage(tab,item);return JSON.parse(localStorage.getItem(key));}
      finally {window.fetch=old;}
    });
    assert.equal(saved.delivery,'failed');
    assert.match(saved.sendError,/发送未确认.*receipt-test/);
    await page.reload();
    await page.waitForFunction(()=>S.tabs.some(t=>t.history.some(i=>i.requestId==='unconfirmed'&&i.delivery==='failed')));
    assert.equal(submissions,1,'unconfirmed draft automatically resent on reload');
    contract.verify();
    console.log('PASS: SSE lifecycle, generic activity, snapshot reload, stable timers, stale revision/sequence rejection, terminal state, foreground refresh, same-conversation queue explanation and accepted-message cache failure');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
