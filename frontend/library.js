const $=s=>document.querySelector(s);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={blueprint:'视频模板',character:'角色设定',squad:'角色小队',shared:'共享资源'};
const colors={blueprint:'#c7c0e8',character:'#f0d9c5',squad:'#bcd7d0',shared:'#c8d6e9'};
const symbols={blueprint:'▤',character:'✳',squad:'♧',shared:'◫'};
const roles={api:'API 服务','dsh-worker':'导演 Worker','media-worker':'媒体 Worker'};
let pageSize=24,recordPageSize=10;
let state={kind:'',q:'',readiness:'',page:1,cursors:{1:''}},rows=[],generation=0,uploading=false,uploadedItem=null,recordsQuery='',recordsMine=true;
let detailCursors={},recordCursors={1:''};
let uploadRetry=[];
const packageStates={not_cached:'完整包未缓存',downloading:'完整包下载中',ready:'完整包已缓存',error:'完整包缓存失败',absent:'完整包未缓存'};
const bytes=n=>n>=1048576?(n/1048576).toFixed(1)+' MB':Math.max(1,Math.round(n/1024))+' KB';
const date=v=>v?new Date(v).toLocaleString('zh-CN',{hour12:false}):'—';
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function toast(text){$('#toast').textContent=text;$('#toast').classList.add('visible');setTimeout(()=>$('#toast').classList.remove('visible'),3000)}
async function api(path,options={},attempt=0,sequence=generation){
 const upload=options.method==='POST' && path.startsWith('uploads?');
 const remove=options.method==='DELETE' && path.startsWith('items/');
 const revision=body=>Number.isSafeInteger(body.revision)&&body.revision>0;
 const key=value=>typeof value==='string'&&!!value.trim();
 const receipt=upload?{
  status:201,valid:body=>key(body.id)&&key(body.upload_id)&&revision(body),
  message:'素材入库结果尚未确认，请核对上传记录',
 }:remove?{
  status:200,valid:body=>body.deleted===true&&revision(body),
  message:'素材删除结果尚未确认，请刷新素材列表核对',
 }:null;
 let r;
 try{
  r=await request('./api/library/'+path,{cache:'no-store',...options,signal:AbortSignal.timeout(upload?900000:30000)});
 }catch(error){
  if(error.name==='TimeoutError')throw new Error('请求超时，'+(receipt?.message||'请稍后刷新素材馆'));
  if(receipt)throw new Error('网络连接中断，'+receipt.message);
  throw error;
 }
 if(!r.ok){
  const error=await responseError(r);
  const record=upload && r.headers.get('X-Upload-Id');
  if(record && /^[a-f0-9]{32}$/.test(record)){
   error.message+=' · 上传记录编号 '+record;
   error.notAccepted=false;
  }
  if(error.canWait && path.startsWith('items?') && attempt<2 && sequence===generation){
   await sleep(error.retryAfter*1000+Math.random()*250);
   if(sequence!==generation)throw error;
   return api(path,options,attempt+1,sequence);
  }
  throw error;
 }
 if(receipt)return readMutationReceipt(r,receipt);
 return readReceipt(r,body=>{
  if(r.status!==200||!body||body.error||Array.isArray(body))return false;
  const parts=path.split('?')[0].split('/');
  if(parts[0]==='sync-status'||parts[2]==='sync')return Array.isArray(body.nodes)&&!!body.pagination;
  if(parts[0]==='items'&&parts.length===1){
   const count=n=>Number.isSafeInteger(n)&&n>=0;
   return count(body.revision)&&body.counts&&typeof body.counts==='object'&&!Array.isArray(body.counts)&&
    Object.values(body.counts).every(count)&&Array.isArray(body.items)&&
    body.items.every(row=>key(row?.id)&&Array.isArray(row.tags))&&
    (!body.has_more||key(body.next_cursor));
  }
  if(parts[0]==='items'&&parts.length===2)return body.id===parts[1]&&Array.isArray(body.tags)&&Array.isArray(body.file_index);
  return Array.isArray(body.items);
 },'素材馆返回的数据无法确认，请刷新后核对');
}
async function load(){
 const sequence=++generation;$('#notice').textContent='';
 try{
  const params=new URLSearchParams({kind:state.kind,q:state.q,readiness:state.readiness,page_size:pageSize});const cursor=state.cursors[state.page];if(cursor)params.set('cursor',cursor);
  const result=await api('items?'+params);if(sequence!==generation)return;if(result.next_cursor)state.cursors[state.page+1]=result.next_cursor;
  rows=result.items;const count=Object.values(result.counts).reduce((a,b)=>a+b,0);$('#total-nav').textContent=count;
  const stats=$('#stats').children;stats[0].querySelector('strong').textContent=count;stats[1].querySelector('strong').textContent=result.counts.blueprint||0;
  stats[2].querySelector('strong').textContent=(result.counts.character||0)+(result.counts.squad||0);$('#revision').textContent='版本 '+result.revision;
  $('#collection-title').innerHTML=esc(labels[state.kind]||'全部素材')+` <span>${result.total!==undefined?result.total+' 项收藏':'第 '+state.page+' 页'}</span>`;
  $('#grid').innerHTML=rows.length?rows.map(card).join(''):'<div class="empty"><strong>这里还没有找到素材</strong>换个关键词，或上传你的第一份创作素材。</div>';
  window.LibraryExports?.syncSelection();
  $('#pagination').innerHTML=`<button ${state.page<=1?'disabled':''} data-page="${state.page-1}">← 上一页</button><span>第 ${state.page} 页</span><button ${!result.has_more?'disabled':''} data-page="${state.page+1}">下一页 →</button>`;
 }catch(e){if(sequence!==generation)return;$('#notice').textContent=e.message;$('#grid').innerHTML='<div class="empty"><strong>暂时无法载入素材</strong>请稍后点击刷新。</div>'}
}
function deleteButton(r,card=false){return r.can_manage&&r.kind!=='shared'?`<button class="${card?'card-delete':'secondary danger'}" data-delete="${r.id}" aria-label="删除${esc(r.title)}">删除</button>`:''}
function card(r){
 const ready=r.readiness==='ready';
 return `<article class="card" data-item="${esc(r.id)}" tabindex="0" role="button" aria-label="查看${esc(r.title)}"><div class="cover" style="--wash:${colors[r.kind]}">
 ${r.preview_url?`<img src="${esc(r.preview_url)}" alt="${esc(r.title)}" loading="lazy">`:`<div class="abstract"></div><span class="symbol">${symbols[r.kind]}</span>`}
 <label class="export-card-select" data-export-select><input type="checkbox" data-export-id="${esc(r.id)}" aria-label="选择${esc(r.title)}" ${window.LibraryExports?.selected(r.id)?'checked':''}><span>选择</span></label><span class="type-badge">${labels[r.kind]||esc(r.kind)}</span><span class="readiness ${ready?'':'pending'}">${ready?'● 素材齐全':r.readiness==='inherited'?'● 组合素材':'◌ 待补素材'}</span></div>
 <div class="card-content"><h3>${esc(r.title)}</h3><p class="description">${esc(r.description||'为下一次精彩创作，准备一份灵感。')}</p>
 <div class="tags">${r.tags.slice(0,3).map(t=>`<span class="tag">${esc(t)}</span>`).join('')}</div>
 <div class="attribution"><span>上传：${esc(r.last_uploaded_by||r.created_by_name||'系统迁入')}</span><time>${esc(date(r.updated_at||r.created_at))}</time></div>
 <div class="card-foot"><span>${r.file_count} 个文件</span><span>·</span><span>${bytes(r.size_bytes)}</span><a href="./api/library/items/${encodeURIComponent(r.id)}/download" target="_blank" rel="noopener noreferrer" data-download>下载 ↗</a>${deleteButton(r,true)}</div></div></article>`;
}
function detailPager(part,id,pagination){
 if(!pagination||!(pagination.page>1||pagination.has_more))return '';
 return `<div class="record-pages"><button class="secondary" data-detail-part="${part}" data-detail-id="${id}" data-detail-page="${pagination.page-1}" ${pagination.page<=1?'disabled':''}>上一页</button><span>第 ${pagination.page} 页</span><button class="secondary" data-detail-part="${part}" data-detail-id="${id}" data-detail-page="${pagination.page+1}" ${!pagination.has_more?'disabled':''}>下一页</button></div>`;
}
function fileRows(items){return items.map(f=>`<div><span>${esc(f.path)}</span><span>${bytes(f.size)}</span></div>`).join('')}
function historyRows(items){return items.map(h=>`<div class="history-row"><b>${esc(h.actor_name)}</b><span>${({import:'系统迁入',upload:'上传',update:'更新上传'})[h.action]||esc(h.action)} · 版本 ${h.revision}</span><time>${esc(date(h.created_at))}</time></div>`).join('')}
function capabilityRows(r){
 const m=r.metadata||{};
 if(r.kind==='blueprint'){
  const layers=[...new Set((m.slots||[]).map(v=>v.layer_kind).filter(Boolean))];
  const modes=m.cast_policy?.supported_cast_modes||[];
  return `<div><dt>拍摄协议</dt><dd>V3 正交分层</dd></div><div><dt>场景重构</dt><dd>${m.world_spec?.supports_world_adapt?'支持':'不支持'}</dd></div><div><dt>角色模式</dt><dd>${esc(modes.join(' / ')||'—')}</dd></div><div><dt>画面层</dt><dd>${esc(layers.join(' / ')||'—')}</dd></div>`;
 }
 const audio=m.preloaded_audio||[];
 return `<div><dt>角色协议</dt><dd>${esc(m.schema_version||'template.character/v2')}</dd></div><div><dt>对白方式</dt><dd>${audio.length?'预装干声 / 原生对白':'模型原生对白'}</dd></div><div><dt>声音素材</dt><dd>${audio.length} 份</dd></div><div><dt>重拍能力</dt><dd>${m.supports_dub_reshoot?'支持对白重拍':'标准重拍'}</dd></div>`;
}
function syncRows(items){return items.map(n=>`<div class="sync-node"><b>${roles[n.service]||esc(n.service)} · PID ${n.pid||'—'} · ${n.synced?'元信息已同步':'元信息未同步'}</b><small>服务版本 ${n.applied_revision} · ${packageStates[n.package_state]||esc(n.package_state)} · ${esc(date(n.checked_at))}</small>${n.error?`<p>元信息同步异常 · ${esc(n.error)}</p>`:''}${n.package_error?`<p>完整包缓存异常 · ${esc(n.package_error)}</p>`:''}</div>`).join('')}
async function detailPage(id,part,page){
 try{const key=id+':'+part;detailCursors[key] ||= {1:''};const params=new URLSearchParams();const cursor=detailCursors[key][page];if(cursor)params.set('cursor',cursor);const result=await api('items/'+id+'/'+part+'?'+params);result.page=page;if(result.next_cursor)detailCursors[key][page+1]=result.next_cursor;
  const host=$('#detail-'+part);if(!host||$('#detail-content').dataset.itemId!==id)return;
  const pagination=part==='sync'?{...result.pagination,page}:result;if(part==='sync'&&result.pagination?.next_cursor)detailCursors[key][page+1]=result.pagination.next_cursor;
  host.innerHTML=(part==='files'?`<div class="file-list">${fileRows(result.items)}</div>`:part==='sync'?syncRows(result.nodes):historyRows(result.items))+detailPager(part,id,pagination);
 }catch(error){toast(error.message)}
}
async function detail(id){
 try{
  const r=await api('items/'+id),preview=rows.find(v=>v.id===id)?.preview_url;detailCursors[id+':files']={1:'',2:r.file_pagination?.next_cursor||''};detailCursors[id+':history']={1:'',2:r.history_pagination?.next_cursor||''};detailCursors[id+':sync']={1:'',2:r.sync?.pagination?.next_cursor||''};
  const history=historyRows(r.upload_history||[]);
  const syncNodes=syncRows(r.sync?.nodes||[]);
  $('#detail-content').dataset.itemId=id;
  $('#detail-content').innerHTML=`<div class="dialog-heading"><div><small>${labels[r.kind]}</small><h2>${esc(r.title)}</h2></div><button data-close="detail" class="icon-button">×</button></div>
  ${preview?`<div class="detail-cover"><img src="${esc(preview)}" alt=""></div>`:''}<p class="detail-summary">${esc(r.description||'暂无详细介绍')}</p>
  <div class="detail-tags">${r.tags.map(t=>`<span class="tag">${esc(t)}</span>`).join('')}</div>
  <h3>V3 拍摄能力</h3><dl class="upload-meta capability-meta">${capabilityRows(r)}</dl>
  <dl class="upload-meta"><div><dt>首次上传者</dt><dd>${esc(r.created_by_name||'系统迁入')}</dd></div><div><dt>上传时间</dt><dd>${esc(date(r.created_at))}</dd></div><div><dt>最近更新者</dt><dd>${esc(r.last_uploaded_by||r.created_by_name||'系统迁入')}</dd></div><div><dt>最近更新时间</dt><dd>${esc(date(r.updated_at))}</dd></div></dl>
  <details class="upload-history"><summary>各服务同步状态 · ${r.sync?.ready||0}/${r.sync?.expected||0}</summary><div><p class="dialog-copy">中央检索版本 ${r.search_index?.applied_revision||0} · Indexer ${r.search_index?.active_indexers||0}/${r.search_index?.expected_indexers||0}</p><div id="detail-sync">${syncNodes||'<p class="dialog-copy">服务尚未上报同步结果。</p>'}${detailPager("sync",id,{...r.sync?.pagination,page:1})}</div>${(r.sync?.reported||0)<(r.sync?.expected||0)?`<p class="readonly-note">还有 ${(r.sync.expected-r.sync.reported)} 个配置中的服务进程尚未上报。</p>`:''}</div></details>
  ${r.permission_hint?`<p class="readonly-note">${esc(r.permission_hint)}</p>`:''}<details class="upload-history"><summary>上传与更新记录</summary><div id="detail-history">${history}${detailPager("history",id,{...r.history_pagination,page:1})}</div></details>
  <h3>素材文件 <small>${r.file_count} 项 · ${bytes(r.size_bytes)}</small></h3><div id="detail-files"><div class="file-list">${fileRows(r.file_index)}</div>${detailPager("files",id,{...r.file_pagination,page:1})}</div>
  <div class="dialog-footer"><span>素材标识 ${esc(r.entity_id)}<br>版本 ${r.revision}</span><div>${deleteButton(r)} <a class="primary" href="./api/library/items/${encodeURIComponent(r.id)}/download" target="_blank" rel="noopener noreferrer">下载 ZIP ↧</a></div></div>`;
  if(!$('#detail').open)$('#detail').showModal();
 }catch(e){toast(e.message)}
}
async function upload(files){
 if(uploading)return;uploadRetry=[];$('#retry-upload').hidden=true;const all=[...files],list=all.filter(f=>f.name.toLowerCase().endsWith('.zip'));
 if(!list.length||list.length!==all.length){$('#upload-progress').textContent='本次尚未上传：'+all.filter(f=>!f.name.toLowerCase().endsWith('.zip')).map(f=>f.name).join('、')+' 不是 ZIP 素材包。请参考下方示例组织素材后压缩上传；普通图片、视频和音频请在工作台直接上传。';toast('请选择 ZIP 素材包');return}
 uploading=true;$('#upload-progress').textContent='准备上传…';$('#zip-file').disabled=true;
 for(let i=0;i<list.length;i++){
  const f=list[i];$('#upload-progress').textContent=`${i+1}/${list.length} · 正在上传并校验 ${f.name}（${bytes(f.size)}）`;
  try{uploadedItem=await api('uploads?filename='+encodeURIComponent(f.name),{method:'POST',headers:{'Content-Type':'application/zip'},body:f});toast(f.name+' 已入库')}
  catch(e){if(e.notAccepted){uploadRetry=list.slice(i);$('#retry-upload').hidden=false}$('#upload-progress').textContent=f.name+'：'+e.message+(e.notAccepted?'。未上传的文件已保留，可稍后点击继续上传。':'。请先在上传记录中核对本次结果，再按提示处理。');uploading=false;$('#zip-file').disabled=false;await load();return}
 }
 $('#upload-progress').textContent=`已完成 ${list.length} 个素材包的上传。元信息已入库，中央检索会在下一轮增量同步后出现。`;uploading=false;$('#zip-file').disabled=false;$('#zip-file').value='';
 state={kind:'',q:'',readiness:'',page:1,cursors:{1:''}};$('#search').value='';$('#readiness').value='';document.querySelectorAll('[data-kind]').forEach(b=>b.classList.toggle('active',b.dataset.kind===''));await load();if(uploadedItem?.id)await detail(uploadedItem.id);
}

const exampleNames={blueprint:'视频模板示例',character:'角色示例',squad:'小队示例',shared:'共享素材示例',platform:'适配规则示例'};
function exampleLinks(){return Object.entries(exampleNames).map(([kind,title])=>`<a href="./api/library/examples/${kind}/download" target="_blank" rel="noopener noreferrer" class="example-link">${title} ↓</a>`).join('')}
async function showUploads(page=1){
 try{
  const params=new URLSearchParams({page_size:recordPageSize,q:recordsQuery,mine:recordsMine});const cursor=recordCursors[page];if(cursor)params.set('cursor',cursor);const r=await api('uploads?'+params);r.page=page;if(r.next_cursor)recordCursors[page+1]=r.next_cursor;
  $('#upload-records-content').innerHTML=`<div class="dialog-heading"><h2>上传记录</h2><button data-close="upload-records" class="icon-button">×</button></div><p class="dialog-copy">校验结果会在上传时直接提示，并保留在这里。格式不符可下载对应示例包修改。</p><div class="record-tools"><input id="record-query" placeholder="按文件名前缀查找" value="${esc(recordsQuery)}"><select id="record-scope"><option value="mine" ${recordsMine?'selected':''}>我的上传</option><option value="all" ${!recordsMine?'selected':''}>全部上传</option></select><button class="secondary" data-record-search>查询</button></div><div class="example-links">${exampleLinks()}</div>`+
   (r.items.length?r.items.map(record=>`<article class="upload-record"><header><b>${esc(record.filename)}</b><span>${({completed:'上传成功',failed:'上传失败',receiving:'正在接收',validating:'正在校验',interrupted:'上传中断'})[record.status]||esc(record.status)}</span></header><small>${esc(record.actor_name)} · ${esc(date(record.created_at))} · ${bytes(record.size_bytes)}</small>${record.error?`<p class="record-error">${esc(record.error)}</p><div class="example-links">${exampleLinks()}</div>`:''}<small class="record-id">记录编号 ${esc(record.id)}</small>${record.item_id?`<button class="secondary" data-upload-item="${esc(record.item_id)}">查看素材 ↗</button>`:''}</article>`).join(''):`<p class="dialog-copy">${r.has_more?'本段暂未找到匹配记录，可以继续查找。':'本页没有符合条件的上传记录。'}</p>`)+
   `<div class="record-pages"><button class="secondary" data-record-page="${page-1}" ${page<=1?'disabled':''}>上一页</button><span>第 ${page} 页</span><button class="secondary" data-record-page="${page+1}" ${!r.has_more?'disabled':''}>${r.search_incomplete?'继续查找':'下一页'}</button></div>`;
  if(!$('#upload-records').open)$('#upload-records').showModal();
 }catch(e){toast(e.message)}
}
let syncPages={nodes:1,references:1,indexers:1},syncCursors={nodes:{1:''},references:{1:''},indexers:{1:''}};
async function showSync(page=1,referencesPage=1,indexersPage=1){
 try{
  const params=new URLSearchParams();const nodeCursor=syncCursors.nodes[page],refCursor=syncCursors.references[referencesPage],indexerCursor=syncCursors.indexers[indexersPage];if(nodeCursor)params.set('cursor',nodeCursor);if(refCursor)params.set('references_cursor',refCursor);if(indexerCursor)params.set('indexers_cursor',indexerCursor);
  const r=await api('sync-status?'+params),active=r.nodes.filter(n=>n.active===undefined||n.active);r.pagination.page=page;r.references_pagination.page=referencesPage;r.indexers_pagination.page=indexersPage;if(r.pagination.next_cursor)syncCursors.nodes[page+1]=r.pagination.next_cursor;if(r.references_pagination.next_cursor)syncCursors.references[referencesPage+1]=r.references_pagination.next_cursor;if(r.indexers_pagination.next_cursor)syncCursors.indexers[indexersPage+1]=r.indexers_pagination.next_cursor;
  const summary=Object.entries(r.expected||{}).map(([role,n])=>`<span>${roles[role]||esc(role)} <b>${r.active_counts?.[role]??active.filter(v=>v.service===role).length}/${n}</b></span>`).join('');
  const render=n=>`<div class="sync-node" data-service="${esc(n.service||'')}"><b>${roles[n.service]||'服务进程'} · PID ${n.pid||'—'} <span class="process-state">${!n.active?'未在线':({ready:'检查正常',pending:'素材变更正在同步',starting:'正在检查／同步',syncing:'正在检查／同步',skipped:'本轮顺延',error:'同步异常',stopped:'已停止'})[n.state]||'检查正常'}</span></b><small>${esc(n.node)}</small><br>独立素材版本 ${n.revision} · 最近检查 ${esc(date(n.checked_at||n.synced_at))}${n.error?'<p>'+esc(n.error)+'</p>':''}</div>`;
  const indexers=(r.indexers||[]).map(n=>`<div class="sync-node"><b>素材 Indexer · PID ${n.pid} · ${n.active?({leader:'正在同步',building:'正在重建基准',standby:'热备待命',error:'同步异常'})[n.state]||esc(n.state):'未在线'}</b><small>${esc(n.node)}</small><br>索引版本 ${n.applied_revision} · ${esc(n.active_collection||'尚无基准')} · 最近心跳 ${esc(date(n.heartbeat_at))}${n.error?'<p>'+esc(n.error)+'</p>':''}</div>`).join('');
  $('#sync-content').innerHTML=`<p class="dialog-copy">每个业务进程独立维护按需包缓存；中央 Milvus 索引由两个相同配置的 Indexer 竞争租约刷新。</p><div class="process-summary">${summary}<span>Indexer <b>${(r.indexers||[]).filter(n=>n.active).length}/${r.expected_indexers||0}</b></span></div><h3>索引刷新服务</h3>${indexers||'<p class="dialog-copy">Indexer 尚未上报。</p>'}<h3>业务服务</h3>`+(active.length?active.map(render).join(''):'<p class="dialog-copy">服务尚未上报同步结果。</p>')+(r.nodes.length>active.length?`<details><summary>历史进程（${r.nodes.length-active.length}）</summary>${r.nodes.filter(n=>!n.active).map(render).join('')}</details>`:'')+`<p class="dialog-copy">仍被任务引用的精确版本：${esc(Object.entries(r.task_references).map(([v,n])=>v+'（'+n+' 项）').join('、')||'无')}</p>`;
  syncPages={nodes:page,references:referencesPage,indexers:indexersPage};
  const pager=(info,part)=>!info||!(info.page>1||info.has_more)?'':`<div class="record-pages"><button class="secondary" data-sync-part="${part}" data-sync-page="${info.page-1}" ${info.page<=1?'disabled':''}>上一页</button><span>第 ${info.page} 页</span><button class="secondary" data-sync-part="${part}" data-sync-page="${info.page+1}" ${!info.has_more?'disabled':''}>下一页</button></div>`;
  $('#sync-content').innerHTML+=pager(r.indexers_pagination,'indexers')+pager(r.pagination,'nodes')+'<h3>版本引用分页</h3>'+pager(r.references_pagination,'references');
  if(!$('#sync').open)$('#sync').showModal();
 }catch(e){toast(e.message)}
}
document.addEventListener('click',async e=>{
 if(e.target.closest('#retry-upload')){await upload(uploadRetry);return}
 if(e.target.closest('[data-export-select]'))return;
 const detailButton=e.target.closest('[data-detail-page]');if(detailButton){await detailPage(detailButton.dataset.detailId,detailButton.dataset.detailPart,Number(detailButton.dataset.detailPage));return}
 const syncButton=e.target.closest('[data-sync-page]');if(syncButton){const page=Number(syncButton.dataset.syncPage);await showSync(syncButton.dataset.syncPart==='nodes'?page:syncPages.nodes,syncButton.dataset.syncPart==='references'?page:syncPages.references,syncButton.dataset.syncPart==='indexers'?page:syncPages.indexers);return}
 const close=e.target.closest('[data-close]');if(close){$('#'+close.dataset.close).close();return}
 if(e.target.closest('[data-record-search]')){recordsQuery=$('#record-query').value;recordsMine=$('#record-scope').value==='mine';recordCursors={1:''};showUploads(1);return}
 const recordPage=e.target.closest('[data-record-page]');if(recordPage){showUploads(Number(recordPage.dataset.recordPage));return}
 const recordItem=e.target.closest('[data-upload-item]');if(recordItem){detail(recordItem.dataset.uploadItem);return}
 const category=e.target.closest('[data-kind]');if(category){state.kind=category.dataset.kind;state.page=1;state.cursors={1:''};document.querySelectorAll('[data-kind]').forEach(b=>b.classList.toggle('active',b===category));load();return}
 if(e.target.closest('[data-download]'))return;
 const remove=e.target.closest('[data-delete]');if(remove){if(confirm('软删除这份素材？素材记录、文件和历史版本会保留，正在运行的任务不受影响。')){try{await api('items/'+remove.dataset.delete,{method:'DELETE'});$('#detail').close();toast('素材已软删除');load()}catch(error){toast(error.message)}}return}
 const item=e.target.closest('[data-item]');if(item){detail(item.dataset.item);return}
 const page=e.target.closest('[data-page]');if(page){state.page=Number(page.dataset.page);load()}
});
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.matches('[data-item]')&&!e.target.closest('[data-export-select]'))detail(e.target.dataset.item)});
const recordDialog=document.createElement('dialog');recordDialog.id='upload-records';recordDialog.innerHTML='<div id="upload-records-content"></div>';document.body.appendChild(recordDialog);
const actions=document.createElement('div');actions.className='hero-actions';const recordButton=document.createElement('button');recordButton.className='secondary';recordButton.textContent='上传记录';recordButton.onclick=()=>showUploads();$('#open-upload').parentNode.appendChild(actions);actions.append(recordButton,$('#open-upload'));
const exampleHelp=document.createElement('section');exampleHelp.className='example-help';exampleHelp.innerHTML='<strong>不知道怎么组织素材包？</strong><p>下载对应示例，按填写说明修改。普通图片、视频和音频请在创作工作台直接上传。</p><div class="example-links">'+exampleLinks()+'</div>';$('#upload-progress').after(exampleHelp);
$('#open-upload').onclick=()=>$('#upload').showModal();$('#zip-file').onchange=e=>upload(e.target.files);
$('#dropzone').ondragover=e=>e.preventDefault();$('#dropzone').ondrop=e=>{e.preventDefault();upload(e.dataTransfer.files)};
let debounce;$('#search').oninput=e=>{++generation;clearTimeout(debounce);state.q=e.target.value;state.page=1;state.cursors={1:''};debounce=setTimeout(load,250)};
$('#readiness').onchange=e=>{state.readiness=e.target.value;state.page=1;state.cursors={1:''};load()};$('#refresh').onclick=()=>bootstrapLibrary();$('#show-sync').onclick=()=>showSync();
async function bootstrapLibrary(){
 try{const response=await request('./api/limits',{cache:'no-store',signal:AbortSignal.timeout(30000)});if(response.ok){const limits=await response.json();pageSize=limits.pagination?.default_page_size || 24;recordPageSize=Math.min(10,limits.pagination?.max_page_size || 100);}}catch{}
 await load();
}
void bootstrapLibrary();
