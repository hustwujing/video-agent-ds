// Real Chromium against controlled API payloads; no upstream availability claim.
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',
  case:'v6_reference_source_notice_browser_contract',execution_id:process.env.V6_BROWSER_EXECUTION_ID,
  operation,outcome:'passed',...data}));

(async()=>{
  const base=process.env.TEST_BASE;
  assert(base&&['127.0.0.1','localhost'].includes(new URL(base).hostname),'owned loopback TEST_BASE required');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
  try {
    const page=await browser.newPage({serviceWorkers:'block'}),events=[],errors=[];
    let writes=0,reads=0,external=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==new URL(base).origin){external++;return route.abort();}
      return route.continue();
    });
    await page.route('**/api/**',route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==new URL(base).origin){external++;return route.abort();}
      if(req.method()!=='GET'){writes++;return route.abort();}reads++;
      const path=url.pathname;
      const json=path.endsWith('/limits')?{browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]}:
        path.endsWith('/conversations')?[{id:'reference-fixture',title:'参考来源提示'}]:
        path.endsWith('/history')?{events:events.filter(e=>url.searchParams.has('tail')||e.seq>Number(url.searchParams.get('after')||0)),
          cursor:events.length,more:false,state:{turns:[],jobs:[],approvals:[],interactions:[]}}:
        {running:false,queued:false,cursor:events.length};
      return route.fulfill({json});
    });
    const loaded=()=>page.waitForFunction(()=>activeTab()?.historyInitialized&&!activeTab().liveHistorySync&&!activeTab().historyPending);
    const emit=async(kind,payload)=>{
      const e={seq:events.length+1,kind,turn_id:'original-turn',payload:{...payload,_turn_status:'completed'}};
      events.push(e);await page.evaluate(e=>{activeTab().cursor=e.seq;applyStudioEvent(activeTab(),e);},e);
    };
    const result=async(id,kind,data,event='job.completed')=>emit(event,{job_id:id,kind,result:data,assets:[]});
    await page.goto(base);await loaded();
    const unavailable='参考网站暂时拒绝了访问请求。部分参考来源暂时无法访问，不能据此判断没有匹配结果。你可以提供参考链接、上传素材，或补充作品名和版本。';
    const warnings=[{code:'discovery_source_unavailable',phase:'reference_research',retryable:false,side_effect_state:'none',
      reference:'a'.repeat(32),message:'DO_NOT_RENDER_PROVIDER_BODY',data:{http_status:412}}];
    await result('partial-video','reference_discover',{partial_result:true,user_message:unavailable,warnings});
    const video=page.locator('[data-job-card="partial-video"]');
    assert((await video.innerText()).includes(unavailable));
    assert((await video.locator('.eyebrow').innerText()).includes('已完成'),'source warning changed job outcome');
    assert((await video.innerText()).includes('排查编号 '+'a'.repeat(32)));
    assert.equal(await video.locator('[role="alert"]').count(),0);
    const escaped='参考网站暂时限制了访问频率。<img src=x onerror="window.untrusted=true">';
    await result('partial-image','image_search',{partial_result:true,user_message:escaped,warnings});
    assert((await page.locator('[data-job-card="partial-image"]').innerText()).includes(escaped));
    assert.equal(await page.locator('[data-job-card="partial-image"] img').count(),0,'message became active HTML');
    assert.equal(await page.evaluate(()=>window.untrusted),undefined);
    await result('unrelated','agent_edit',{partial_result:true,user_message:'UNRELATED_NOTICE'});
    await result('not-partial','reference_discover',{partial_result:false,user_message:'NORMAL_NOTICE'});
    await result('invalid-type','reference_discover',{partial_result:true,user_message:{message:'INVALID_NOTICE'}});
    assert.match(await page.locator('[data-job-card="invalid-type"]').innerText(),/不能据此判断没有匹配结果/);
    await result('coerced-partial','image_search',{partial_result:1,user_message:'COERCED_NOTICE'});
    await result('bounded','image_search',{partial_result:true,user_message:'有'.repeat(1300)});
    assert.equal(await page.locator('[data-job-card="bounded"] > p').innerText(),'有'.repeat(1200));
    await result('empty','reference_discover',{status:'no_reliable_result',candidates:[]});
    assert.equal(await page.locator('[data-job-card="empty"] > p').count(),0,'genuine empty fabricated website refusal');
    const emptyText='暂未找到可靠参考，请补充作品名、链接或上传素材。';
    // This is the existing main-director message path, not evidence an LLM obeyed it.
    await emit('assistant.message',{text:emptyText});
    assert((await page.locator('.director-body').innerText()).includes(emptyText));
    assert.equal(await page.locator('.director-body > small').innerText(),'主导演');
    await result('cancelled','reference_discover',{partial_result:true,user_message:unavailable,message:'任务已取消'},'job.cancelled');
    assert((await page.locator('[data-job-card="cancelled"]').innerText()).includes('任务已取消'));
    assert(!(await page.locator('[data-job-card="cancelled"]').innerText()).includes(unavailable));
    await result('missing-video','reference_analyze',{a2a_state:'input-required',summary:'SOURCE_TEXT_NOT_FOR_CARD'});
    const assertMissingVideo=async()=>{
      const card=page.locator('[data-job-card="missing-video"]');
      assert((await card.locator('.eyebrow').innerText()).includes('需要补充素材'));
      assert((await card.innerText()).includes('尚未取得可观看的原片'));
      assert.equal(await card.locator('[role="alert"]').count(),0);
      assert(!(await card.innerText()).includes('SOURCE_TEXT_NOT_FOR_CARD'));
    };
    await assertMissingVideo();
    await result('cancelled-analysis','reference_analyze',{a2a_state:'input-required',message:'任务已取消'},'job.cancelled');
    assert(!(await page.locator('[data-job-card="cancelled-analysis"]').innerText()).includes('需要补充素材'));
    await result('other-input','agent_edit',{a2a_state:'input-required'});
    assert(!(await page.locator('[data-job-card="other-input"]').innerText()).includes('需要补充素材'));
    await result('failed','reference_discover',{partial_result:true,user_message:unavailable,error:{code:'reference_request_failed',phase:'reference_research',
      message:'参考检索未能完成',guidance:'请补充参考链接或上传素材',retryable:false,side_effect_state:'none'}},'job.failed');
    assert((await page.locator('[data-job-card="failed"] [role="alert"]').innerText()).includes('参考检索未能完成'));
    const assertNoRaw=async()=>{
      await assertMissingVideo();
      const text=await page.locator('#chat').innerText();
      for(const marker of ['DO_NOT_RENDER_PROVIDER_BODY','UNRELATED_NOTICE','NORMAL_NOTICE','INVALID_NOTICE','COERCED_NOTICE'])assert(!text.includes(marker));
    };
    await assertNoRaw();
    const before=await video.innerText();
    await page.reload();await loaded();
    assert.equal(await page.locator('[data-job-card="partial-video"]').innerText(),before,'durable history lost source notice');
    checkpoint('original_identity_preserved',{matched_count:1,job_id:'partial-video',turn_id:'original-turn'});
    assert.equal(await page.locator('[data-job-card="partial-video"] .eyebrow').innerText(),'已完成 · 检索不完整');
    assert((await page.locator('.director-body').innerText()).includes(emptyText));
    assert.equal(await page.locator('[data-job-card="empty"] > p').count(),0);
    await assertNoRaw();
    for(const width of [390,320]){
      await page.setViewportSize({width,height:844});
      assert(!(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1)),'source notice overflowed mobile viewport');
    }
    assert.deepEqual(errors,[]);assert.equal(writes,0);assert(reads<30);
    assert.equal(external,0,'unexpected nonlocal browser request');
    checkpoint('no_duplicate_side_effects',{submit_count:writes,result_count:1});
    checkpoint('dedicated_tools_first',{submit_count:external,result_count:reads});
    console.log(JSON.stringify({case:'v6_reference_source_notice_browser_contract',passed:true,fidelity:'browser_contract',
      model_calls:0,sql_calls:0,writes,reads,blocked_external_requests:external,
      covered:['partial_website_refusal','partial_image_notice','plain_text_and_bound','normal_and_empty_not_refusal',
        'main_director_empty_message','analysis_input_required','cancelled_and_failed_unchanged','history_restore','mobile_layout'],
      not_covered:['upstream_availability','llm_message_compliance']}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
