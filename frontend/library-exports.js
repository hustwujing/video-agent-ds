/* Persistent server jobs; only bounded selection and pending request drafts live here. */
(()=>{
 'use strict';
 const selected=new Set(),center=document.querySelector('#export-center');
 const byId=id=>document.getElementById(id);
 let ownerId='',pending=null,submitting=false,loading=false,refreshQueued=false,page=1,cursors={1:''},nextCursor=null;
 let pollSeconds=15,timer=null,retryTimer=null,refreshDue=0,retryDue=0,failures=0,scope='selected',active=false;
 const labels={queued:'已受理',running:'打包中',completed:'已完成',failed:'导出失败',cancelled:'已取消'};
 const ready=()=>!document.hidden&&navigator.onLine;
 const downloadPath=id=>'./api/library/exports/'+encodeURIComponent(id)+'/download';
 const storageKey=()=>`updream-export-draft:${ownerId}`;
 function persist(){
  if(!ownerId)return;
  try{sessionStorage.setItem(storageKey(),JSON.stringify({selected:[...selected],pending}))}
  catch{toast('浏览器无法保存导出草稿，请暂时保留此页面；已创建的任务不受影响')}
 }
 function restore(){
  try{
   const raw=sessionStorage.getItem(storageKey());if(!raw||raw.length>65536)return;
   const draft=JSON.parse(raw);
   for(const id of (draft.selected||[]).slice(0,500))if(/^[a-f0-9]{32}$/.test(id))selected.add(id);
   if(draft.pending&&/^[A-Za-z0-9_-]{8,80}$/.test(draft.pending.request_id)&&['all','selected'].includes(draft.pending.scope)&&Array.isArray(draft.pending.item_ids)&&draft.pending.item_ids.length<=500&&draft.pending.item_ids.every(id=>/^[a-f0-9]{32}$/.test(id)))pending=draft.pending;
  }catch{}
  syncSelection();renderPending();
 }
 async function request(path,options={},expectedId=null){
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
  try{
   const response=await fetch('./api/library/exports'+path,{cache:'no-store',...options,mode:'same-origin',credentials:'same-origin',redirect:'error',signal:controller.signal});
   if(!response.ok)throw await responseError(response);
   const creating=path===''&&options.method==='POST';
   return await readReceipt(response,body=>{
    const validJob=job=>receiptKey(job?.id)&&/^[A-Za-z0-9_-]{1,80}$/.test(job.id)&&typeof job.status==='string'&&Object.hasOwn(labels,job.status);
    if(response.status!==(creating?202:200))return false;
    if(path.startsWith('?'))return Array.isArray(body?.items)&&receiptKey(body.owner_id)&&
      (!ownerId||body.owner_id===ownerId)&&body.items.every(validJob)&&
      new Set(body.items.map(job=>job.id)).size===body.items.length;
    if(!validJob(body))return false;
    if(creating)return body.scope===pending?.scope;
    if(body.id!==expectedId)return false;
    if(path.endsWith('/cancel'))return ['cancelled','completed','failed'].includes(body.status)||
      (body.status==='running'&&body.cancel_requested===true);
    return body.status==='completed'||!!body.download_error||body.status==='failed';
   },creating?'导出受理结果尚未确认，请在任务中心核对原请求':'导出回执无效，请刷新任务中心核对');
  }catch(error){
   if(error.status)throw error;
   const operation=path.endsWith('/cancel')?'取消导出':options.method==='POST'?'创建导出':'查询导出';
   throw new Error(operation+(controller.signal.aborted?'超时':'连接中断')+'，请先核对任务中心');
  }finally{clearTimeout(timeout)}
 }
 async function ensureOwner(){
  if(ownerId)return;
  const result=await request('?page_size=1');ownerId=result.owner_id;pollSeconds=result.poll_seconds||15;restore();
 }
 function syncSelection(){
  const boxes=[...document.querySelectorAll('[data-export-id]')];
  for(const box of boxes)box.checked=selected.has(box.dataset.exportId);
  const count=boxes.filter(box=>box.checked).length;
  byId('export-select-page').checked=boxes.length>0&&count===boxes.length;
  byId('export-select-page').indeterminate=count>0&&count<boxes.length;
  byId('export-select-page').disabled=!boxes.length;
  byId('export-selection-count').textContent=selected.size?`已选择 ${selected.size} 份素材（支持跨页）`:'未选择素材';
  byId('export-clear').disabled=!selected.size;byId('export-selected').disabled=!selected.size;
 }
 window.LibraryExports={selected:id=>selected.has(id),syncSelection};
 document.addEventListener('change',event=>{
  const box=event.target.closest('[data-export-id]');if(!box)return;
  if(box.checked&&selected.size>=500){box.checked=false;toast('每次最多选择 500 份素材，可使用导出全库');return}
  box.checked?selected.add(box.dataset.exportId):selected.delete(box.dataset.exportId);syncSelection();persist();
 });
 byId('export-select-page').onchange=event=>{
  const boxes=[...document.querySelectorAll('[data-export-id]')];
  if(event.target.checked&&new Set([...selected,...boxes.map(box=>box.dataset.exportId)]).size>500){syncSelection();toast('每次最多选择 500 份素材');return}
  for(const box of boxes)event.target.checked?selected.add(box.dataset.exportId):selected.delete(box.dataset.exportId);
  syncSelection();persist();
 };
 byId('export-clear').onclick=()=>{selected.clear();syncSelection();persist()};
 async function confirmExport(wanted){
  try{
   await ensureOwner();
   if(pending){openCenter();toast('还有一条待确认的导出请求，请先到任务中心处理');return}
   if(wanted==='selected'&&!selected.size){toast('请先选择素材');return}
   byId('export-confirm-error').hidden=true;
   scope=wanted;byId('export-confirm-copy').textContent=wanted==='all'?'将导出当前全库的所有素材类型，包括共享资源。当前搜索、分类和状态筛选不会限制导出范围。':`将导出跨页选中的 ${selected.size} 份素材，使用任务提交时的版本。`;
   byId('export-confirm').showModal();
  }catch(error){toast(error.message)}
 }
 byId('export-all').onclick=()=>confirmExport('all');byId('export-selected').onclick=()=>confirmExport('selected');
 const centerButton=document.createElement('button');centerButton.className='secondary';centerButton.id='open-export-center';centerButton.textContent='导出任务中心';centerButton.onclick=()=>openCenter();
 document.querySelector('.hero-actions').prepend(centerButton);
 function renderPending(){
  const host=byId('export-pending');host.hidden=!pending;if(!pending)return;
  host.replaceChildren();const text=document.createElement('span');text.textContent=submitting?'正在提交导出任务…':'导出请求尚未确认。已保留原请求，确认结果时不会重复创建任务。';host.append(text);
  const button=document.createElement('button');button.className='secondary';button.textContent='确认提交结果';button.disabled=submitting;button.onclick=()=>sendPending();host.append(button);
 }
 // Only a new response may extend a deadline. Focus and early timers re-arm it.
 function remaining(due){
  return Math.min(2147483647,Math.max(0,Math.ceil(due-Date.now())));
 }
 function armRetry(){
  clearTimeout(retryTimer);
  if(ready()&&pending)retryTimer=setTimeout(()=>sendPending(),remaining(retryDue));
 }
 function retryPending(seconds){
  retryDue=Date.now()+seconds*1000+Math.random()*1000;
  armRetry();
 }
 async function sendPending(){
  if(!pending||submitting||!ready())return;
  if(Date.now()<retryDue){armRetry();return}
  submitting=true;renderPending();
  try{
   retryDue=0;clearTimeout(retryTimer);
   await request('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(pending)});
   // Acknowledge acceptance before touching browser storage or refreshing UI.
   pending=null;clearTimeout(retryTimer);retryDue=0;selected.clear();persist();syncSelection();
   byId('export-center-notice').textContent='任务已创建，关闭页面也会继续导出。';page=1;cursors={1:''};await refresh(true);
  }catch(error){
   byId('export-center-notice').textContent=error.message;
   if(error.canWait){retryPending(error.retryAfter)}
   else if(error.sideEffectState!=='none'){persist()}
   else{pending=null;persist();await refresh(true)}
  }finally{submitting=false;renderPending()}
 }
 byId('export-confirm-submit').onclick=()=>{
  if(pending||submitting){byId('export-confirm').close();openCenter();return}
  try{
   // getRandomValues remains available on ordinary HTTP origins. randomUUID
   // requires a secure context, including the special localhost exception.
   const bytes=crypto.getRandomValues(new Uint8Array(16));
   const requestId=Array.from(bytes,byte=>byte.toString(16).padStart(2,'0')).join('');
   pending={request_id:requestId,scope,item_ids:scope==='all'?[]:[...selected].sort()};
  }catch{
   const error=byId('export-confirm-error');error.textContent='暂时无法创建导出请求，请刷新页面后重试。已选素材仍然保留。';error.hidden=false;return;
  }
  persist();
  byId('export-confirm').close();openCenter();void sendPending();
 };
 function jobNode(job){
  const row=document.createElement('article');row.className='export-job';row.dataset.jobId=job.id;
  row.innerHTML='<div class="export-job-icon" aria-hidden="true">⇩</div><div><h3><span data-title></span><span class="export-job-state" data-state></span></h3><div class="export-job-meta" data-meta></div><div class="export-progress" role="progressbar" aria-label="素材打包进度" aria-valuemin="0" aria-valuemax="100"><span></span></div><div class="export-job-progress-copy" data-progress></div><p class="export-job-error" data-error hidden></p></div><div class="export-job-actions"><a class="primary" data-download target="_blank" rel="noopener noreferrer" hidden>下载 ZIP ↓</a><button class="secondary" data-cancel hidden>取消任务</button></div>';
  row.querySelector('[data-cancel]').onclick=async()=>{
   if(!confirm('取消这次导出？素材原件不会受影响。'))return;
   const button=row.querySelector('[data-cancel]');button.disabled=true;
   try{
    const result=await request('/'+encodeURIComponent(job.id)+'/cancel',{method:'POST'},job.id);
    if(row.isConnected)updateJob(row,result);
    await refresh(true);
   }catch(error){button.disabled=false;toast(error.message)}
  };
  row.querySelector('[data-download]').onclick=async event=>{
   const link=event.currentTarget;
   event.preventDefault();if(link.dataset.loading==='1')return;
   link.dataset.loading='1';
   try{
    const current=await request('/'+encodeURIComponent(job.id),{},job.id);
    if(!row.isConnected||row.dataset.jobId!==current.id||!center.open)return;
    updateJob(row,current);
    if(current.status!=='completed'||current.download_error||current.download_url!==downloadPath(job.id))throw Error(current.download_error||describeFailure(current.error,'下载暂不可用，请刷新任务中心'));
    downloadFromPlatform(downloadPath(job.id));
   }catch(error){toast(error.message)}finally{delete link.dataset.loading}
  };
  return row;
 }
 function elapsed(job){
  const seconds=Math.ceil((Date.parse(job.completed_at)-Date.parse(job.created_at))/1000);
  return Number.isFinite(seconds)&&seconds>=0?` · 总耗时 ${seconds} 秒`:'';
 }
 function updateJob(row,job){
  const query=selector=>row.querySelector(selector);row.dataset.status=job.status;
  query('[data-title]').textContent=job.scope==='all'?'全库素材导出':'指定素材导出';
  query('[data-state]').textContent=job.cancel_requested&&job.status==='running'?'取消中':job.phase==='publishing'?'正在保存':labels[job.status]||job.status;
  query('[data-meta]').textContent=`${job.total} 份素材 · 创建于 ${date(job.created_at)}${job.completed_at?' · 结束于 '+date(job.completed_at):''}`;
  const progress=job.status==='completed'?100:Math.min(95,Math.round(job.processed/Math.max(1,job.total)*95));
  query('.export-progress').hidden=!['queued','running'].includes(job.status);query('.export-progress').setAttribute('aria-valuenow',String(progress));query('.export-progress>span').style.width=progress+'%';
  query('[data-progress]').textContent=job.status==='completed'?`已完成 ${job.total} 份素材 · 原包合计 ${bytes(job.byte_count)}${elapsed(job)}`:job.status==='queued'?'任务已受理，等待开始打包':job.status==='running'?`已打包 ${job.processed} / ${job.total} 份 · ${job.byte_count?bytes(job.byte_count):'准备读取素材'}`:job.status==='cancelled'?'任务已取消，素材原件保持完整':'';
  query('[data-error]').hidden=!job.error;query('[data-error]').textContent=describeFailure(job.error,'');
  const link=query('[data-download]');link.hidden=job.status!=='completed'||!!job.download_error;
  if(link.hidden)link.removeAttribute('href');else link.href=downloadPath(job.id);
  if(job.download_error){query('[data-error]').hidden=false;query('[data-error]').textContent=job.download_error}
  query('[data-cancel]').hidden=!['queued','running'].includes(job.status);query('[data-cancel]').disabled=job.cancel_requested;
 }
 function armRefresh(){
  clearTimeout(timer);
  if(center.open&&ready()&&active)timer=setTimeout(()=>refresh(),remaining(refreshDue));
 }
 function schedule(seconds=pollSeconds){
  refreshDue=Date.now()+seconds*1000+Math.random()*Math.min(1000,seconds*100);
  armRefresh();
 }
 async function refresh(manual=false){
  if(!center.open||!ready())return;
  if(loading){if(manual)refreshQueued=true;return}
  if(!manual&&Date.now()<refreshDue){armRefresh();return}
  loading=true;clearTimeout(timer);byId('export-refresh').disabled=true;
  const requestedPage=page;
  try{
   const cursor=cursors[page],result=await request('?page_size=20'+(cursor?'&cursor='+encodeURIComponent(cursor):''));
   if(!ownerId){ownerId=result.owner_id;restore()}
   if(requestedPage!==page)return;
   failures=0;pollSeconds=result.poll_seconds||15;nextCursor=result.next_cursor;active=result.items.some(job=>['queued','running'].includes(job.status));
   const host=byId('export-jobs'),existing=new Map([...host.querySelectorAll('[data-job-id]')].map(node=>[node.dataset.jobId,node]));
   host.querySelector('.export-empty')?.remove();
   for(const job of result.items){const row=existing.get(job.id)||jobNode(job);existing.delete(job.id);updateJob(row,job);host.append(row)}
   for(const row of existing.values())row.remove();
   if(!result.items.length)host.innerHTML='<div class="export-empty"><span>⇩</span><strong>还没有导出任务</strong><p>回到素材库勾选需要的素材，或一次导出全库。<br>任务完成后，下载入口会显示在这里。</p></div>';
   byId('export-prev').disabled=page<=1||!Object.hasOwn(cursors,page-1);byId('export-next').disabled=!nextCursor;byId('export-page-label').textContent='第 '+page+' 页';
   schedule();
  }catch(error){failures++;active=true;byId('export-center-notice').textContent='进度暂未同步：'+error.message;schedule(Math.max(error.retryAfter||0,Math.min(120,Math.max(15,pollSeconds)*2**Math.min(failures,3))))}
  finally{loading=false;byId('export-refresh').disabled=false;if(refreshQueued){refreshQueued=false;void refresh(true)}}
 }
 function openCenter(){if(!center.open)center.showModal();void refresh(true)}
 byId('export-refresh').onclick=()=>{byId('export-center-notice').textContent='';void refresh(true)};
 byId('export-prev').onclick=()=>{if(page>1&&!loading&&Object.hasOwn(cursors,page-1)){page--;void refresh(true)}};
 byId('export-next').onclick=()=>{if(nextCursor&&!loading){cursors[++page]=nextCursor;if(page>50)delete cursors[page-50];void refresh(true)}};
 center.addEventListener('close',()=>clearTimeout(timer));
 let wake=null;
 function resume(){
  clearTimeout(wake);clearTimeout(timer);clearTimeout(retryTimer);if(!ready())return;
  wake=setTimeout(()=>{if(center.open)void refresh();if(pending&&retryDue)void sendPending()},200);
 }
 document.addEventListener('visibilitychange',resume);window.addEventListener('online',resume);window.addEventListener('offline',resume);window.addEventListener('focus',resume);window.addEventListener('pageshow',resume);
 // Restoring a draft is deferred until the authenticated owner is known.
 // The center always restores accepted jobs from SQL, including after re-login.
 syncSelection();if(location.hash==='#exports')openCenter();
})();
