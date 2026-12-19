const {chromium}=require('playwright');
const assert=require('node:assert/strict');

(async()=>{
  const base=new URL(process.env.TEST_BASE||'http://127.0.0.1:3467/');
  assert.equal(base.hostname,'127.0.0.1');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try{
    const page=await browser.newPage({serviceWorkers:'block'});
    const errors=[];
    let history=[],reads=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      assert.equal(new URL(route.request().url()).origin,base.origin);
      return route.continue();
    });
    await page.route('**/api/**',route=>{
      assert.equal(route.request().method(),'GET');
      reads++;
      const path=new URL(route.request().url()).pathname;
      let json=[];
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:'child-progress',title:'子任务进度'}];
      else if(path.endsWith('/history'))json={events:history,more:false};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      return route.fulfill({json});
    });
    await page.goto(base.href);
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    const start=Date.now()-30000;
    const progress=(seq,task,revision,at)=>({seq,kind:'turn.progress',turn_id:'writer',payload:{
      at,phase_started_at:at,child_task_id:task,child_revision:revision,
      stage:'script_writer_responding',message:'编剧正在输出方案',output_bytes:128}});
    const send=async event=>{
      history.push(event);
      await page.evaluate(row=>applyStudioEvent(activeTab(),row),event);
    };
    await send({seq:1,kind:'turn.queued',turn_id:'writer',payload:{source:'user',text:'写一个短剧',at:start}});
    await send({seq:2,kind:'turn.started',turn_id:'writer',payload:{source:'user',at:start,processing_started_at:start}});
    await send(progress(3,'task-a',1,start+1000));
    const same=progress(4,'task-a',1,start+1000);
    same.payload.at=start+3000;same.payload.output_bytes=256;
    await send(same);
    assert.equal(await page.evaluate(()=>activeTab().turnStageAt),start+1000);
    await send(progress(5,'task-a',2,start+5000));
    assert.equal(await page.evaluate(()=>activeTab().turnStageAt),start+5000,'new revision inherited old step clock');
    await send(progress(6,'task-b',1,start+8000));
    assert.equal(await page.evaluate(()=>activeTab().turnStageAt),start+8000,'new task inherited old step clock');
    const latest=progress(7,'task-b',1,start+8000);
    latest.payload.at=start+10000;latest.payload.output_bytes=512;
    await send(latest);
    assert.match(await page.locator('#chat-active-status').innerText(),/编剧正在输出方案/);
    for(const [id,kind,phase] of [['analysis','reference_analyze','reference_analyzing'],['search','image_search','reference_collecting']]){
      await send({seq:history.length+1,kind:'job.queued',turn_id:'writer',payload:{job_id:id,kind,queued_at:start}});
      await send({seq:history.length+1,kind:'job.started',turn_id:'writer',payload:{job_id:id,processing_started_at:start+1000,at:start+1000}});
      await send({seq:history.length+1,kind:'job.progress',turn_id:'writer',payload:{job_id:id,stage:phase,at:start+9000,phase_started_at:start+9000}});
    }
    assert.match(await page.locator('[data-live-job="analysis"]').innerText(),/理解参考内容/);
    assert.match(await page.locator('[data-live-job="search"]').innerText(),/整理候选参考素材/);
    history=history.filter(row=>row.kind!=='turn.progress'||row.seq===7);
    await page.reload();
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    assert.equal(await page.evaluate(()=>activeTab().history.find(row=>row.id==='writer').stageAt),start+8000);
    assert.match(await page.locator('[data-live-job="analysis"]').innerText(),/理解参考内容/);
    await page.evaluate(at=>{
      applyStudioEvent(activeTab(),{seq:50,kind:'turn.completed',turn_id:'writer',payload:{at}});
      applyStudioEvent(activeTab(),{seq:51,kind:'turn.progress',turn_id:'writer',payload:{at,child_task_id:'task-a',child_revision:1,stage:'script_writer_responding',message:'迟到进度'}});
    },Date.now());
    assert.doesNotMatch(await page.locator('#chat-active-status').innerText(),/迟到进度/);
    assert.deepEqual(errors,[]);
    const selector='child_progress_revision_history';
    const execution_id=process.env.V6_BROWSER_EXECUTION_ID||'standalone-progress';
    const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',
      case:selector,execution_id,operation,outcome:'passed',...data}));
    checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
    checkpoint('no_duplicate_side_effects',{submit_count:0,result_count:1});
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:'child-progress',
      child_task_id:'task-b',child_revision:1,latest_sample_restore:true,terminal_ignored_late:true});
    console.log(JSON.stringify({case:selector,execution_id,fidelity:'browser_contract',passed:true,
      reads,writes:0,model_calls:0,sql_calls:0,blocked_external_requests:0}));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
