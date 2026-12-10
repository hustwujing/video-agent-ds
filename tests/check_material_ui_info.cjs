const {chromium}=require('playwright');const assert=require('node:assert/strict');
(async()=>{const b=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const p=await b.newPage(),requests=[],errors=[];p.on('pageerror',e=>errors.push(e.message));
 const base={kind:'character',title:'旧素材',description:'',tags:[],file_count:1,size_bytes:80,can_manage:true,readiness:'ready',preview_url:null,created_by_name:'tongxi',last_uploaded_by:'vijay',created_at:'2026-12-09T02:00:00Z',updated_at:'2026-12-09T03:00:00Z'};
 await p.route('**/api/library/**',async route=>{const u=new URL(route.request().url());requests.push(u);let json;
  if(u.pathname.endsWith('/uploads')&&route.request().method()==='POST')json={id:'new',title:'新素材',entity_id:'char_new_upload'};
  else if(u.pathname.endsWith('/uploads'))json={items:[{id:'attempt',actor_name:'tongxi',filename:u.searchParams.get('page')==='2'?'page-two.zip':'bad.zip',status:'failed',size_bytes:50,error:'没有 manifest.json，请下载示例补全后重试',created_at:base.created_at}],page:Number(u.searchParams.get('page')||1),page_size:10,has_more:u.searchParams.get('page')!=='2'};
  else if(u.pathname.endsWith('/sync-status'))json={expected:{'dsh-worker':3},nodes:[1,2,3].map(pid=>({node:'same-host:'+pid,pid,service:'dsh-worker',revision:7,checked_at:base.updated_at,active:true,state:'ready'})),interval_seconds:60,task_references:{}};
  else if(u.pathname.endsWith('/items'))json={items:[{...base,id:u.searchParams.get('q')==='char_new_upload'?'new':'old',title:u.searchParams.get('q')==='char_new_upload'?'新素材':'旧素材'}],total:1,counts:{character:1},revision:7};
  else json={...base,id:u.pathname.endsWith('/items/new')?'new':'old',title:u.pathname.endsWith('/items/new')?'新素材':'旧素材',entity_id:u.pathname.endsWith('/items/new')?'char_new_upload':'char_old',revision:7,file_index:[],sync:{ready:2,reported:3,expected:3,nodes:[
   {node:'api:1',pid:1,service:'api',state:'ready',applied_revision:7,synced:true,checked_at:base.updated_at},
   {node:'dsh:2',pid:2,service:'dsh-worker',state:'ready',applied_revision:7,synced:true,checked_at:base.updated_at},
   {node:'edit:3',pid:3,service:'edit-worker',state:'error',applied_revision:6,synced:false,error:'同步失败',checked_at:base.updated_at},
  ]},upload_history:[{actor_name:'tongxi',action:'upload',revision:1,created_at:base.created_at},{actor_name:'vijay',action:'update',revision:7,created_at:base.updated_at}]};
  await route.fulfill({json});
 });
 await p.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/library.html');await p.locator('.card').waitFor();
 assert((await p.locator('.attribution').innerText()).includes('vijay'));await p.locator('.card').click();assert((await p.locator('.upload-meta').innerText()).includes('tongxi'));assert.equal(await p.locator('.history-row').count(),2);assert.match(await p.locator('#detail-content').innerText(),/各服务同步状态 · 2\/3/);await p.locator('#detail-content details').first().click();assert.match(await p.locator('#detail-content').innerText(),/剪辑 Worker · PID 3 · 元信息未同步/);await p.locator('[data-close=detail]').click();
 await p.locator('#show-sync').click();await p.locator('[data-service="dsh-worker"]').first().waitFor();assert.equal(await p.locator('[data-service="dsh-worker"]').count(),3);assert((await p.locator('.process-summary').innerText()).includes('3/3'));await p.locator('[data-close=sync]').click();
 await p.getByRole('button',{name:'上传记录',exact:true}).click();await p.locator('.record-error').waitFor();assert.equal(await p.locator('#upload-records .example-links').first().locator('a').count(),5);await p.locator('[data-record-page="2"]').click();await p.getByText('page-two.zip',{exact:true}).waitFor();assert(requests.some(u=>u.pathname.endsWith('/uploads')&&u.searchParams.get('page')==='2'));await p.locator('[data-close=upload-records]').click();
 await p.evaluate(()=>{state.page=7;state.kind='blueprint';state.readiness='placeholder';state.q='old-filter'});await p.locator('#open-upload').click();await p.locator('#zip-file').setInputFiles({name:'new.zip',mimeType:'application/zip',buffer:Buffer.from('zip fixture')});await p.getByText('新素材',{exact:true}).waitFor();assert.equal(await p.locator('#search').inputValue(),'');assert(await p.evaluate(()=>state.page===1&&state.kind===''&&state.readiness===''));assert.deepEqual(errors,[]);
 console.log('PASS: creator/update provenance, 3 distinct DSH rows, paged failures with example downloads, successful upload resets filters and focuses new item');
}finally{await b.close()}})().catch(e=>{console.error(e);process.exitCode=1});
