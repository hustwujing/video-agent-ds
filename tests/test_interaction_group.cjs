// Offline state transitions only. No browser, network or storage service.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const storage = new Map();
const writes = [];
const ui = {crypto:webcrypto, localStorage:{
  getItem:key=>storage.get(key), setItem:(key,value)=>storage.set(key,value), removeItem:key=>storage.delete(key)},
  document:{addEventListener(){}}, window:{addEventListener(){}}, MutationObserver:class {observe(){}},
  renderStudioEvents(){}, syncLiveHistory:async()=>{}, S:{browser:{history_max_items:6},tabs:[]},
  BackendAdapter:{async respondInteraction(cid,id,body,proceed) {
    assert(proceed());
    writes.push({cid,id,body});
    if (writes.length===1) throw new Error('controlled timeout');
    return {id,status:'answered',revision:body.revision,response:{selected_ids:body.selected_ids}};
  }}};
const source = name=>fs.readFileSync(path.join(__dirname,'../frontend',name+'.js'),'utf8');
const studio = source('studio');
vm.runInNewContext(source('interactions')+'\n'+studio.slice(studio.indexOf('function pruneConversationMemory('),
  studio.indexOf('function reduceHistoryPage(')),ui);
const ids = ['1','2','3','4'].map(n=>n.repeat(32)), group='a'.repeat(32);
const entries = ids.map((id,i)=>({id,title:'问题'+i,status:'pending',revision:1,
  gate_type:'clarify_choice',media_modality:'text',selection_mode:'single',options:[{id:'a'},{id:'b'}]}));
const grouped = entries.map(card=>({...card,question_group:group,member_ids:ids}));
function tab() {
  const t={id:'f'.repeat(32),interactions:new Map(),interactionDrafts:new Map(),history:[],
    pendingTurns:new Set(),jobs:new Map(),pendingGates:[]};
  ui.S.tabs=[t];
  return t;
}
const show=(t,card,seq)=>ui.applyInteractionEvent(t,{seq,kind:'interaction.required',payload:card});
const update=(t,payload,seq)=>ui.applyInteractionEvent(t,{seq,kind:'interaction.updated',payload});
(async()=>{
  let t=tab();
  show(t,entries[0],1);
  await ui.interactionAction('interactionPick',ids[0]+'|1',t);
  await ui.interactionAction('interactionConfirm',ids[0],t);
  const original=writes[0].body;
  update(t,{id:ids[0],status:'pending',revision:1,question_group:group,member_ids:ids},2);
  for (let n=1;n<4;n++) {
    show(t,grouped[n],n+2);
    await ui.interactionAction('interactionPick',ids[n]+'|'+(n%2),t);
  }
  assert.equal(writes.length,1);
  t=tab();
  for (const c of grouped) show(t,c,8);
  assert.deepEqual(ui.interactionDraft(t,grouped[0]).pending,original);
  for (let n=1;n<4;n++) assert.equal(ui.interactionDraft(t,grouped[n]).selected[0],n%2?'b':'a');
  for(let n=0;n<12;n++) t.history.push({kind:'receipt',id:n,eventSeq:9+n});
  ui.pruneConversationMemory(t);
  assert.equal(t.history.length,6);
  assert.deepEqual(t.history.filter(x=>x.kind==='interaction').map(x=>x.gateId),ids);
  assert.deepEqual(t.history.slice(-2).map(x=>x.id),[10,11]);
  assert.equal(t.historyFirstSeq,19);
  assert.equal(t.historyHasEarlier,true);
  await ui.interactionAction('interactionConfirm',ids[3],t);
  await ui.interactionAction('interactionRetry',ids[0],t);
  assert.deepEqual(writes[2].body,original);
  assert.equal(storage.size,2,'resolving one request must only clear its own draft');
  show(t,grouped[0],8);
  assert.equal(t.interactions.get(ids[0]).status,'answered');
  update(t,{id:ids[1],revision:1,status:'superseded'},9);
  await ui.interactionAction('interactionConfirm',ids[1],t);
  assert.equal(writes.length,3);
  t.historyView={interactions:t.interactions};
  await ui.interactionAction('interactionConfirm',ids[2],t);
  assert.equal(writes.length,3,'read-only history cannot submit');
  t.historyView=null;
  await ui.interactionAction('interactionConfirm',ids[2],t);
  assert.deepEqual(writes.map(item=>item.id),[ids[0],ids[3],ids[0],ids[2]]);
  assert.equal(new Set(writes.map(item=>item.body.request_id)).size,3);
  // A response can win the race against the event announcing the group.
  t=tab();
  show(t,{...entries[0],status:'answered',response:{selected_ids:['b']}},1);
  update(t,{id:ids[0],status:'pending',revision:1,question_group:group,member_ids:ids.slice(0,2)},2);
  const answer=t.interactions.get(ids[0]);
  assert.equal(answer.status,'answered');
  assert.equal(answer.response.selected_ids[0],'b');
  assert.equal(answer.question_group,group);
  show(t,{...grouped[1],member_ids:ids.slice(0,2)},3);
  update(t,{id:ids[0],status:'pending',revision:1,question_group:group,member_ids:ids},4);
  assert.deepEqual(t.interactions.get(ids[1]).member_ids,ids);
  assert.equal(t.interactions.get(ids[1]).status,'pending');
  console.log('PASS: independent card drafts, one original retry, bounded history and closed cards');
})().catch(error=>{console.error(error);process.exitCode=1;});

const replyUi = {esc:String, taskClock:()=>'', fmtClock:()=>''};
vm.runInNewContext(studio.slice(studio.indexOf('function renderMessageStatus('),
  studio.indexOf('function attachmentPreviewKind(')), replyUi);
const statusRow = {delivery:'running',stage:'正在调整方案',activeTurnId:'b'};
assert.match(replyUi.renderMessageStatus(statusRow), /class="spin"/);
statusRow.replied = true;
assert.match(replyUi.renderMessageStatus(statusRow), /已回复 · 正在调整方案/);
assert.doesNotMatch(replyUi.renderMessageStatus(statusRow), /class="spin"/);
assert.match(replyUi.renderMessageStatus({...statusRow,stageDone:true}), /仍在处理后续步骤/);
assert.equal(replyUi.renderMessageStatus({...statusRow,delivery:'done'}),'');
