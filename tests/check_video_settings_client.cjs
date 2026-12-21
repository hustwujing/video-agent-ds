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
    const card={seq:1,kind:'approval.required',payload:{id:gate,run_id:run,phase:'batch',summary:'视频确认',
      quote:{domain:'video',phase:'batch',model:'paiwo-v7',aspect_ratio:'16:9',resolution:'720p',enable_audio:null,
        video_options:{duration_sec:[5,10,15,20],aspect_ratio:['1:1','9:16','16:9'],resolution:['480p','720p','1080p'],enable_audio:[true,false]},
        estimated_credits:20,items:[{id:'A',seconds:5,credits:10,enable_audio:true},{id:'B',seconds:10,credits:10,enable_audio:false}]}}};
    const history=[card];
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
            console.log(JSON.stringify({event:'browser.fixture.transport',case:'video_settings_original_request_and_requote',
              execution_id:process.env.V6_BROWSER_EXECUTION_ID,request_id:body.request_id,gate_id:gate,
              error_code:'fixture_settings_transport_aborted',error_phase:'browser_transport',side_effect_state:'none',
              reason:'controlled_settings_route_aborted_before_backend',injection_point:'original_video_settings_submit',submit_count:1}));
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
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'视频规格'}];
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
    assert.match(await locator().innerText(),/5 秒 · 有声/);
    assert.match(await locator().innerText(),/10 秒 · 无声/);
    const open=()=>locator().getByRole('button',{name:'修改视频设置',exact:true}).click();
    await open();
    assert.equal(await locator().getByText('各镜不同',{exact:true}).count(),2);
    const pick=(key,value)=>locator().locator('[data-a="gatePickVideoSetting"][data-v$="|'+key+'|'+value+'"]').click();
    await pick('duration_sec',15);
    await pick('aspect_ratio','9:16');
    await pick('resolution','1080p');
    await pick('enable_audio',false);
    await page.reload();await ready();
    await open();
    for(const width of [320,390]){
      await page.setViewportSize({width,height:780});
      const bounds=await locator().boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width+1);
      assert(await locator().getByRole('button',{name:'保存并重新报价',exact:true}).isVisible());
    }
    await page.evaluate(async id=>Promise.all([confirmGateWithSchemeA(id),confirmGateWithSchemeA(id)]),gate);
    assert.equal(writes.length,1);
    assert.deepEqual(writes[0].args,{run_id:run,approval_id:gate,updates:{duration_sec:15,aspect_ratio:'9:16',resolution:'1080p',enable_audio:false}});
    await page.reload();await ready();await open();
    assert.equal(await locator().locator('[data-a="gatePickVideoSetting"]:enabled').count(),0);
    abort=false;
    await locator().getByRole('button',{name:'重试原规格修改',exact:true}).click();
    await page.waitForFunction(id=>S.gateDrafts.get(id)?.mediaSettings?.completed,gate);
    assert.equal(writes.length,2);assert.deepEqual(writes[1],writes[0]);
    assert.equal(confirmations.length,0);
    assert.deepEqual(errors,[]);assert.equal(external,0);
    const selector='video_settings_original_request_and_requote';
    const execution_id=process.env.V6_BROWSER_EXECUTION_ID||'standalone-video-settings';
    const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id,operation,outcome:'passed',...data}));
    checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
    checkpoint('no_duplicate_side_effects',{submit_count:writes.length+confirmations.length,result_count:1});
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,request_id:writes[0].request_id,
      replay_count:1,draft_restore_checked:true,no_paid_confirmation:true,mixed_values_checked:true,mobile_checked:true});
    console.log(JSON.stringify({case:selector,execution_id,passed:true,fidelity:'browser_contract',reads,writes:2,
      model_calls:0,sql_calls:0,blocked_external_requests:external}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
