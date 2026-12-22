const contract=require('./browser_contract_trace.cjs').frontend(__filename,['history', 'files', 'uploads'],[]);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=contract.page(await (await browser.newContext()).newPage());const calls=[];
  const result=(items,p=1,more=true)=>({items,page_size:1,has_more:more,next_cursor:more?'page-2':null});
  const event=(seq,kind,turn,text)=>({seq,kind,turn_id:turn,payload:kind==='turn.queued'?{source:'user',text,_turn_status:'completed'}:{text,_turn_status:'completed'}});
  const serve = route=>{
   const url=new URL(route.request().url()),path=url.pathname,p=url.searchParams.get('cursor')||url.searchParams.get('asset_cursor')?2:1;calls.push(path+url.search);
   let json=[];
   if(path.endsWith('/limits'))json={browser:{history_max_items:50,history_catchup_pages:3,idle_poll_ms:60000},sandbox_harnesses:[]};
   else if(path.endsWith('/conversations'))json=result([{id:'page-'+p,title:'会话第'+p+'页'}],p,p<2);
   else if(path.endsWith('/conversations/old-link'))json={id:'old-link',title:'深处的旧会话'};
   else if(path.endsWith('/history')) {
    if(url.searchParams.has('before'))json={events:[
      {seq:395,kind:'approval.required',turn_id:'initial',payload:{id:'old-gate',_approval_status:'consumed',summary:'历史试拍'}},
      {seq:396,kind:'approval.decided',payload:{id:'old-gate',status:'approved'}},
      {seq:397,kind:'turn.queued',turn_id:'follow',payload:{id:'old-gate',source:'approval',status:'approved',_turn_status:'failed'}},
      {seq:398,kind:'turn.failed',turn_id:'follow',payload:{error:{message:'历史审批后处理失败',reference:'earlier-ref'}}},
      event(400,'assistant.message','old','较早回答'),event(401,'turn.completed','old','')],context:[event(350,'turn.queued','old','较早问题')],first_seq:395,last_seq:401,cursor:505,more_before:true};
    else json={events:[event(501,'turn.queued','recent','最新问题'),event(502,'assistant.message','recent','最新回答'),event(505,'turn.completed','recent','')],first_seq:501,last_seq:505,cursor:505,more_before:true,more:false,state:{turns:[],jobs:[],approvals:[]}};
   }else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:505};
   else if(path.endsWith('/files'))json={assets:[{id:'a'+p,name:'附件'+p,size_bytes:5,media_type:'text/plain'}],workspace:[{path:'文件'+p+'.txt',size_bytes:7}],page_size:1,has_more:p<2,next_asset_cursor:p<2?'page-2':null,next_workspace_cursor:p<2?'page-2':null,assets_done:p>=2,workspace_done:p>=2};
   else if(path.endsWith('/runs'))json=result([{run_id:'run-'+p}],p,p<2);
   else if(path.endsWith('/studio/catalog'))json={...result([],p,p<2),results:[{entity_type:'character',title:'角色'+p,entity_id:'char'+p,has_audio:true}]};
   else if(path.endsWith('/studio/presets'))json=result([{preset_id:'preset'+p,name:'预设'+p}],p,p<2);
   return route.fulfill({json});
  };
  await page.route("**/api/**",serve);
  await page.goto((process.env.TEST_BASE||'http://127.0.0.1:3460/')+'?conversation=old-link');
  await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  assert.equal(await page.evaluate(()=>activeTab().id),'old-link');
  assert(calls.some(url=>url.endsWith('/conversations/old-link')),'deep link walked pages instead of direct lookup');
  assert(!calls.some(url=>url.includes('page=2')),'initial loading prefetched another list page');
  assert(calls.some(url=>url.includes('history?tail=1')),'initial history replayed from its beginning');
  assert.match(await page.locator('#chat').innerText(),/最新回答/);
  assert.equal(await page.evaluate(()=>activeTab().busy),false);
  await page.evaluate(()=>browseHistory('older'));
  assert.match(await page.locator('#chat').innerText(),/较早回答/);
  const oldCard=page.locator('[data-generation-submission="old-gate"]');
  assert.match(await oldCard.innerText({timeout:1500}),/历史审批后处理失败.*earlier-ref/);
  assert.equal(await page.evaluate(()=>activeTab().cursor),505,'reading old page rewound live cursor');
  await page.evaluate(()=>browseHistory('newer'));
  assert.match(await page.locator('#chat').innerText(),/最新回答/);
  assert.doesNotMatch(await page.locator('#chat').innerText(),/较早回答|earlier-ref/);
  const recovered=await page.evaluate(async()=>{
    const tab=activeTab(),original=BackendAdapter.json;
    let release;
    BackendAdapter.json=()=>new Promise(resolve=>{release=resolve;});
    try {
      const pending=recentHistoryPage(tab,{runs:new Set()});
      applyStudioEvent(tab,{seq:506,kind:'turn.failed',turn_id:'late',payload:{error:{message:'进程中断',reference:'restart-ref'}}});
      tab.cursor=506;
      release({events:[],cursor:505});
      await pending;
      return {cursor:tab.cursor,text:tab.history.at(-1).text};
    } finally {BackendAdapter.json=original;}
  });
  assert.equal(recovered.cursor,506);
  assert.match(recovered.text,/进程中断.*restart-ref/);
  await page.evaluate(()=>performAction('openProjects'));
  await page.evaluate(()=>performAction('conversationListPage','2'));
  assert.deepEqual(await page.evaluate(()=>S.conversationPageIds),['page-2']);
  assert.equal(await page.evaluate(()=>activeTab().id),'old-link','paging lost the opened conversation');
  await page.evaluate(()=>performAction('runListPage','2'));
  assert.deepEqual(await page.evaluate(()=>S.runs.map(item=>item.run_id)),['run-2']);
  await page.evaluate(()=>performAction('openConversationFiles'));
  await page.evaluate(()=>performAction('fileListPage','2'));
  assert.equal(await page.evaluate(()=>S.modal.files.workspace[0].path),'文件2.txt');
  await page.evaluate(()=>openCatalogSheet());
  await page.evaluate(()=>performAction('catalogListPage','2'));
  assert.deepEqual(await page.evaluate(()=>S.catalogCharacters.map(item=>item.title)),['角色2']);
  await page.evaluate(async()=>{S.catalogQuery='全库关键词';await performAction('setCatFilter','character')});
  assert(calls.some(url=>url.includes('kind=character')&&!url.includes('cursor=')&&url.includes('q=')));
  await page.locator('[data-a="useCatalogItem"]').first().click();
  await page.locator('[data-a="previewCite"]').click();
  assert.equal(await page.evaluate(()=>S.modal.artifact.label),'角色1');
  await page.evaluate(()=>performAction('closeLayer'));
  await page.locator('[data-a="removeCite"]').click();
  assert.deepEqual(await page.evaluate(()=>[S.modal,S.citedRefs.length]),[null,0]);
  const snapshot=await page.evaluate(async()=>{
    const versions=[{local_path:'workspace:old.mp4',asset_id:'old'},{local_path:'workspace:new.mp4',asset_id:'new'}];
    S.modal={type:'preview',takeIdx:0,artifact:{id:'shot:t',label:'片段',kind:'video',takes:versions}};
    await performAction('citeCurrentPreview');
    versions[0].local_path='workspace:changed.mp4';
    const result=S.citedRefs[0].preview;
    await performAction('removeCite','0');
    return result;
  });
  assert.equal(snapshot.asset_id,'old');
  assert.equal(snapshot.local_path,'workspace:old.mp4');
  await page.evaluate(()=>loadPresetPage(2));
  assert.deepEqual(await page.evaluate(()=>S.presets.map(item=>item.preset_id)),['preset2']);
  const size=await page.evaluate(()=>{
   const tab=activeTab();for(let i=0;i<500;i++)applyStudioEvent(tab,{seq:600+i,kind:'assistant.message',payload:{text:'有限缓存'+i}},{runs:new Set()});
   pruneConversationMemory(tab);return tab.history.length;
  });
  assert(size<=50,'event stream retained unlimited history');
  const copied = await page.evaluate(async()=>{
    Object.defineProperty(navigator,'clipboard',{value:null,configurable:true});
    const tab=activeTab();
    tab.runId='run-test';
    tab.lastReference='a'.repeat(32);
    await performAction('copyDiagnostics',tab.id);
    return document.querySelector('#layer textarea').value;
  });
  assert.equal(copied,'会话 old-link\n作品 run-test\n排查编号 '+'a'.repeat(32));
  const other=contract.page(await page.context().newPage());
  await other.route('**/api/**',serve);
  await other.goto((process.env.TEST_BASE||'http://127.0.0.1:3460/')+'?conversation=wrong&conversation=old-link');
  await other.waitForFunction(()=>activeTab()?.lastSyncedAt);
  assert.equal(await other.evaluate(()=>activeTab().id),'page-1');
  assert(!calls.some(url=>url.includes('/conversations/wrong')));
  await other.reload();
  await other.waitForFunction(()=>activeTab()?.lastSyncedAt);
  assert.equal(await other.evaluate(()=>activeTab().id),'page-1');
  assert.equal(await page.evaluate(()=>activeTab().id),'old-link');
  await other.close();
  console.log('PASS: direct old conversation, one initial page, history windows preserve live cursor, conversation/run/file/catalog/preset pages replace prior rows, search resets page, bounded history cache');

  const library=contract.page(await browser.newPage());
  await library.route('**/api/library/**',route=>{
   const url=new URL(route.request().url()),path=url.pathname,p=url.searchParams.has('cursor')?2:1,ref=url.searchParams.has('references_cursor')?2:1,indexer=url.searchParams.has('indexers_cursor')?2:1;
   let json={};
   if(path.endsWith('/items'))json={items:[{id:'material',kind:'character',title:'分页角色',tags:[],file_count:2,size_bytes:4,readiness:'ready'}],counts:{character:1},total:1,page:1,page_size:24,revision:1};
   else if(path.endsWith('/items/material'))json={id:'material',kind:'character',title:'分页角色',entity_id:'char',tags:[],file_count:2,size_bytes:4,revision:1,file_index:[{path:'首个文件',size:1}],upload_history:[{actor_name:'首位上传者',revision:1,action:'upload'}],file_pagination:{has_more:true,next_cursor:'page-2'},history_pagination:{has_more:true,next_cursor:'page-2'},sync:{ready:1,reported:1,expected:1,nodes:[{service:'dsh-worker',node:'detail1',pid:1,synced:true,applied_revision:1,package_state:'not_cached'}],pagination:{has_more:true,next_cursor:'page-2'}},search_index:{}};
   else if(path.endsWith('/items/material/files'))json=result([{path:'第二个文件',size:2}],p,false);
   else if(path.endsWith('/items/material/history'))json=result([{actor_name:'下一页上传者',revision:2,action:'update'}],p,false);
   else if(path.endsWith('/uploads'))json={...result([{id:'record'+p,filename:'记录'+p+'.zip',status:'completed',actor_name:'用户'}],p,p<2),total:11};
   else if(path.endsWith('/items/material/sync'))json={nodes:[{service:'dsh-worker',node:'detail2',pid:2,synced:true,applied_revision:1,package_state:'ready'}],pagination:{has_more:false,next_cursor:null}};
   else if(path.endsWith('/sync-status'))json={nodes:[{service:'dsh-worker',node:'node'+p,pid:p,active:true,state:'ready'}],indexers:[{node:'indexer'+indexer,pid:indexer,active:true,state:'standby',applied_revision:1}],active_counts:{'dsh-worker':3},expected:{'dsh-worker':3},task_references:{[ref]:1},interval_seconds:60,pagination:{has_more:p<2,next_cursor:p<2?'page-2':null},references_pagination:{has_more:ref<2,next_cursor:ref<2?'page-2':null},indexers_pagination:{has_more:indexer<2,next_cursor:indexer<2?'page-2':null}};
   return route.fulfill({json});
  });
  await library.goto((process.env.TEST_BASE||'http://127.0.0.1:3460/')+'library.html');
  await library.waitForSelector('#grid [data-item]');
  await library.locator('#grid [data-item]').click();
  await library.locator('[data-detail-part="files"][data-detail-page="2"]').click();
  await library.waitForFunction(()=>document.querySelector('#detail-files').textContent.includes('第二个文件'));
  assert.doesNotMatch(await library.locator('#detail-files').innerText(),/首个文件/);
  await library.locator('.upload-history summary').nth(1).click();
  await library.locator('[data-detail-part="history"][data-detail-page="2"]').click();
  await library.waitForFunction(()=>document.querySelector('#detail-history').textContent.includes('下一页上传者'));
  await library.locator('.upload-history summary').nth(0).click();
  await library.locator('[data-detail-part="sync"][data-detail-page="2"]').click();
  await library.waitForFunction(()=>document.querySelector('#detail-sync').textContent.includes('完整包已缓存'));
  await library.locator('[data-close="detail"]').click();
  await library.evaluate(async()=>{await showUploads(1);await showUploads(2)});
  assert.match(await library.locator('#upload-records-content').innerText(),/记录2.zip/);
  await library.locator('[data-close="upload-records"]').click();
  await library.evaluate(()=>showSync());
  assert.match(await library.locator('.process-summary').innerText(),/3\/3/,'sync count used only visible page');
  await library.locator('[data-sync-part="nodes"][data-sync-page="2"]').click();
  await library.waitForFunction(()=>document.querySelector('#sync-content').textContent.includes('node2'));
  await library.locator('[data-sync-part="references"][data-sync-page="2"]').click();
  await library.waitForFunction(()=>document.querySelector('#sync-content').textContent.includes('2（1 项）'));
  contract.verify();
  console.log('PASS: material files/history and upload records page independently; sync nodes and revision references page without changing cluster totals');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
