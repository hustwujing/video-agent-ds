// Actual Chromium; controlled API/history events, no model, cloud or SQL calls.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',
  case:'v6_storyboard_browser_contract',execution_id:process.env.V6_BROWSER_EXECUTION_ID,
  operation,outcome:'passed',...data}));

(async () => {
  const base = process.env.TEST_BASE;
  assert(base && ['127.0.0.1', 'localhost'].includes(new URL(base).hostname), 'owned loopback TEST_BASE required');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH, args:['--no-sandbox', '--no-proxy-server']});
  try {
    const page = await browser.newPage({serviceWorkers:'block'});
    const cid='a'.repeat(32), first='b'.repeat(32), reply='c'.repeat(32), gate='d'.repeat(32), edit='e'.repeat(32);
    const errors=[], writes=[], external=[], events=[];
    const statuses=new Map([[first,'running']]), jobs=new Map();
    let card=null, deliveryUnknown=true, cancelRequested=false, reads=0, streams=0;
    page.on('pageerror', error => errors.push(error.message));
    const event=(kind,turn_id,payload)=>({seq:events.length+1,kind,turn_id,payload});
    const append=(kind,turn,payload)=>{const row=event(kind,turn,payload);events.push(row);return row;};
    const at=Date.now()-5000;
    append('turn.queued',first,{source:'user',text:'两位朋友在车站重逢，请设计分镜',request_id:'original-request',queued_at:at});
    append('turn.started',first,{source:'user',at});
    append('turn.progress',first,{status:'working',message:'分镜师正在设计分镜',at});
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==new URL(base).origin){external.push(route.request().resourceType());return route.abort();}
      return route.continue();
    });
    await page.route('**/api/**',async route=>{
      const request=route.request(),url=new URL(request.url()),path=url.pathname;
      if(url.origin!==new URL(base).origin){external.push(request.resourceType());return route.abort();}
      if(request.method()==='GET')reads++;
      else writes.push({path,body:request.postDataJSON()});
      let json={};
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'受控分镜澄清'}];
      else if(path.endsWith('/history')){
        const visible=events.filter(e=>url.searchParams.has('tail')||e.seq>Number(url.searchParams.get('after')||0));
        json={events:visible.map(e=>({...e,payload:{...e.payload,_turn_status:statuses.get(e.turn_id)||null}})),
          cursor:events.length,more:false,more_before:false,first_seq:1,
          state:{turns:[...statuses].filter(([,status])=>['queued','running'].includes(status)).map(([id,status])=>({id,status})),
            jobs:[...jobs].map(([id,status])=>({id,status})),approvals:[],interactions:card?[card]:[]}};
      } else if(path.endsWith('/activity'))json={running:[...statuses.values()].includes('running'),queued:[...statuses.values()].includes('queued'),cursor:events.length};
      else if(path.endsWith('/events')){
        streams++;
        return route.fulfill({contentType:'text/event-stream',body:'event: reconnect\ndata: {"retry_after_ms":60000}\n\n'});
      } else if(path.endsWith('/responses')){
        assert.equal(path,new URL(base).pathname+'api/conversations/'+cid+'/interactions/'+gate+'/responses');
        const body=request.postDataJSON();assert.equal(body.revision,1);assert.equal(body.action,'select');
        assert.deepEqual(body.selected_ids,['friends']);
        if(deliveryUnknown){
          console.log(JSON.stringify({event:'browser.fixture.transport',case:'v6_storyboard_browser_contract',
            execution_id:process.env.V6_BROWSER_EXECUTION_ID,request_id:body.request_id,gate_id:gate,
            error_code:'fixture_reply_transport_aborted',error_phase:'browser_transport',side_effect_state:'none',
            reason:'controlled_reply_route_aborted_before_backend',injection_point:'original_clarification_reply',submit_count:1}));
          return route.abort('failed');
        }
        card={...card,status:'answered',response:{action:body.action,selected_ids:body.selected_ids,text:body.text,attachments:[]}};
        return route.fulfill({status:202,json:{...card,turn_id:reply}});
      } else if(path.endsWith('/cancel')){
        assert.equal(path,new URL(base).pathname+'api/conversations/'+cid+'/turns/'+reply+'/cancel');
        cancelRequested=true;
        return route.fulfill({status:202,json:{status:'cancel_requested'}});
      } else if(request.method()!=='GET')assert.fail('Unexpected fixture write: '+path);
      return route.fulfill({json});
    });
    const loaded=async()=>page.waitForFunction(()=>activeTab()?.historyInitialized&&!activeTab().liveHistorySync&&!activeTab().historyPending);
    const live=async(kind,turn,payload)=>{
      const row=append(kind,turn,payload);
      await page.evaluate(row=>{activeTab().cursor=row.seq;applyStudioEvent(activeTab(),row);},row);
    };
    const stage=()=>page.locator('#chat-active-status');
    await page.goto(base);await loaded();
    assert((await stage().innerText()).includes('分镜师正在设计分镜'));
    assert.equal(await page.locator('.tool-line').count(),0,'durable progress is not a fabricated tool record');
    await page.reload();await loaded();
    assert((await stage().innerText()).includes('分镜师正在设计分镜'),'running history lost the durable role progress');
    await live('turn.progress',first,{status:'working',message:'分镜师已提出待确认信息，主导演正在核对',at:Date.now()});
    assert((await stage().innerText()).includes('分镜师已提出待确认信息，主导演正在核对'));
    await live('assistant.message',first,{text:'需要你决定两位人物的关系，我收到选择后会继续安排分镜。'});
    card={id:gate,revision:1,status:'pending',schema:'ask_user/v1',gate_type:'clarify_choice',title:'两位人物是什么关系？',
      description:'请确认故事中的关系，主导演将据此继续安排分镜。',media_modality:'text',selection_mode:'single',
      allow_custom:true,allow_refresh:false,allow_upload:false,options:[{id:'friends',label:'多年朋友',media:[]},{id:'siblings',label:'兄妹',media:[]}]};
    await live('interaction.required',first,card);
    statuses.set(first,'completed');await live('turn.completed',first,{});
    assert.equal(await page.locator('#chat-active-status').count(),0,'completed parent retained a running role label');
    assert.deepEqual(await page.locator('.director-body > small').allTextContents(),['主导演'],'child Agent spoke directly to the user');
    await page.reload();await loaded();
    assert.equal(await page.locator('#chat-active-status').count(),0,'terminal history resurrected temporary progress');
    await page.locator('[data-interaction-id]').waitFor();
    await page.locator('[data-a="interactionPick"]').first().click();
    await page.locator('[data-a="interactionConfirm"]').click();
    await page.locator('[data-a="interactionRetry"]').waitFor();
    assert.equal(writes.length,1);assert.match(writes[0].body.request_id,/^[a-f0-9]{32}$/);
    const originalBody=structuredClone(writes[0].body);
    await page.reload();await loaded();
    assert.equal(writes.length,1,'unknown card reply automatically resubmitted on refresh');
    assert.equal(await page.locator('.interaction-option.selected').count(),1,'clarification selection lost on refresh');
    deliveryUnknown=false;
    await page.locator('[data-a="interactionRetry"]').click();
    await page.waitForFunction(id=>activeTab().interactions.get(id)?.status==='answered',gate);
    assert.equal(writes.length,2);assert.deepEqual(writes[1].body,originalBody,'reply changed its original request or revision');
    checkpoint('original_identity_preserved',{matched_count:1,result_revision:originalBody.revision,
      request_id:originalBody.request_id,gate_id:gate});
    await live('interaction.updated',first,{id:gate,revision:1,status:'answered',response:card.response});
    statuses.set(reply,'queued');await live('turn.queued',reply,{source:'interaction',id:gate,origin_turn_id:first,queued_at:Date.now()});
    assert((await stage().innerText()).includes('等待主导演接手'));
    statuses.set(reply,'running');await live('turn.started',reply,{source:'interaction',at:Date.now()});
    await live('turn.progress',reply,{status:'working',message:'分镜师正在设计分镜',at:Date.now()});
    await live('turn.progress',reply,{status:'working',message:'分镜师已完成方案，主导演正在整理',at:Date.now()});
    assert((await stage().innerText()).includes('分镜师已完成方案，主导演正在整理'));
    await page.reload();await loaded();
    assert((await stage().innerText()).includes('分镜师已完成方案，主导演正在整理'),'completed child phase lost while parent remains active');
    const beforeCancel=writes.length;
    await page.locator('[data-a="stopReply"]').click();
    await page.waitForFunction(()=>activeTab().runningTurn!==null);
    assert(cancelRequested);assert.equal(writes.length,beforeCancel+1);
    assert.equal(await page.evaluate(()=>activeTab().runningTurn),reply,'cancel HTTP receipt falsely ended the parent');
    await live('turn.cancel_requested',reply,{});
    assert(await page.locator('[data-a="stopReply"]').isDisabled());
    await page.reload();await loaded();
    assert.equal(await page.evaluate(()=>activeTab().runningTurn),reply,'pending cancellation did not restore original turn');
    assert(await page.locator('[data-a="stopReply"]').isDisabled(),'refresh enabled duplicate cancellation');
    statuses.set(reply,'cancelled');await live('turn.cancelled',reply,{text:'已停止本次回复，原任务记录已保留'});
    await live('turn.progress',reply,{status:'working',message:'分镜师已完成方案，主导演正在整理',at:Date.now()});
    assert.equal(await page.locator('#chat-active-status').count(),0,'late child progress resurrected a cancelled parent');
    await page.reload();await loaded();
    assert.equal(await page.locator('[data-a="stopReply"]').count(),0);
    assert.equal(await page.locator('#chat-active-status').count(),0,'cancelled history restored old progress');
    jobs.set(edit,'running');
    await live('job.queued',reply,{job_id:edit,kind:'agent_edit'});
    await live('job.started',reply,{job_id:edit,at:Date.now()});
    await live('job.progress',reply,{job_id:edit,stage:'agent_activity',revision:0,at:Date.now(),activity:{operations:1,
      current:{id:'owned-operation',kind:'model',elapsed_ms:10},recent:[],reports:[{id:1,elapsed_ms:0,text:'正在核对素材与剪辑要求'}]}});
    assert((await page.locator('[data-live-job]').innerText()).includes('剪辑师'));
    assert.equal(await page.locator('.task-report-meta > span').innerText(),'剪辑师');
    await page.reload();await loaded();
    assert.equal(await page.locator('.task-report-meta > span').innerText(),'剪辑师','refresh lost the editor public report');
    assert((await page.locator('.task-report').innerText()).includes('正在核对素材与剪辑要求'));
    for(const width of [1360,390,320]){
      await page.setViewportSize({width,height:844});
      const bounds=await page.locator('.interaction-card, [data-live-job]').evaluateAll(nodes=>nodes.map(node=>{
        const r=node.getBoundingClientRect();return {left:r.left,right:r.right,width:innerWidth};
      }));
      assert(bounds.length>=2);
      assert(bounds.every(r=>r.left>=-1&&r.right<=r.width+1),'role or clarification card overflowed viewport');
      assert(!(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1)));
    }
    assert.deepEqual(errors,[]);assert.equal(writes.length,3);assert(reads<80);assert(streams<12);
    assert.equal(external.length,0,'unexpected nonlocal browser request');
    assert.deepEqual(writes[1].body,writes[0].body);assert.equal(writes.filter(w=>w.path.endsWith('/cancel')).length,1);
    checkpoint('no_duplicate_side_effects',{submit_count:writes.length,result_count:1});
    checkpoint('dedicated_tools_first',{submit_count:external.length,result_count:reads});
    console.log(JSON.stringify({case:'v6_storyboard_browser_contract',passed:true,fidelity:'browser_contract',
      model_calls:0,sql_calls:0,writes:writes.length,reads,streams,blocked_external_requests:external.length,
      covered:['durable_storyboard_progress','clarification_via_main_director','original_reply_after_unknown',
        'parent_completion_hides_temporary_progress','cancel_waits_for_terminal','cancel_reload_and_late_progress','editor_label','mobile_layout'],
      not_covered:['real_model_input_required','actual_director_reply_tool_call','cloud_availability']}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
