// Real Chromium and original frontend requests; controlled same-origin API only.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const base=new URL(process.env.TEST_BASE||'http://127.0.0.1:3467/');
  assert.equal(base.hostname,'127.0.0.1');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
  try {
    const page=await browser.newPage({serviceWorkers:'block'}),errors=[],writes=[],confirmations=[];
    const cid='a'.repeat(32),gate='b'.repeat(32),run='owned_image_run',turn='c'.repeat(32);
    let reads=0,abort=true,external=0;
    const card={seq:1,kind:'approval.required',payload:{id:gate,run_id:run,phase:'design',summary:'图片确认',
      quote:{domain:'image',phase:'design',model:'gpt-image-2',aspect_ratio:null,estimated_credits:20,items:[
        {id:'teacher',name:'老师定妆',credits:10,image_settings:{aspect_ratio:'3:4',image_resolution:'2K',image_quality:'high'}},
        {id:'scene',name:'窗边场景',credits:10,image_settings:{aspect_ratio:'16:9',image_resolution:'4K',image_quality:'high'}},
      ]}}};
    const alternate=structuredClone(card);alternate.seq=2;alternate.payload.id='e'.repeat(32);
    let history=[card,alternate];
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==base.origin){external++;return route.abort();}
      return route.continue();
    });
    await page.route('**/api/**',async route=>{
      const path=new URL(route.request().url()).pathname;
      let json={};
      if(route.request().method()==='POST'){
        const body=route.request().postDataJSON();
        if(path.endsWith('/studio-actions')){
          writes.push(body);
          if(abort){
            console.log(JSON.stringify({event:'browser.fixture.transport',case:'image_settings_original_request_and_requote',
              execution_id:process.env.V6_BROWSER_EXECUTION_ID,request_id:body.request_id,gate_id:gate,
              error_code:'fixture_settings_transport_aborted',error_phase:'browser_transport',side_effect_state:'none',
              reason:'controlled_settings_route_aborted_before_backend',injection_point:'original_image_settings_submit',submit_count:1}));
            await new Promise(resolve=>setTimeout(resolve,80));return route.abort('failed');
          }
          return route.fulfill({status:202,json:{turn_id:turn}});
        }
        if(path.includes('/approvals/')){
          confirmations.push(body);return route.fulfill({status:200,json:{status:'approved',turn_id:turn}});
        }
        throw Error('Unexpected mutation '+path);
      }
      reads++;
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'图片规格'}];
      else if(path.endsWith('/history'))json={events:history,more:false,cursor:history.length};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:history.length};
      else if(path.endsWith('/turns/'+turn))json={status:'completed'};
      await route.fulfill({json});
    });
    const ready=async()=>{
      await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
      await page.evaluate(()=>{S.browser.action_poll_ms=10;S.browser.action_timeout_ms=3000;});
    };
    await page.goto(base.href);await ready();
    const locator=()=>page.locator('#gate-'+gate);
    assert.match(await locator().innerText(),/teacher · 3:4 · 2K · 高清/);
    assert.match(await locator().innerText(),/scene · 16:9 · 4K · 高清/);
    await locator().getByRole('button',{name:'修改图片设置',exact:true}).click();
    await locator().locator('[data-a="gatePickImageSetting"][data-v$="|aspect_ratio|4:3"]').click();
    await locator().locator('[data-a="gatePickImageSetting"][data-v$="|image_resolution|1K"]').click();
    await locator().locator('[data-a="gatePickImageSetting"][data-v$="|image_quality|medium"]').click();
    const alternateCard=page.locator('#gate-'+alternate.payload.id);
    await alternateCard.getByRole('button',{name:'修改图片设置',exact:true}).click();
    await alternateCard.locator('[data-a="gatePickImageSetting"][data-v$="|image_resolution|2K"]').click();
    await page.reload();await ready();
    assert.match(await locator().innerText(),/保存并重新报价/);
    assert.match(await alternateCard.innerText(),/保存并重新报价/,'another card overwrote the first draft');
    await page.evaluate(async id=>Promise.all([confirmGateWithSchemeA(id),confirmGateWithSchemeA(id)]),gate);
    assert.equal(writes.length,1,'double click submitted two edits');
    assert.deepEqual(writes[0].args,{run_id:run,approval_id:gate,updates:{aspect_ratio:'4:3',image_resolution:'1K',image_quality:'medium'}});
    assert.equal(confirmations.length,0,'editing must not approve generation');
    await page.reload();await ready();
    await locator().getByRole('button',{name:'修改图片设置',exact:true}).click();
    assert.equal(await locator().locator('[data-a="gatePickImageSetting"]:enabled').count(),0,'unknown edit allowed replacement');
    abort=false;
    await locator().getByRole('button',{name:'重试原规格修改',exact:true}).click();
    await page.waitForFunction(id=>S.gateDrafts.get(id)?.mediaSettings?.completed,gate);
    assert.equal(writes.length,2);assert.deepEqual(writes[1],writes[0],'retry changed original request identity');
    assert.equal(confirmations.length,0);
    const drafts=await page.evaluate(id=>JSON.parse(localStorage.getItem('xiaobai:image-settings:'+id)),cid);
    assert.equal(drafts[gate],undefined);assert.equal(drafts[alternate.payload.id].values.image_resolution,'2K');
    const newGate='d'.repeat(32);
    const revised=structuredClone(card);revised.seq=5;revised.payload.id=newGate;
    revised.payload.quote.aspect_ratio='4:3';
    revised.payload.quote.items.forEach(item=>item.image_settings={aspect_ratio:'4:3',image_resolution:'1K',image_quality:null});
    const invalidated={seq:3,kind:'approval.invalidated',payload:{id:gate}};
    const altInvalidated={seq:4,kind:'approval.invalidated',payload:{id:alternate.payload.id}};
    history=[card,alternate,invalidated,altInvalidated,revised];
    await page.evaluate(rows=>rows.forEach(row=>applyStudioEvent(activeTab(),row)),[invalidated,altInvalidated,revised]);
    assert.equal(await page.evaluate(id=>localStorage.getItem('xiaobai:image-settings:'+id),cid),null);
    const fresh=page.locator('#gate-'+newGate);
    assert.equal(await locator().count(),0);
    await fresh.getByRole('button',{name:'修改图片设置',exact:true}).click();
    assert.equal(await fresh.locator('[data-v*="|image_quality|"]').count(),0,'unsupported quality shown as adjustable');
    for(const width of [320,390]){
      await page.setViewportSize({width,height:780});
      const bounds=await fresh.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1);
      const button=fresh.getByRole('button',{name:'确认生成图片',exact:true});
      await button.scrollIntoViewIfNeeded();assert(await button.isVisible());
    }
    await fresh.getByRole('button',{name:'确认生成图片',exact:true}).click();
    await page.waitForFunction(()=>activeTab().generationSubmissions.size>0);
    assert.equal(confirmations.length,1,'new quote needs one explicit paid confirmation');
    assert.deepEqual(errors,[]);assert.equal(external,0);
    const selector='image_settings_original_request_and_requote';
    const execution_id=process.env.V6_BROWSER_EXECUTION_ID||'standalone-image-settings';
    const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id,operation,outcome:'passed',...data}));
    checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
    checkpoint('no_duplicate_side_effects',{submit_count:writes.length+confirmations.length,result_count:2});
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,request_id:writes[0].request_id,
      replay_count:1,draft_restore_checked:true,requote_before_confirm:true,actual_specs:true,mobile_checked:true});
    console.log(JSON.stringify({case:selector,execution_id,passed:true,fidelity:'browser_contract',reads,writes:3,
      model_calls:0,sql_calls:0,blocked_external_requests:external}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
