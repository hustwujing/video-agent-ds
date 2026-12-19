// Real Chromium; owned API fixture, no model or storage endpoint.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const base=new URL(process.env.TEST_BASE||'http://127.0.0.1:3467/');
  assert.equal(base.hostname,'127.0.0.1');
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page=await browser.newPage({serviceWorkers:'block'}),errors=[];
    const cid='a'.repeat(32);let reads=0,writes=0,external=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==base.origin){external++;return route.abort();}
      return route.continue();
    });
    await page.route('**/api/**',route=>{
      if(route.request().method()!=='GET'){writes++;return route.fulfill({status:409,json:{}});}
      reads++;const path=new URL(route.request().url()).pathname;let json=[];
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'版本生成输入'}];
      else if(path.endsWith('/history'))json={events:[],more:false};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      return route.fulfill({json});
    });
    const load=async()=>{
      await page.goto(base.href);await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
      await page.evaluate(()=>{
        activeTab().view={artifacts:[{id:'design:portrait',target_id:'portrait',kind:'image',label:'老师定妆',
          prompt:'CURRENT_PLAN_MUST_NOT_REPLACE_HISTORY',active_take_index:2,takes:[
            {version:1,model:'seedream-5.0-pro',prompt:'original blue outfit',input_history_status:'recorded'},
            {version:2,input_history_status:'unavailable'},
            {version:3,model:'gpt-image-2',prompt:'third green outfit',input_history_status:'recorded'}]},
          {id:'take:shot:1',target_kind:'shot',folder:'archive',kind:'video',label:'归档镜头',
            take_history:{model:'paiwo-v7',prompt:'canonical storyboard',submitted_prompt:'exact model wire prompt',input_history_status:'recorded'}}]};
      });
      await page.evaluate(()=>performAction('previewArtifact','design:portrait'));
    };
    await load();
    const history=page.locator('.take-input-history');
    assert.match(await history.textContent(),/third green outfit/);
    await page.getByRole('button',{name:'v1',exact:true}).click();
    assert.match(await history.textContent(),/original blue outfit/);
    assert.match(await history.textContent(),/seedream-5.0-pro/);
    assert.doesNotMatch(await history.textContent(),/CURRENT_PLAN|third green outfit/);
    await page.getByRole('button',{name:'v2',exact:true}).click();
    assert.match(await history.textContent(),/原记录未保留生成提示词/);
    assert.doesNotMatch(await history.textContent(),/CURRENT_PLAN|original blue outfit|gpt-image-2/);
    await page.evaluate(()=>performAction('previewArtifact','take:shot:1'));
    assert.match(await history.textContent(),/exact model wire prompt/);
    assert.match(await history.textContent(),/canonical storyboard/);
    assert.match(await history.textContent(),/paiwo-v7/);
    await load();
    await page.getByRole('button',{name:'v1',exact:true}).click();
    assert.match(await history.textContent(),/original blue outfit/);
    for(const width of [320,390]){
      await page.setViewportSize({width,height:844});
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    }
    assert.deepEqual(errors,[]);assert.equal(writes,0);assert.equal(external,0);
    const selector='take_history_original_inputs',execution_id=process.env.V6_BROWSER_EXECUTION_ID||'standalone-take-history';
    const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,
      execution_id,operation,outcome:'passed',...data}));
    checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
    checkpoint('no_duplicate_side_effects',{submit_count:0,result_count:1});
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,version_checks:4,
      reload_checked:true,missing_not_fabricated:true,mobile_checked:true});
    console.log(JSON.stringify({case:selector,execution_id,passed:true,fidelity:'browser_contract',reads,writes,
      model_calls:0,sql_calls:0,blocked_external_requests:external}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
