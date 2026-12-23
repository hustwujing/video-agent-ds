// Real Chromium on runner-owned loopback. Only the API responses and
// interaction events are controlled. No SQL, model or external requests.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const selector = 'interaction_group_independent_choices';
const checkpoint = (operation, data) => console.log(JSON.stringify({
  event:'browser.contract.assertion', case:selector, execution_id:process.env.V6_BROWSER_EXECUTION_ID,
  operation, outcome:'passed', ...data,
}));

(async()=>{
  const base = process.env.TEST_BASE;
  assert(base && new URL(base).hostname === '127.0.0.1', 'runner loopback TEST_BASE required');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
  try {
    const page = await browser.newPage({serviceWorkers:'block',viewport:{width:320,height:820}});
    page.setDefaultTimeout(8000);
    const cid='a'.repeat(32), group='b'.repeat(32), ids=['1','2','3','4'].map(n=>n.repeat(32));
    const card = (id,index) => ({id, revision:1, status:'pending', schema:'ask_user/v1',
      title:'要采用哪种'+['构图','色彩','节奏','光线','视角'][index]+'？',
      gate_type:'clarify_choice', media_modality:'text', selection_mode:'single',
      allow_custom:true, allow_upload:false, allow_refresh:false,
      options:[{id:'x',label:'方案甲',media:[]},{id:'y',label:'方案乙',media:[]}], response:null});
    const old=card('5'.repeat(32),4), cards=ids.map(card);
    const writes=[], errors=[];
    let reads=0, external=0, sequence=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url()), path=url.pathname;
      if(url.origin!==new URL(base).origin){external++;return route.abort();}
      if(!path.startsWith('/api/')) return route.continue();
      if(req.method()==='GET') {
        reads++;
        let json={};
        if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
        else if(path.endsWith('/conversations'))json=[{id:cid,title:'独立问题'}];
        else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:sequence};
        else if(path.endsWith('/history')){
          json={cursor:sequence,more:false,events:[]};
          if(url.searchParams.has('tail')){
            // The pending cards are outside the event window. Rebuild them
            // from the active list only. Closed cards use hydrated history.
            if(sequence)json.events=[old,...cards].filter(c=>c.status!=='pending').map((c,i)=>({
              seq:i+1,kind:'interaction.updated',payload:{id:c.id,revision:c.revision,status:c.status,_interaction:c}}));
            json.state={turns:[],jobs:[],approvals:[],interactions:sequence?cards.filter(c=>c.status==='pending'):[]};
          }
        }
        return route.fulfill({json});
      }
      const id=path.split('/').at(-2), body=req.postDataJSON();
      writes.push({path,body});
      const index=ids.indexOf(id), target=cards[index];
      if(req.method()!=='POST'||path!=='/api/conversations/'+cid+'/interactions/'+id+'/responses'||
          target?.status!=='pending'||target.revision!==body.revision||body.action!=='select'||
          JSON.stringify(body.selected_ids)!==JSON.stringify([index%2?'y':'x'])) {
        return route.fulfill({status:409,json:{detail:'卡片身份或选择不匹配'}});
      }
      target.status='answered';
      target.response={action:'select',selected_ids:body.selected_ids,text:'',attachments:[]};
      return route.fulfill({status:202,json:{id,revision:target.revision,status:target.status,
        turn_id:String(index+6).repeat(32),response:target.response}});
    });
    const ready=()=>page.waitForFunction(()=>activeTab()?.lastSyncedAt&&!activeTab().liveHistorySync);
    const emit=async(kind,payload)=>page.evaluate(event=>{
      const tab=activeTab();tab.cursor=event.seq;applyStudioEvent(tab,event);
    },{kind,seq:++sequence,payload});
    const panel=id=>page.locator('[data-interaction-id="'+id+'"]');
    const nav=id=>page.locator('[data-a="interactionJump"][data-v="'+id+'"]');
    const pick=(i)=>panel(ids[i]).locator('.interaction-pick').nth(i%2);
    const jump=async i=>{
      await nav(ids[i]).click();
      await page.waitForFunction(id=>{
        const card=document.getElementById('entry-interaction-'+id);
        const bounds=card.getBoundingClientRect(), strip=card.parentElement.getBoundingClientRect();
        return bounds.left>=strip.left-1 && bounds.right<=strip.right+1;
      },ids[i]);
    };
    await page.goto(base);await ready();
    await emit('interaction.required',old);
    old.status='superseded';
    await emit('interaction.updated',{id:old.id,status:old.status,revision:1});
    const closed=async()=>{
      const node=panel(old.id);
      assert.match(await node.innerText(),/已替换.*不能再选择/);
      assert.equal(await node.locator('.interaction-closed').textContent(),
        '这张卡已被新问题替换，仅供查看。如需重新选择，请在对话中让助手重发问题。');
      assert(await node.locator('.interaction-pick').first().isDisabled());
      assert.equal(await node.locator('[data-a="interactionConfirm"],[data-a="interactionRetry"]').count(),0);
    };
    await closed();
    await emit('interaction.required',cards[0]);
    await pick(0).click();
    await panel(ids[0]).locator('textarea').fill('第一题的草稿');
    await page.evaluate(()=>{window.originalQuestion=document.activeElement;});
    for(let n=2;n<=4;n++){
      const member_ids=ids.slice(0,n);
      for(let i=0;i<n;i++){
        const c=cards[i];
        Object.assign(c,{member_ids,question_group:group});
        if(i===n-1)await emit('interaction.required',c);
        else await emit('interaction.updated',{id:c.id,revision:c.revision,status:c.status,
          question_group:group,member_ids});
      }
    }
    const firstFocus=await page.evaluate(()=>originalQuestion.tagName==='TEXTAREA'&&originalQuestion===document.activeElement);
    assert(firstFocus,'adding a question detached the original input');
    assert.equal(await page.locator('.interaction-strip .interaction-card').count(),4);
    assert.equal(await page.locator('.interaction-jumps button').count(),4);
    for(let i=1;i<4;i++) {
      await jump(i);
      await pick(i).click();
      await panel(ids[i]).locator('textarea').fill('问题草稿'+i);
    }
    assert.equal(writes.length,0);
    await page.reload();await ready();await closed();
    for(let i=0;i<4;i++){
      assert.equal(await panel(ids[i]).locator('textarea').inputValue(),i?'问题草稿'+i:'第一题的草稿');
      assert.equal(await pick(i).getAttribute('aria-pressed'),'true');
      assert.match(await nav(ids[i]).innerText(),/待答/);
    }
    const restored=await page.locator('.interaction-card .selected').count();
    assert.equal(restored,4);
    const strip=page.locator('.interaction-strip');
    await strip.press('End');assert(await strip.evaluate(node=>node.scrollLeft>0));
    await strip.press('Home');assert.equal(await strip.evaluate(node=>node.scrollLeft),0);
    assert.equal(writes.length,0);
    for(const i of [3,1,0,2]){
      if(i===0)await page.setViewportSize({width:1280,height:820});
      await jump(i);
      await panel(ids[i]).locator('[data-a="interactionConfirm"]').click();
      await page.waitForFunction(id=>activeTab().interactions.get(id).status==='answered',ids[i]);
      assert.match(await nav(ids[i]).innerText(),/已答/);
      assert.equal(await panel(ids[i]).locator('[data-a="interactionConfirm"]').count(),0);
      assert(await pick(i).isDisabled());
      assert.equal(await page.locator('.interaction-jumps [data-question-state="pending"]').count(),4-writes.length);
    }
    await page.reload();await ready();await closed();
    assert.equal(await page.locator('.interaction-card [data-a="interactionConfirm"]').count(),0);
    for(let i=0;i<4;i++){
      assert.equal(await pick(i).getAttribute('aria-pressed'),'true');
      assert(await pick(i).isDisabled());
    }
    const paths=writes.map(w=>w.path), requests=writes.map(w=>w.body.request_id);
    assert.deepEqual(paths,[3,1,0,2].map(i=>'/api/conversations/'+cid+'/interactions/'+ids[i]+'/responses'));
    for(const id of requests)assert.match(id,/^[a-f0-9]{32}$/);
    const accepted=cards.filter(c=>c.status==='answered').length;
    assert.equal(accepted,4);assert.equal(new Set(requests).size,4);
    assert.deepEqual(errors,[]);assert.equal(external,0);assert(reads>0&&reads<60);
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,response_paths:paths,
      distinct_requests:new Set(requests).size,restored_count:restored,first_focus_preserved:firstFocus,
      superseded_readonly:await panel(old.id).locator('.interaction-pick').first().isDisabled()});
    checkpoint('no_duplicate_side_effects',{submit_count:writes.length,result_count:accepted});
    checkpoint('dedicated_tools_first',{submit_count:external,result_count:reads});
    console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,
      blocked_external_requests:external,writes:writes.length,reads}));
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
