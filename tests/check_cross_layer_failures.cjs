// Real FastAPI handlers and direct adapters, isolated SQL and HTTP transports.
const assert=require('node:assert/strict');
const {spawnSync}=require('node:child_process');
const {chromium}=require('playwright');
const {failed}=require('./browser_fixture_checks.cjs');
const contract=require('./browser_contract_trace.cjs').frontend(__filename,['history','items','uploads'],['POST uploads']);
(async()=>{
 const base=new URL(process.env.TEST_BASE);
 assert.equal(base.hostname,'127.0.0.1');
 const child=spawnSync('python',[__dirname+'/browser_failure_fixtures.py'],
  {timeout:15000,maxBuffer:262144,stdio:['ignore','pipe','pipe']});
 if(child.error)throw child.error;
 assert.equal(child.status,0);
 assert.equal(child.stderr.length,0,'unexpected fixture diagnostics');
 const fixtures=JSON.parse(child.stdout);
 assert.deepEqual(fixtures.events.map(({payload:{result:{phase,error}}})=>[phase,error.code,error.side_effect_state]),[
  ['image','provider_rate_limited','none'],
  ['video','provider_submission_unknown','unknown'],
  ['video','provider_content_rejected','accepted'],
  ['audio','provider_task_content_rejected','accepted'],
  ['music','provider_task_content_rejected','accepted'],
 ]);
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 const errors=[];
 try {
  const page=contract.page(await browser.newPage({serviceWorkers:'block'}));
  page.setDefaultTimeout(6000);
  const writes=[],events=fixtures.events.map((row,i)=>({...row,seq:i+1}));
  page.on('pageerror',()=>{if(errors.length<32)errors.push('page error');});
  await page.route('**/*',route=>{
   const req=route.request(),url=new URL(req.url()),path=url.pathname;
   if(errors.length>=32 || writes.length>=32)return route.abort();
   if(url.origin!==base.origin){errors.push('external');return route.abort();}
   if(!path.includes('/api/'))return route.continue();
   if(req.method()!=='GET'){
    writes.push(path);
    return path.endsWith('/library/uploads')?route.fulfill(fixtures.upload):route.abort();
   }
   if(path.endsWith('/items')&&url.searchParams.get('q')==='broken')return route.fulfill(fixtures.search);
   const json=path.endsWith('/limits')?{browser:{idle_poll_ms:60000,queue_poll_ms:15000,activity_poll_ms:60000},sandbox_harnesses:[]}:
    path.endsWith('/conversations')?{items:[{id:'owned',title:'测试'}],has_more:false}:
    path.endsWith('/presets')?{items:[],has_more:false}:
    path.endsWith('/history')?{events,cursor:events.length,more:false,state:{turns:[],jobs:[],approvals:[],interactions:[]}}:
    path.endsWith('/items')?{items:[],counts:{},revision:1}:
    {running:false,queued:false,cursor:events.length};
   return route.fulfill({json});
  });
  for(let i=0;i<2;i++){
   await page.goto(base.href);
   for(const {payload} of events){
    const text=await page.locator('[data-job-card="'+payload.job_id+'"] [role="alert"]').innerText();
    const error=payload.result.error;
    for(const field of [error.message,error.guidance,error.reference])assert(text.includes(field),text);
    assert.doesNotMatch(text,/PRIVATE|owned-task|RateLimitReached|content_policy_violation/);
   }
   assert.equal(await page.locator('#home-mode-text').textContent(),'在线工作室');
  }
  const late=await page.evaluate(async()=>{
   const tab=activeTab(),other=createTab(),messages=[];
   S.tabs.push(other);
   for(const method of ['stopReply','cancelJob']){
    const original=BackendAdapter[method];
    tab.runningTurn='turn';tab.jobs.set('job',{job_id:'job'});
    BackendAdapter[method]=async()=>{S.activeTabId=other.id;throw new Error('未确认 · 排查编号 late-ref')};
    try {
     await performAction(method,method==='stopReply'?'turn':'job');
     messages.push(document.querySelector('#toast').textContent);
    } finally {BackendAdapter[method]=original;S.activeTabId=tab.id;}
   }
   return messages;
  });
  assert.match(late[0],/此前对话的停止回复.*late-ref/);
  assert.match(late[1],/此前对话的取消任务.*late-ref/);
  assert.deepEqual(writes,[]);
  const primary={message:'处理环境创建失败',guidance:'请核对原任务',reference:'primary-ref',raw:'PRIVATE'};
  const secondary={message:'产物归档冲突',guidance:'请核对工作区',reference:'publish-ref'};
  const scenario=[
   ['job.failed',{job_id:'dual',kind:'agent_edit',result:{error:primary,publication_error:secondary}}],
   ['job.cancelled',{job_id:'stop',kind:'agent_edit',result:{message:'任务已取消',error:primary,publication_error:secondary}}],
   ['job.failed',{job_id:'single',kind:'agent_edit',result:{error:secondary,publication_error:secondary}}],
   ['approval.required',{id:'gate',phase:'smoke',summary:'确认试拍'}],
   ['approval.decided',{id:'gate',status:'approved'}],
   ['turn.queued',{id:'gate',source:'approval',status:'approved'}],
   ['turn.failed',{error:primary}],
  ].map(([kind,payload],i)=>({kind,payload,seq:events.length+i+1,turn_id:i>=5?'approved':'original'}));
  for(const [group,name,type] of [['design_results','image.png','image/png'],['video_results','clip.mp4','video/mp4']]){
   const error=fixtures.events[0].payload.result.error;
   scenario.push({seq:events.length+scenario.length+1,kind:'job.failed',turn_id:'original',payload:{
    job_id:group,kind:'run_generation',assets:[{id:group,name,media_type:type}],
    result:{error,[group]:[{status:'completed',local_path:'generated/'+name}]},
   }});
  }
  scenario.push({seq:events.length+scenario.length+1,kind:'job.failed',turn_id:'original',payload:{
   job_id:'unmatched',kind:'run_generation',assets:[{id:'reference',name:'source.png',media_type:'image/png'}],
   result:{error:primary,design_results:[{status:'completed',local_path:'generated/output.png'}]},
  }});
  scenario.push(...fixtures.turns.map((row,i)=>({...row,seq:events.length+scenario.length+i+1})));
  await page.evaluate(rows=>{
   for(const row of rows)applyStudioEvent(activeTab(),row);
   renderChatStream();
  },scenario);
  for(const replay of [false,true]){
   if(replay){
    scenario[3].payload._approval_status='consumed';
    scenario[5].payload._turn_status='failed';
    events.push(...scenario);
    await page.reload();
   }
   for(const id of ['dual','stop','single']){
    const text=await page.locator('[data-job-card="'+id+'"]').innerText();
    assert.equal(text.split(secondary.reference).length,2,text);
    for(const error of id==='single'?[secondary]:[primary,secondary]){
     for(const field of [error.message,error.guidance,error.reference])assert(text.includes(field),text);
    }
    if(id==='stop')assert(text.includes('已取消')&&!text.includes('任务失败'),text);
    assert(!text.includes('PRIVATE'));
   }
   const clip=page.locator('[data-job-card="video_results"]');
   await clip.locator('video').evaluate(node=>{
    Object.defineProperty(node,'error',{value:{code:2,message:'PRIVATE'},configurable:true});
    node.dispatchEvent(new Event('error'));
    renderChatStream();
   });
   assert.match(await clip.innerText(),/视频.*网络/);
   assert.doesNotMatch(await clip.innerText(),/PRIVATE/);
   await clip.locator('video').evaluate(node=>{
    Object.defineProperty(node,'error',{value:null,configurable:true});
    node.dispatchEvent(new Event('loadedmetadata'));
   });
   assert.doesNotMatch(await clip.innerText(),/视频.*网络/);
   assert.doesNotMatch(await page.locator('[data-job-card="unmatched"]').innerText(),/部分产物已保留/);
   for(const group of ['design_results','video_results']){
    const card=page.locator('[data-job-card="'+group+'"]');
    assert.match(await card.innerText(),/部分产物已保留/);
    assert((await card.locator('[role="alert"]').innerText()).includes(fixtures.events[0].payload.result.error.message));
    assert.equal(await card.locator('.file-download').count(),1);
   }
   for(const {payload:{error}} of fixtures.turns){
    const text=await page.locator('.system-pill').filter({hasText:error.message}).innerText();
    for(const field of [error.message,error.guidance,error.reference])assert(text.includes(field),text);
   }
   const receipt=await page.locator('[data-generation-submission="gate"]').innerText();
   for(const field of [primary.message,primary.guidance,primary.reference])assert(receipt.includes(field),receipt);
  }
  await page.goto(new URL('library.html',base).href);
  await page.waitForFunction(()=>document.querySelector('#revision').textContent==='版本 1');
  const sync=await page.evaluate(()=>{
   const div=document.createElement('div');
   div.innerHTML=syncRows([{service:'api',error:'同步异常<img>',package_error:'缓存异常'}]);
   return [div.textContent,div.querySelectorAll('img').length];
  });
  assert.match(sync[0],/同步异常<img>.*缓存异常/);
  assert.equal(sync[1],0);
  await page.fill('#search','broken');
  await page.locator('#notice').filter({hasText:fixtures.search.json.error.message}).waitFor();
  assert((await page.innerText('#notice')).includes('b'.repeat(32)));
  const race=await page.evaluate(async failure=>{
   const original=window.fetch;
   let resolve;
   window.fetch=()=>new Promise(done=>{resolve=done;});
   const stale=load();
   window.fetch=original;
   state.q='current';await load();
   resolve(Response.json(failure.json,{status:failure.status}));await stale;
   const late=document.querySelector('#notice').textContent;
   window.fetch=async()=>Response.json({items:[]},{headers:{'X-Trace-Id':'missing-counts'}});
   await load();window.fetch=original;
   return {late,invalid:document.querySelector('#notice').textContent};
  },fixtures.search);
  await page.evaluate(()=>document.querySelector('#upload').showModal());
  await page.locator('#zip-file').setInputFiles({name:'owned.zip',mimeType:'application/zip',buffer:Buffer.from('fixture')});
  await page.waitForFunction(()=>!uploading&&document.querySelector('#upload-progress').textContent.includes('暂时无法确认'));
  const text=await page.innerText('#upload-progress');
  assert.equal(writes.length,1);
  assert(await page.locator('#retry-upload').isHidden());
  assert.deepEqual(errors,[]);
  assert.deepEqual({late:race.late,invalid:race.invalid.includes('missing-counts'),record:text.includes('a'.repeat(32)),
   trace:text.includes('b'.repeat(32)),safe:!text.includes('PRIVATE')},
   {late:'',invalid:true,record:true,trace:true,safe:true});
 } finally {await browser.close();}
 assert.deepEqual(errors,[]);
 contract.verify();
 console.log('PASS: dual errors, cancellation, approval failure, three direct image/video adapter errors and two UI-only audio/music events across reload, search failure, stale response, invalid page, one upload, no replay');
})().catch(error=>failed(__filename,error));
