// Real browser UI/transport tests with deterministic HTTP fixtures; no paid calls.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page = await browser.newPage(); const errors = []; page.on('pageerror', error => errors.push(error.message));
    const cid='a'.repeat(32), gate='b'.repeat(32), requests=[],pageRequests=[]; let fail=true, imageRequests=0, snapshot=null, activityRequests=0,scriptPages=[];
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
      else if(url.pathname.includes('/script-pages/')) {
        const index=Number(url.pathname.split('/').at(-1));pageRequests.push(index);json=scriptPages[index];
      }
      else if(url.pathname.endsWith('/responses')) {
        requests.push(route.request().postDataJSON());
        if(fail) return route.abort('failed');
        const body=requests.at(-1);
        return route.fulfill({status:202,json:{id:url.pathname.split('/').at(-2),revision:body.revision+Number(body.action==='refresh'),status:body.action==='refresh'?'refreshing':body.action==='decline'?'declined':'answered',turn_id:'c'.repeat(32),
          response:{action:body.action,refresh_prompt:body.refresh_prompt,selected_ids:body.selected_ids,text:body.text,attachments:[]}}});
      } else if(url.pathname.endsWith('/assets')) {
        const id='d'.repeat(32);
        assert.equal(route.request().method(),'POST');
        assert.equal(url.searchParams.get('name'),'configuration.bin');
        assert(route.request().postDataBuffer().equals(Buffer.from([0,255,1])));
        return route.fulfill({status:201,json:{id,name:id+'-configuration.bin'}});
      }
      await route.fulfill({json});
    });
    await page.route('**/fixture.png', route => { imageRequests++;return route.fulfill({contentType:'image/png',body:png}); });
    await page.goto(process.env.TEST_BASE || 'http://127.0.0.1:3460/');
    await page.waitForFunction(() => typeof activeTab === 'function' && activeTab()?.lastSyncedAt);
    await page.evaluate(card => { applyStudioEvent(activeTab(), {seq:1,kind:'interaction.required',payload:card}); }, card);
    assert(await page.getByRole('button',{name:'跳过参考图',exact:true}).isVisible());
    for (const [gate_type, media_modality, label] of [
      ['reference_select','video','参考视频'], ['reference_select','image','参考图'],
      ['catalog_assets','image','角色选择'], ['style_select','image','风格选择']]) {
      const history = await page.evaluate(c => renderInteractionCard(activeTab(),c,true),
        {...card, gate_type, media_modality, status:'declined', response:{action:'decline'}});
      assert(history.includes('已跳过'+label));
      assert(!history.includes('interactionConfirm'));
    }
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
    const timedOut=await page.evaluate(async()=>{
      const original=window.fetch;
      window.fetch=async()=>{throw new DOMException('PRIVATE','TimeoutError')};
      try {
        const tab=activeTab();
        await sendInteraction(tab,tab.interactions.values().next().value);
        return JSON.parse(localStorage.getItem('xiaobai:interaction:'+tab.id)).pending;
      } finally {window.fetch=original;}
    });
    assert.deepEqual(timedOut,requests[0]);
    assert.match(await page.locator('.interaction-error').innerText(),/超时.*未确认.*保留/);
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
    await page.locator('[data-script-field="highlight"]').fill('重逢带来反转');
    await page.locator('[data-script-field="dialogue"]').fill('角色甲：好久不见');
    await page.evaluate(()=>{window.scriptInput=document.querySelector('[data-script-field="dialogue"]');renderChatStream();});
    assert(await page.evaluate(()=>scriptInput===document.activeElement),'script editor lost focus on rerender');
    assert(await page.getByRole('button',{name:'确认这版内容'}).isDisabled(),'editing must not accidentally confirm old text');
    await page.getByRole('button',{name:'保存修改，重新确认'}).click();
    await page.waitForFunction(()=>activeTab().interactions.values().next().value.status==='answered');
    assert.equal(requests.at(-1).action,'edit');
    assert.deepEqual(requests.at(-1).script_edits,{title:'小店重逢',highlights:['重逢带来反转'],shots_outline:[{shot_id:'s1',dialogue:'角色甲：好久不见'}]});
    await page.evaluate(()=>{const tab=activeTab(),previous=tab.interactions.values().next().value;
      applyStudioEvent(tab,{seq:23,kind:'interaction.required',payload:{...previous,id:'e'.repeat(32),status:'pending',response:null,
        script_doc:{...previous.script_doc,title:'小店重逢'}}});});
    await page.getByRole('button',{name:'确认这版内容'}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('e'.repeat(32)).status==='answered');
    assert.equal(requests.at(-1).action,'confirm');assert.deepEqual(requests.at(-1).selected_ids,[]);
    const writerCard={...card,id:'f'.repeat(32),revision:1,status:'pending',response:null,
      gate_type:'script_confirm',media_modality:'script',selection_mode:'confirm',options:[],allow_refresh:false,
      script_task_id:'1'.repeat(32),script_version:2,script_revision:3,script_hash:'2'.repeat(64),
      script_doc:{title:'编剧原稿',concept_direction:'道别',highlights:['人物关系'],video_specs:{enable_audio:true}},
      script_artifact:{characters_bible:[{slot_id:'A',name:'小安',persona:'谨慎',role:'主角',key_props:['雨伞']},{slot_id:'B',name:'小白'}],
        scenes:[{scene_id:'s1',title:'出门',action_beat:'小安合上门。',present_slots:['A'],
          dialogue_lines:[{line_id:'l1',slot_id:'A',text:'明天见。',delivery:'spoken',emotion:'不舍',subtext:'等你回来'},
            {line_id:'l2',slot_id:'A',text:'再见。',delivery:'spoken'}]}]}};
    snapshot=writerCard;
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:24,kind:'interaction.required',payload:card}),writerCard);
    await page.getByRole('heading',{name:'编剧原稿',exact:true}).waitFor();
    await page.getByRole('button',{name:'用当前编剧提示词改稿',exact:true}).waitFor();
    assert.equal(await page.getByText('不舍 · 等你回来',{exact:false}).count(),1);
    await page.getByRole('button',{name:'修改剧本',exact:true}).click();
    const replacement='<img src=x onerror=alert(1)>再见。';
    await page.locator('textarea[data-line-id="l1"]').fill(replacement);
    assert(await page.getByRole('button',{name:'确认这版内容'}).isDisabled());
    await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    assert.equal(await page.locator('textarea[data-line-id="l1"]').inputValue(),replacement,'writer draft lost on reload');
    assert.equal(await page.locator('.interaction-script-editor img').count(),0);
    await page.locator('[data-line-id="l1"][data-writer-field="slot_id"]').selectOption('B');
    await page.locator('[data-line-id="l1"][data-writer-field="delivery"]').selectOption('inner_monologue');
    await page.locator('[data-writer-field="title"]').fill('新标题');
    await page.locator('[data-writer-field="concept_direction"]').fill('新方向');
    await page.locator('[data-writer-field="highlights"]').fill('新亮点');
    await page.locator('[data-a="interactionDeleteLine"][data-v$="|l2"]').click();
    await page.getByRole('button',{name:'添加台词',exact:true}).click();
    const inserted=page.locator('textarea[data-writer-field="text"]').last();
    const newLineId=await inserted.getAttribute('data-line-id');
    await inserted.fill('等等我。');
    await page.locator('[data-line-id="'+newLineId+'"][data-writer-field="delivery"]').selectOption('voiceover');
    await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    assert.equal(await page.locator('textarea[data-line-id="'+newLineId+'"]').inputValue(),'等等我。');
    assert.equal(await page.locator('textarea[data-line-id="l2"]').count(),0);
    assert.equal(await page.locator('[data-line-id="l1"][data-writer-field="slot_id"]').inputValue(),'B');
    assert.equal(await page.locator('[data-writer-field="title"]').inputValue(),'新标题');
    await page.getByRole('button',{name:'保存修改，重新确认'}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('f'.repeat(32)).status==='answered');
    assert.equal(requests.at(-1).action,'edit');
    assert.deepEqual(requests.at(-1).script_edits,{title:'新标题',concept_direction:'新方向',highlights:['新亮点'],dialogue_ops:[
      {op:'update',line_id:'l1',text:replacement,slot_id:'B',delivery:'inner_monologue'},
      {op:'delete',line_id:'l2'},
      {op:'insert',scene_id:'s1',line_id:newLineId,slot_id:'A',delivery:'voiceover',text:'等等我。'}]});
    const paged={...writerCard,id:'3'.repeat(32),title:'长稿确认',script_pages:{count:2},script_artifact:undefined,script_doc:{title:'长稿'}};
    scriptPages=[{index:0,count:2,catalog:{script_doc:{title:'长稿原名',concept_direction:'跨页核对'},enable_audio:true,line_count:2,
      characters:[{slot_id:'A',name:'小安'},{slot_id:'B',name:'小白'}],scenes:[{scene_id:'s1',title:'第一场',present_slot:'A'}]},
      rows:[{path:['script_doc','highlights',0],value:'原亮点'},
        {path:['scenes',0,'dialogue_lines',0,'text'],value:'第一页台词。',line_id:'p1',line:{slot_id:'A',delivery:'spoken'}}]},
      {index:1,count:2,rows:[{path:['scenes',0,'dialogue_lines',1,'text'],value:'第二页台词。',line_id:'p2',line:{slot_id:'A',delivery:'spoken'}}]}];
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:30,kind:'interaction.required',payload:card}),paged);
    const pagedBox=page.locator('[data-interaction-id="'+paged.id+'"]');
    assert.deepEqual(pageRequests,[],'page read must be user initiated');
    await pagedBox.getByRole('button',{name:'打开完整剧本',exact:true}).click();
    await pagedBox.getByRole('button',{name:'修改剧本',exact:true}).click();
    await pagedBox.locator('textarea[data-line-id="p1"]').fill('第一页已修改。');
    await pagedBox.locator('[data-line-id="p1"][data-writer-field="slot_id"]').selectOption('B');
    await pagedBox.locator('[data-writer-field="highlight_patch"]').fill('完整的新亮点');
    await pagedBox.getByRole('button',{name:'添加台词',exact:true}).click();
    const pagedNew=pagedBox.locator('textarea[data-writer-field="text"]').last();
    const pagedNewId=await pagedNew.getAttribute('data-line-id');await pagedNew.fill('新加的话。');
    await pagedBox.getByRole('button',{name:'下一页',exact:true}).click();
    await pagedBox.locator('textarea[data-line-id="p2"]').waitFor();
    assert.equal(await pagedBox.locator('textarea[data-line-id="p1"]').count(),0,'previous page DOM retained');
    await pagedBox.locator('[data-a="interactionDeleteLine"][data-v$="|p2"]').click();
    await pagedBox.getByRole('button',{name:'上一页',exact:true}).click();
    await pagedBox.locator('textarea[data-line-id="p1"]').waitFor();
    assert.equal(await pagedBox.locator('textarea[data-line-id="p1"]').inputValue(),'第一页已修改。');
    assert.equal(await pagedBox.locator('textarea[data-line-id="'+pagedNewId+'"]').inputValue(),'新加的话。');
    assert.equal(await pagedBox.locator('[data-writer-field="highlight_patch"]').inputValue(),'完整的新亮点');
    assert.deepEqual(pageRequests,[0,1,0]);
    await page.evaluate(()=>{for(let i=0;i<8;i++)renderChatStream();});
    assert.deepEqual(pageRequests,[0,1,0],'ordinary render fetched pages');
    await page.setViewportSize({width:320,height:720});
    assert(await pagedBox.evaluate(node=>node.scrollWidth<=node.clientWidth+1),'paged editor overflow at 320px');
    await page.setViewportSize({width:1280,height:720});
    fail=true;await pagedBox.getByRole('button',{name:'保存修改，重新确认'}).click();
    await pagedBox.getByRole('button',{name:'核对并继续提交上次选择',exact:true}).waitFor();
    const unknown=structuredClone(requests.at(-1));fail=false;
    await pagedBox.getByRole('button',{name:'核对并继续提交上次选择',exact:true}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('3'.repeat(32)).status==='answered');
    assert.deepEqual(requests.at(-1),unknown,'paged edit changed unknown request');
    assert.deepEqual(unknown.script_edits.highlight_edits,[{index:0,text:'完整的新亮点'}]);
    assert.deepEqual(unknown.script_edits.dialogue_ops,[
      {op:'update',line_id:'p1',text:'第一页已修改。',slot_id:'B'},
      {op:'insert',scene_id:'s1',line_id:pagedNewId,slot_id:'A',delivery:'spoken',text:'新加的话。'},
      {op:'delete',line_id:'p2'}]);
    assert.equal(await page.evaluate(()=>activeTab().interactions.get('3'.repeat(32)).script_artifact),undefined,'local page leaked into card history');
    assert.equal(await page.getByRole('button',{name:'跳过验图，继续',exact:true}).count(),0);
    const review={...card,id:'1'.repeat(32),title:'设计图审看',gate_type:'design_review',selection_mode:'multi',
      allow_upload:false,allow_refresh:false,allow_custom:false,run_id:'review_run'};
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:2000,kind:'interaction.required',payload:card}),review);
    await page.getByRole('button',{name:'跳过验图，继续',exact:true}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('1'.repeat(32)).status==='answered');
    assert.equal(requests.at(-1).action,'skip_review');
    assert.deepEqual(requests.at(-1).selected_ids,[]);
    assert(await page.getByText('已按你的选择跳过本批设计图验图；视频生成仍需单独确认。',{exact:true}).isVisible());
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:2001,kind:'interaction.required',payload:card}),
      {...review,id:'2'.repeat(32)});
    await page.getByRole('button',{name:'暂不确认',exact:true}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('2'.repeat(32)).status==='declined');
    assert.equal(requests.at(-1).action,'decline');
    const sent=requests.length;
    await page.evaluate(card=>{
      applyStudioEvent(activeTab(),{seq:2002,kind:'interaction.required',payload:card});
      applyStudioEvent(activeTab(),{seq:2003,kind:'interaction.updated',payload:{id:card.id,revision:card.revision,
        status:'answered',response:{action:'text_confirm',selected_ids:['a'],input_id:'4'.repeat(32)}}});
    }, {...review,id:'3'.repeat(32)});
    assert(await page.getByText('已根据你的回复处理所选设计图；视频生成仍需单独确认。',{exact:true}).isVisible());
    assert.equal(await page.getByRole('button',{name:'跳过验图，继续',exact:true}).count(),0);
    assert.equal(requests.length,sent,'receiving text confirmation sent another response');
    for (const [key,width] of [['5',320],['6',1280]]) {
      await page.setViewportSize({width,height:800});
      const id=key.repeat(32);
      const single={...review,id,options:[{...review.options[0],id:'lead',label:'主角造型'}]};
      await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:2010+Number(card.id[0]),kind:'interaction.required',payload:card}),single);
      const panel=page.locator('[data-interaction-id="'+id+'"]');
      const pick=panel.locator('.interaction-pick');
      const before=requests.length;
      await panel.locator('img').click();
      assert.equal(await pick.getAttribute('aria-pressed'),'true','image click did not select');
      await pick.click();
      assert.equal(await pick.getAttribute('aria-pressed'),'false');
      assert.equal(requests.length,before,'selecting or deselecting sent a response');
      await panel.getByRole('button',{name:'确认这张图',exact:true}).click();
      await page.waitForFunction(id=>activeTab().interactions.get(id).status==='answered',id);
      assert.equal(requests.length,before+1);
      assert.equal(requests.at(-1).action,'select');
      assert.deepEqual(requests.at(-1).selected_ids,['lead']);
    }
    assert.deepEqual(errors,[]);
    const questions = ['7'.repeat(32),'8'.repeat(32)].map((id,i,member_ids)=>({
      ...card,id,member_ids,question_group:'9'.repeat(32),title:'并行问题'+i,
      media_modality:'text',options:[{id:'one',label:'选项'}]}));
    const showQuestions = cards => cards.forEach((item,i) =>
      applyStudioEvent(activeTab(),{seq:3000+i,kind:'interaction.required',payload:item}));
    await page.evaluate(showQuestions,questions);
    const strip = page.locator(".interaction-strip");
    await strip.press("ArrowRight");
    assert(await strip.evaluate(node => node.scrollLeft > 0));
    await strip.press("Home");
    assert.equal(await strip.evaluate(node => node.scrollLeft),0);
    for (const [i,item] of questions.entries()) {
      await page.locator('[data-interaction-text="'+item.id+'"]').fill('草稿'+i);
    }
    await page.reload(); await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    await page.evaluate(showQuestions,questions);
    await page.evaluate(showQuestions,questions);
    for (const [i,item] of questions.entries()) {
      const node = page.locator('[data-interaction-id="'+item.id+'"]');
      assert.equal(await node.count(),1);
      assert((await node.innerText()).includes('问题 '+(i+1)+' / 2'));
      assert.equal(await node.locator('[data-interaction-text]').inputValue(),'草稿'+i);
    }
    const rewrite = {...writerCard,id:'9'.repeat(32)};
    await page.evaluate(card=>applyStudioEvent(activeTab(),{seq:1001,kind:'interaction.required',payload:card}),rewrite);
    const editor=page.locator('[data-interaction-id="'+rewrite.id+'"]');
    await editor.locator('[data-interaction-text]').fill('按当前偏好调整结尾');
    await editor.getByRole('button',{name:'用当前编剧提示词改稿'}).click();
    await page.waitForFunction(()=>activeTab().interactions.get('9'.repeat(32))?.status==='answered');
    assert.equal(requests.at(-1).refresh_prompt,true);
    assert.equal(requests.at(-1).action,'custom');
    console.log('PASS: media/focus preserved, unknown requests replayed, structural writer edits persist across reload, bounded pages preserve edits and original receipt at 320px, no page prefetch, local pages excluded from history, design-review skip differs from decline');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
