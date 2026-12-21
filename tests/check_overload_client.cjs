const contract=require('./browser_contract_trace.cjs').frontend(__filename,['conversations'],['DELETE conversation','DELETE other']);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=contract.page(await browser.newPage());let failed=false;
  await page.route('**/api/**',route=>{
   const path=new URL(route.request().url()).pathname;
   if(failed && (path.endsWith('/conversations')||path.endsWith('/view')))
    return route.fulfill({status:503,json:{detail:'服务繁忙，请稍后重试'}});
   if(route.request().method()==='DELETE')return route.fulfill({json:{id:path.split('/').at(-1),status:'deleting'}});
   let json=[];
   if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]};
   else if(path.endsWith('/conversations'))json=[{id:'conversation',title:'overload UI'}];
   else if(path.endsWith('/history'))json={events:[],more:false};
   else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
   else if(path.endsWith('/view'))json={run_id:'fixture',overview:{title:'保留方案'}};
   return route.fulfill({json});
  });
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/');
  await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  await page.evaluate(async()=>{await loadRunView('fixture');});
  failed=true;
  await page.evaluate(async()=>{await refreshConversationActivity();await loadRunView('fixture');});
  assert.match(await page.locator('#home-mode-text').innerText(),/列表暂未刷新/);
  assert.match(await page.locator('#conversation-connection').innerText(),/方案暂未刷新/);
  assert.equal(await page.evaluate(()=>activeTab().view.overview.title),'保留方案');
  assert.equal(await page.evaluate(()=>S.tabs.length),1);
  failed=false;
  await page.evaluate(async()=>{await refreshConversationActivity();await loadRunView('fixture');});
  assert(await page.locator('#conversation-connection').isHidden());
  assert.doesNotMatch(await page.locator('#home-mode-text').innerText(),/暂未刷新/);
  const retained=await page.evaluate(async()=>{
    const tab=activeTab(), original=window.fetch, id='controlled-decline';
    const text=S.inputText;
    tab.pendingGates.push({id});
    S.gateDrafts.set(id,{text:'原方案'});
    window.fetch=async()=>Response.json({status:'approved'});
    try{
      await performAction('rejectGate',id);
      return S.gateDrafts.get(id)?.text==='原方案' && text===S.inputText &&
        document.querySelector('#toast').textContent.includes('审批结果尚未确认');
    }finally{
      window.fetch=original;
      tab.pendingGates=tab.pendingGates.filter(gate=>gate.id!==id);
      S.gateDrafts.delete(id);
    }
  });
  assert(retained,'decline mismatch must preserve the original draft');
  const calls=await page.evaluate(async()=>{
   const original=BackendAdapter.json;let polls=0;
   BackendAdapter.json=async(path,options)=>{
    if(options?.method==='POST')return {turn_id:'accepted'};
    if(++polls===1)throw Object.assign(new Error('busy'),{status:503,retryable:true,retryAfter:.001});
    return {status:'completed'};
   };
   const before=S.browser.action_poll_ms;S.browser.action_poll_ms=1;
   try{const result=await BackendAdapter.action('conversation','plan_patch',{});if(result.status!=='completed')throw Error('lost accepted task');}
   finally{BackendAdapter.json=original;S.browser.action_poll_ms=before;}
   return polls;
  });
  assert.equal(calls,2);
  const isolation=await page.evaluate(async()=>{
   const first=activeTab(), other=createTab({id:'other',title:'保留'});
   S.tabs.push(other);
   other.inputText='保留草稿';
   document.querySelector('#text').value='删除草稿';
   document.querySelector('#text').dispatchEvent(new Event('input',{bubbles:true}));
   const {json,listRuns,listConversations,getRunView,createConversation}=BackendAdapter;
   const draftKey='xiaobai:draft:'+first.id;
   const result={};
   try{
    BackendAdapter.json=async(path,options)=>{
     if(options?.method==='DELETE')throw Object.assign(Error('还有任务'),{status:409});
     return json.call(BackendAdapter,path,options);
    };
    try{await BackendAdapter.deleteConversation(first.id);}
    catch(error){result.refused=error.status===409&&activeTab()===first&&!first.viewReads.signal.aborted
      &&S.inputText==='删除草稿'&&localStorage.getItem(draftKey)==='删除草稿';}
    let deletes=0, deadline=false;
    BackendAdapter.json=async(path,options)=>{
     if(options?.method!=='DELETE')return json.call(BackendAdapter,path,options);
     deletes++;deadline=options.signal instanceof AbortSignal;
     throw new DOMException('timeout','TimeoutError');
    };
    await Promise.all([performAction('confirmDeleteTab',first.id),performAction('confirmDeleteTab',first.id)]);
    result.unknown=deletes===1&&deadline&&!first.deleting&&activeTab()===first&&!first.viewReads.signal.aborted
      &&document.querySelector('#toast').textContent.includes('请刷新核对')&&localStorage.getItem(draftKey)==='删除草稿';
    BackendAdapter.json=json;
    let finishRuns;
    BackendAdapter.listRuns=()=>new Promise(resolve=>{finishRuns=resolve;});
    const oldPage=loadRuns();
    let finishView;
    BackendAdapter.getRunView=()=>new Promise(resolve=>{finishView=resolve;});
    const oldView=loadRunView('fixture',first);
    await BackendAdapter.switchConversation(other.id);
    await performAction('pickPreset','edit_mv_beat_sync');
    finishView({run_id:'fixture',overview:{editing_preset_id:'edit_douyin_hook_frame'}});
    await oldView;
    result.preset=other.selectedPresetId==='edit_mv_beat_sync'&&first.selectedPresetId==='edit_douyin_hook_frame';
    await BackendAdapter.switchConversation(first.id);
    finishRuns({items:[{run_id:'obsolete'}],next_cursor:'obsolete'});
    await oldPage;
    result.roundTrip=!S.runs.length&&!S.runCursors[2]&&S.inputText==='删除草稿';
    const lists=[],views=new Map();
    BackendAdapter.listConversations=()=>new Promise((resolve,reject)=>lists.push({resolve,reject}));
    BackendAdapter.getRunView=(id,cid,signal)=>new Promise((resolve,reject)=>views.set(id,{resolve,reject,signal}));
    const before=first.view;
    localStorage.setItem('xiaobai:draft:paged','翻页保留');
    mergeConversationPage({page:2,items:[{id:'paged'},{id:other.id}]});
    result.paged=S.tabs.find(tab=>tab.id==='paged').inputText==='翻页保留';
    mergeConversationPage({page:1,items:[{id:first.id},{id:other.id}]});
    const pending=[loadConversationPage(),refreshConversationActivity(),refreshConversationActivity(),
      loadRuns(),loadRunView('late',first),loadRunView('gone',first)];
    await BackendAdapter.deleteConversation(first.id);
    result.aborted=views.get('late').signal.aborted&&views.get('gone').signal.aborted;
    const stale={page:1,items:[{id:first.id},{id:other.id}]};
    lists[0].resolve(stale);lists[1].resolve(stale);lists[2].reject(Error('旧列表错误'));
    finishRuns({items:[{run_id:'late'}],next_cursor:'obsolete'});
    views.get('late').resolve({run_id:'late'});
    views.get('gone').reject(Object.assign(Error('已删除'),{status:409}));
    await Promise.all(pending);
    result.draft=activeTab()===other&&other.inputText==='保留草稿'&&document.querySelector('#text').value==='保留草稿'
      &&localStorage.getItem(draftKey)===null;
    result.list=!S.tabs.some(t=>t.id===first.id)&&!S.listSyncError&&!S.conversationPageIds?.includes(first.id);
    result.runs=!S.runs.length&&!S.runCursors[2]&&!S.runPaging;
    result.view=first.view===before&&!first.viewSyncError&&!other.viewSyncError;
    BackendAdapter.createConversation=async()=>{throw Error('服务繁忙');};
    const replacement=await BackendAdapter.deleteConversation(other.id);
    result.empty=replacement?.creationError==='服务繁忙'&&!activeTab()&&!S.inputText&&!document.querySelector('#text')
      &&!document.querySelector('#chat').childElementCount&&!new URL(location.href).searchParams.has('conversation');
    return result;
   }finally{Object.assign(BackendAdapter,{json,listRuns,listConversations,getRunView,createConversation});}
  });
  assert.deepEqual(isolation,{refused:true,unknown:true,roundTrip:true,preset:true,paged:true,aborted:true,draft:true,list:true,runs:true,view:true,empty:true});
  contract.verify();
  console.log('PASS: failed list/plan refresh is visible, existing content remains, recovery clears hint, accepted action survives 503 polling, deletion isolates drafts and discards late reads');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
