// Real browser UI/transport tests with deterministic HTTP fixtures; no paid calls.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page = await browser.newPage(); const errors = []; page.on('pageerror', error => errors.push(error.message));
    const cid='a'.repeat(32), gate='b'.repeat(32), requests=[]; let fail=true, imageRequests=0, snapshot=null, activityRequests=0;
    const card={id:gate,revision:1,status:'pending',title:'选择参考',description:'选一个你喜欢的方向',schema:'ask_user/v1',
      gate_type:'reference_select',media_modality:'image',selection_mode:'single',allow_custom:true,allow_upload:true,allow_refresh:true,
      options:[{id:'one',label:'图一',media:[{kind:'image',url:'./fixture.png'}]}, {id:'two',label:'图二',media:[]}]};
    await page.route('**/api/**',async route => {
      const url = new URL(route.request().url()); let json={};
      if(url.pathname.endsWith('/limits')) json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,request_timeout_ms:10000},sandbox_harnesses:[]};
      else if(url.pathname.endsWith('/conversations')) json=[{id:cid,title:'V4 卡片'}];
      else if(url.pathname.endsWith('/history')) json={events:[],more:false,cursor:0,
        ...(snapshot && url.searchParams.has('tail') ? {state:{turns:[],jobs:[],approvals:[],interactions:[snapshot]}} : {})};
      else if(url.pathname.endsWith('/activity')) { activityRequests++; json={running:false,queued:false,cursor:0}; }
      else if(url.pathname.endsWith('/responses')) {
        requests.push(route.request().postDataJSON());
        if(fail) return route.abort('failed');
        const body=requests.at(-1);
        return route.fulfill({status:202,json:{id:url.pathname.split('/').at(-2),revision:body.revision,status:body.action==='refresh'?'refreshing':'answered',turn_id:'c'.repeat(32),
          response:{action:body.action,selected_ids:body.selected_ids,text:body.text,attachments:[]}}});
      } else if(url.pathname.endsWith('/assets')) return route.fulfill({json:{id:'d'.repeat(32),name:url.searchParams.get('name'),media_type:'application/octet-stream'}});
      await route.fulfill({json});
    });
    await page.route('**/fixture.png', route => { imageRequests++;return route.fulfill({contentType:'image/png',body:png}); });
    await page.goto(process.env.TEST_BASE || 'http://127.0.0.1:3460/');
    await page.waitForFunction(() => typeof activeTab === 'function' && activeTab()?.lastSyncedAt);
    await page.evaluate(card => { applyStudioEvent(activeTab(), {seq:1,kind:'interaction.required',payload:card}); }, card);
    await page.locator('[data-interaction-media]').waitFor();
    await page.waitForFunction(() => document.querySelector('[data-interaction-media]')?.naturalWidth>0);
    await page.locator('[data-interaction-text]').fill('我的想法 <script>alert(1)</script>');
    await page.evaluate(() => { window.originalPreview=document.querySelector('[data-interaction-media]');window.originalInput=document.querySelector('[data-interaction-text]');for(let i=0;i<10;i++)renderChatStream(); });
    assert(await page.evaluate(() => originalPreview.isConnected && originalInput===document.activeElement));
    assert.equal(imageRequests,1,'unchanged render reloaded the image');
    assert.equal(await page.locator('[data-interaction-text]').inputValue(),'我的想法 <script>alert(1)</script>');
    await page.locator('[data-a="interactionPick"]').first().click();
    await page.locator('[data-a="interactionConfirm"]').click();
    await page.locator('[data-a="interactionRetry"]').waitFor();
    assert.equal(requests.length,1);
    assert.match(requests[0].request_id,/^[a-f0-9]{32}$/);
    assert(await page.evaluate(cid => !!JSON.parse(localStorage.getItem('xiaobai:interaction:'+cid)).pending,cid));
    // Reload while delivery is unknown: preserve draft and exact request ID.
    await page.reload(); await page.waitForFunction(() => activeTab()?.lastSyncedAt);
    await page.evaluate(card => applyStudioEvent(activeTab(),{seq:1,kind:'interaction.required',payload:card}),card);
    assert.equal(await page.locator('[data-interaction-text]').inputValue(),'我的想法 <script>alert(1)</script>');
    await page.waitForTimeout(300);
    const activityBefore=activityRequests;
    fail=false;
    await page.locator('[data-a="interactionRetry"]').click();
    await page.waitForFunction(() => activeTab().interactions.values().next().value.status==='answered');
    assert.deepEqual(requests[0],requests[1],'network retry changed the immutable request');
    assert.equal(await page.evaluate(cid=>localStorage.getItem('xiaobai:interaction:'+cid),cid),null);
    await page.waitForTimeout(300);
    assert.equal(activityRequests-activityBefore,1,'accepted card must wake the shared observer exactly once');
    // Old event cannot restore the previous revision or terminal state.
    await page.evaluate(card => {
      applyStudioEvent(activeTab(),{seq:20,kind:'interaction.required',payload:{...card,revision:2}});
      applyStudioEvent(activeTab(),{seq:19,kind:'interaction.updated',payload:{id:card.id,revision:1,status:'answered'}});
    },card);
    assert.equal(await page.evaluate(gate=>activeTab().interactions.get(gate).revision,gate),2);
    await page.locator('[data-a="interactionRefreshOne"]').first().click();
    await page.waitForFunction(()=>activeTab().interactions.values().next().value.status==='refreshing');
    assert.deepEqual(requests.at(-1).selected_ids,['one']);
    assert.equal(requests.at(-1).action,'refresh');
    // Arbitrary attachment types remain usable in a custom response.
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:21,kind:'interaction.required',payload:{...card,revision:3}}),card);
    await page.locator('[data-interaction-upload]').setInputFiles({name:'configuration.bin',mimeType:'application/octet-stream',buffer:Buffer.from([0,255,1])});
    await page.waitForFunction(()=>[...activeTab().interactionDrafts.values()][0].assets.length===1&&!([...activeTab().interactionDrafts.values()][0].uploading));
    // Browser storage cleanup failing after 202 must not report send failure.
    await page.evaluate(()=>{window.savedRemove=Storage.prototype.removeItem;Storage.prototype.removeItem=function(key){if(key.startsWith('xiaobai:interaction:'))throw new Error('injected storage failure');return savedRemove.call(this,key);};});
    await page.locator('[data-a="interactionCustom"]').click();
    await page.getByText('选择已受理，但本地草稿清理失败；无需重复提交').waitFor();
    assert.deepEqual(requests.at(-1).asset_ids,['d'.repeat(32)]);
    assert.equal(await page.locator('[data-a="interactionRetry"]').count(),0);
    await page.evaluate(()=>{Storage.prototype.removeItem=savedRemove;});
    snapshot={...card,revision:4};
    await page.reload(); await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    await page.locator('[data-interaction-id]').waitFor();
    assert.equal(await page.evaluate(gate=>activeTab().interactions.get(gate).revision,gate),4,'tail snapshot lost a card outside event window');
    // The failed local cleanup left an old unknown-delivery request. Resolve
    // its original 202 receipt without overwriting the newer card revision.
    await page.locator('[data-a="interactionRetry"]').click();
    await page.waitForFunction(()=>![...activeTab().interactionDrafts.values()][0].pending);
    assert.equal(await page.evaluate(gate=>activeTab().interactions.get(gate).revision,gate),4);
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:22,kind:'interaction.required',payload:{...card,revision:5,
      gate_type:'script_confirm',media_modality:'script',selection_mode:'confirm',options:[],allow_refresh:false,
      script_doc:{title:'小店的相遇',concept_direction:'短片方向',video_specs:{aspect_ratio:'16:9',duration_sec:5},
        shots_outline:[{shot_id:'s1',index:1,title:'相遇',duration_sec:5,action:'转身',dialogue:'你好'}]}}}),card);
    await page.getByRole('heading',{name:'小店的相遇'}).waitFor();
    await page.getByRole('button',{name:'修改剧本',exact:true}).click();
    await page.locator('[data-script-field="title"]').fill('小店重逢');
    await page.locator('[data-script-field="dialogue"]').fill('角色甲：好久不见');
    await page.evaluate(()=>{window.scriptInput=document.querySelector('[data-script-field="dialogue"]');renderChatStream();});
    assert(await page.evaluate(()=>scriptInput===document.activeElement),'script editor lost focus on rerender');
    assert(await page.getByRole('button',{name:'确认这版内容'}).isDisabled(),'editing must not accidentally confirm old text');
    await page.getByRole('button',{name:'保存修改，重新确认'}).click();
    await page.waitForFunction(()=>activeTab().interactions.values().next().value.status==='answered');
    assert.equal(requests.at(-1).action,'edit');
    assert.deepEqual(requests.at(-1).script_edits,{title:'小店重逢',shots_outline:[{shot_id:'s1',dialogue:'角色甲：好久不见'}]});
    await page.evaluate(()=>{const tab=activeTab(),previous=tab.interactions.values().next().value;
      applyStudioEvent(tab,{seq:23,kind:'interaction.required',payload:{...previous,id:'e'.repeat(32),status:'pending',response:null,
        script_doc:{...previous.script_doc,title:'小店重逢'}}});});
    await page.getByRole('button',{name:'确认这版内容'}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('e'.repeat(32)).status==='answered');
    assert.equal(requests.at(-1).action,'confirm');assert.deepEqual(requests.at(-1).selected_ids,[]);
    assert.deepEqual(errors,[]);
    console.log('PASS: media/focus preserved, reload reuses unknown request, stale events fenced, single refresh, arbitrary upload, 202 survives storage failure, tail restores card, script confirmation');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
