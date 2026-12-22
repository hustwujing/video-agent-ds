// Chromium with controlled same-origin HTTP. No real files or external storage.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const http = require('node:http');
// Exercise the production switch with actual File slices and controlled same-origin replies.
async function checkParts(browser, base, cid, other) {
  const page = await browser.newPage({viewport:{width:375,height:740},serviceWorkers:'block'});
  page.setDefaultTimeout(9000);
  const partSize=8388608, runs=[], errors=[], messages=[];
  await page.context().addCookies([{name:'test_login',value:'fixture',url:base.origin,httpOnly:true}]);
  page.on('pageerror',()=>errors.push('page error'));
  const assetPath='/api/conversations/'+cid+'/assets';
  const boss='https://boss-upload.invalid';
  await page.context().addCookies([{name:'private', value:'fixture', url:boss, secure:true,sameSite:'None'}]);
  const last=()=>runs.at(-1);
  let unblock;
  const pause=()=>new Promise(resolve=>{unblock=resolve;});
  const deny=route=>{errors.push('unexpected transfer');return route.abort();};
  await page.route('**/*',async route=>{
    const req=route.request(), url=new URL(req.url()), path=url.pathname;
    if(url.origin===boss) {
      const headers={'Access-Control-Allow-Origin':base.origin,'Access-Control-Allow-Methods':'PUT'};
      if(req.method()==='OPTIONS')return route.fulfill({status:204,headers});
      const requestHeaders=await req.allHeaders(),run=last(),part=Number(url.searchParams.get('partNumber'));
      if(req.method()!=='PUT' || requestHeaders.cookie || requestHeaders.referer || requestHeaders.authorization ||
         path!=='/fixture/'+run.id || !url.searchParams.has('fixtureSignature'))return deny(route);
      run.parts.push(part);
      const size=Math.min(partSize,run.size-partSize*(part-1));
      const bytes=req.postDataBuffer();
      if(!bytes || bytes.length!==size || !bytes.equals(Buffer.alloc(size,part===1?42:43)))return deny(route);
      if(run.name==='multi' && run.parts.length===2){await pause();return route.abort();}
      if(run.name==='cancel' || run.name==='revision')await pause();
      if(run.name==='redirect')return route.fulfill({status:307,headers:{...headers,location:base.origin+'/api/rejected'}});
      if(run.name==='put-failed')return route.fulfill({status:204,headers});
      run.received.push(part);
      if(['lost','duplicate','invalid-number','wrong-id','expired'].includes(run.name))return route.abort();
      return route.fulfill({status:200,headers});
    }
    if(url.origin!==base.origin) return deny(route);
    if(!path.includes('/api/')) return route.continue();
    const reply=(json,status=200)=>route.fulfill({status,json});
    if(path.endsWith('/limits')) return reply({direct_upload:true,boss_origin:boss,max_input_files:3,browser:{idle_poll_ms:60000}});
    if(path.endsWith('/conversations')) return reply([{id:cid},{id:other}]);
    if(path.endsWith('/history')) return reply({events:[],more:false,cursor:0});
    if(path.endsWith('/activity')) return reply({running:false,queued:false,cursor:0});
    if(path.endsWith('/messages')){
      messages.push(req.postDataJSON());
      return reply({turn_id:'c'.repeat(32)},202);
    }
    if(!path.includes('/assets') && req.method()==='GET') return reply({});
    if(req.method()!=='POST' || !((await req.allHeaders()).cookie||'').includes('test_login=fixture'))return deny(route);
    if(path===assetPath+'/prepare'){
      const {name,size}=req.postDataJSON();
      const id=(runs.length+1).toString(16).padStart(32,'0');
      const run={name,size,id,parts:[],received:[],commits:0,checks:0,aborts:0};
      runs.push(run);
      const parts=Array.from({length:Math.ceil(size/partSize)},(_,i)=>({
        url:boss+'/fixture/'+id+'?partNumber='+(i+1)+'&fixtureSignature=synthetic',
        headers:{},part_number:i+1,size:Math.min(partSize,size-i*partSize)}));
      const plan={id,part_size:partSize,expires_at:Math.floor(Date.now()/1000)+300,parts};
      if(name==='cross')parts[0].url=parts[0].url.replace(boss,boss+'.other.invalid');
      if(name==='oversize')parts[0].url+='a'.repeat(8192);
      if(name==='wrong-size')plan.part_size--;
      if(name==='bad-expiry')plan.expires_at=1;
      if(name==='bad-id')plan.id=id+'x';
      if(name==='bad-part')parts[0].part_number=0;
      if(name==='bad-bytes')parts[0].size--;
      if(name==='extra')parts[0].headers.Authorization='forbidden';
      if(name==='busy')return reply({detail:parts[0].url},503);
      return reply(plan,name==='status'?200:201);
    }
    const {id}=req.postDataJSON(),run=runs.find(row=>row.id===id);
    if(!run)return deny(route);
    if(path===assetPath+'/abort'){
      run.aborts++;
      return reply({id,cancelled:true});
    }
    if(path===assetPath+'/status'){
      run.checks++;
      if(run.name==='expired')return reply({},410);
      if(run.name==='duplicate')return reply({id,received:[1,1]});
      if(run.name==='invalid-number')return reply({id,received:[0]});
      return reply({id:run.name==='wrong-id'?cid:id,received:run.received});
    }
    if(path===assetPath+'/commit'){
      run.commits++;
      if(['empty','card'].includes(run.name) && run.commits===1)return route.abort();
      const returned=run.name==='mismatch'?'b'.repeat(32):id;
      return reply({id:returned,name:returned+'-'+run.name},201);
    }
    return deny(route);
  });
  await page.goto(base.href+'?conversation='+cid);
  await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  const picker=page.locator('#file-picker'), retry=page.locator('[data-a=uploadRetry]');
  const remove=page.locator('[data-a=uploadRemove]'), alert=page.locator('.upload-item [role=alert]');
  const send=page.locator('#message [type=submit]'), input=page.locator('#text');
  const file=(name,size=16)=>({name,mimeType:'application/octet-stream',buffer:Buffer.alloc(size,42)});
  const done=count=>page.waitForFunction(n=>!activeTab().uploading && activeTab().stagedUploads.length===n,count);
  const checkPrivate=async()=>assert(!await page.evaluate(()=>/fixtureSignature|partNumber=/.test(
    document.body.innerText+JSON.stringify(localStorage)+JSON.stringify(sessionStorage)+JSON.stringify(activeTab().uploadQueue))));
  await input.fill('保留草稿');
  const waiting=page.waitForRequest(req=>new URL(req.url()).searchParams.get('partNumber')==='2');
  await picker.setInputFiles([{...file('multi'),buffer:Buffer.concat([Buffer.alloc(partSize,42),Buffer.alloc(32,43)])},file('next')]);
  await waiting;
  assert(await send.isDisabled());
  await page.getByText('上传中 99%',{exact:true}).waitFor();
  await page.evaluate(id=>BackendAdapter.switchConversation(id),other);
  unblock();
  await page.waitForFunction(id=>S.tabs.some(tab=>tab.id===id && !tab.uploading),cid);
  assert(await send.isEnabled());
  await page.evaluate(id=>BackendAdapter.switchConversation(id),cid);
  await retry.waitFor();
  await page.evaluate(()=>{for(const event of ['online','focus'])window.dispatchEvent(new Event(event));});
  assert.equal(await input.inputValue(),'保留草稿');
  await input.press('Enter');
  assert.equal(messages.length,0);
  assert.deepEqual(last().parts,[1,2]);
  await checkPrivate();
  await retry.click();
  await done(2);
  assert.equal(runs.length,2);
  assert.deepEqual(runs[0].parts,[1,2,2]);
  assert.equal(runs[0].checks,1);
  assert.deepEqual(last().parts,[1]);
  await picker.setInputFiles(file('empty',0));
  await retry.waitFor();
  assert.equal(last().size,0);
  assert.deepEqual(last().parts,[]);
  await checkPrivate();
  assert.equal(last().commits,1);
  await retry.click();
  await done(3);
  assert.deepEqual(last().parts,[]);
  assert.equal(last().checks,1);
  assert.equal(last().commits,2);
  assert.equal(runs.length,3);
  await send.click();
  await done(0);
  assert.equal(messages.length,1);
  assert.deepEqual(messages[0].asset_ids,runs.map(run=>run.id));
  const firstPart=()=>page.waitForRequest(req=>new URL(req.url()).searchParams.get('partNumber')==='1');
  const cancelled=firstPart();
  await picker.setInputFiles(file('cancel'));
  await cancelled;
  const aborted=page.waitForResponse(res=>res.url().endsWith('/assets/abort'));
  await remove.click();
  await aborted;
  assert.equal(last().aborts,1);
  unblock();
  await done(0);
  assert.deepEqual(last().parts,[1]);
  const invalid=['cross','extra','oversize','wrong-size','bad-expiry','bad-id','busy','status','bad-part','bad-bytes'];
  for(const name of [...invalid,'redirect','put-failed','mismatch','duplicate','invalid-number','wrong-id','expired']){
    await picker.setInputFiles(file(name));
    await alert.waitFor();
    assert.equal(last().name,name);
    await checkPrivate();
    assert(await send.isDisabled());
    if(invalid.includes(name))assert.deepEqual(last().parts,[]);
    if(['duplicate','invalid-number','wrong-id','expired'].includes(name)){
      await retry.click();
      await alert.waitFor();
      assert.equal(last().commits,0);
      assert.equal(last().checks,1);
      assert.deepEqual(last().parts,[1]);
      if(name==='expired')assert.equal(await retry.count(),0);
    }
    await remove.click();
    await done(0);
  }
  const card={id:'d'.repeat(32),status:'pending',title:'修改要求',schema:'ask_user/v1',
    gate_type:'reference_select',media_modality:'image',selection_mode:'single',allow_custom:true,
    allow_upload:true,options:[{id:'one',label:'选项',media:[]}]};
  const revision=n=>page.evaluate(({card,n})=>applyStudioEvent(activeTab(),
    {seq:n,kind:'interaction.required',payload:{...card,revision:n}}),{card,n});
  await revision(1);
  const custom=page.locator('[data-interaction-upload]');
  await custom.setInputFiles(file('card'));
  await page.locator('[data-a=interactionUploadRetry]').click();
  await page.waitForFunction(id=>activeTab().interactionDrafts.get(id).assets.length===1,card.id);
  assert.deepEqual(last().parts,[1]);
  assert.equal(last().commits,2);
  await checkPrivate();
  const pending=firstPart();
  await custom.setInputFiles(file('revision'));
  await pending;
  const revoked=page.waitForResponse(res=>res.url().endsWith('/assets/abort'));
  await revision(2);
  await revoked;
  assert.equal(last().aborts,1);
  unblock();
  await page.waitForFunction(id=>!activeTab().interactionDrafts.get(id).uploading,card.id);
  await picker.setInputFiles(file('lost'));
  await retry.click();
  await done(1);
  assert.deepEqual(runs.at(-2).parts,[1]);
  assert.equal(runs.at(-2).commits,0);
  assert.deepEqual(last().parts,[1]);
  assert.equal(last().checks,1);
  assert.equal(last().commits,1);
  assert.equal(new Set(runs.map(row=>row.name)).size,runs.length);
  assert(runs.every(row=>row.aborts<=1));
  assert.deepEqual(errors,[]);
  await page.close();
  return runs.length;
}

(async () => {
  const finish = require('./browser_contract_trace.cjs').begin('check_attachment_upload.cjs','chromium.attachment_upload');
  const base = new URL(process.env.TEST_BASE);
  assert.equal(base.hostname,'127.0.0.1');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
  // Browser upload events do not fire on a synthesized route.fulfill reply.
  // Let Chromium send the first raw body to an owned, bounded HTTP endpoint.
  let receive, acknowledge;
  const received=new Promise(resolve=>{receive=resolve;});
  const server=http.createServer({maxHeaderSize:4096},(req,res)=>{
    if(req.method!=='POST' || req.url!=='/fixture' || req.headers['content-length']!=='20000') {
      res.writeHead(400).end();return;
    }
    const chunks=[];
    req.on('data',chunk=>chunks.push(chunk));
    req.on('end',()=>{
      acknowledge=()=>res.writeHead(201,{'Content-Type':'application/json'}).end(JSON.stringify({id:'1'.repeat(32),name:'1'.repeat(32)+'-原片.mp4'}));
      receive(Buffer.concat(chunks));
    });
  });
  server.maxConnections=2;server.requestTimeout=5000;server.setTimeout(7000,socket=>socket.destroy());
  try {
    await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
    const page = await browser.newPage({viewport:{width:375,height:740},serviceWorkers:'block'});
    page.setDefaultTimeout(6000);
    const cid='a'.repeat(32), other='b'.repeat(32), ref='c'.repeat(32), errors=[], files=[], messages=[];
    const first='1'.repeat(32), second='2'.repeat(32);
    const file=name=>({name,mimeType:'video/mp4',buffer:Buffer.alloc(20000,42)});
    let unblock, block = new Promise(resolve => { unblock=resolve; });
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url()), path=url.pathname;
      if(url.origin!==base.origin || req.method()==='PUT' || path.includes('/assets/uploads')) {
        errors.push('unexpected destination or upload protocol');
        return route.abort();
      }
      if(!path.includes('/api/')) return route.continue();
      let json={};
      // A standalone test server has no BOSS credentials.
      if(path.endsWith('/limits')) json={direct_upload:false,max_input_files:3,browser:{idle_poll_ms:60000}};
      if(path.endsWith('/conversations')) json=[{id:cid},{id:other}];
      if(path.endsWith('/history')) json={events:[],more:false,cursor:0};
      if(path.endsWith('/activity')) json={running:false,queued:false,cursor:0};
      if(path.endsWith('/assets')) {
        assert.equal(req.method(),'POST');
        assert.equal(path,'/api/conversations/'+cid+'/assets');
        const name=url.searchParams.get('name');
        files.push(name);
        if(name==='原片.mp4' || name==='第二段 & #.mp4') {
          assert.equal(req.headers()['content-type'],'video/mp4');
          assert(req.postDataBuffer().equals(file(name).buffer));
          if(name==='原片.mp4')return route.continue({url:'http://127.0.0.1:'+server.address().port+'/fixture'});
          return route.fulfill({status:201,json:{id:second,name:second+'-'+name}});
        }
        if(name==='断线.mp4'){await block;return route.abort('failed');}
        if(name==='cancel.mp4' || name==='old-revision.mp4'){
          await block;
          return route.fulfill({status:201,json:{id:'3'.repeat(32),name:'3'.repeat(32)+'-'+name}});
        }
        if(name==='<clip>.mp4' || name==='lost.bin')return route.abort('failed');
        if(name==='expired.mp4')return route.fulfill({status:401,headers:{'X-Auth-Reason':'session_expired','X-Trace-Id':ref}});
        if(name==='denied.mp4')return route.fulfill({status:403,body:'PRIVATE',headers:{'X-Trace-Id':ref}});
        if(name==='busy.mp4')return route.fulfill({status:503,headers:{'Retry-After':'1'},json:{
          waiting:true,error:{message:'上传请求未受理',reference:ref,phase:'admission',side_effect_state:'none',retryable:true}}});
        if(name==='wrong-status.mp4')return route.fulfill({status:200,json:{id:first,name:first+'-'+name},headers:{'X-Trace-Id':ref}});
        if(name==='bad-id.mp4')return route.fulfill({status:201,json:{id:'PRIVATE'},headers:{'X-Trace-Id':ref}});
        if(name==='bad-name.mp4')return route.fulfill({status:201,json:{id:first,name:second+'-PRIVATE'},headers:{'X-Trace-Id':ref}});
        if(name==='empty.mp4')return route.fulfill({status:201,body:'',headers:{'X-Trace-Id':ref}});
        throw Error('unexpected attachment');
      }
      if(path.endsWith('/messages')) {
        messages.push(req.postDataJSON());
        return route.fulfill({status:202,json:{turn_id:ref}});
      }
      return route.fulfill({json});
    });
    await page.goto(base.href+'?conversation='+cid);
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    const send=page.locator('#message [type=submit]'), input=page.locator('#text');
    const picker=page.locator('#file-picker'), remove=page.locator('[data-a=uploadRemove]');
    const alert=page.locator('.upload-item [role=alert]');
    await input.fill('看看原片');
    await page.evaluate(()=>{
      window.savedText=document.activeElement;
      window.phases=[];
      const observe=new MutationObserver(records=>{
        for(const change of records)if(change.target.matches?.('.upload-phase'))
          for(const node of change.addedNodes)phases.push(node.textContent);
      });
      observe.observe(document.querySelector('#compose'),{subtree:true,childList:true});
    });
    await picker.setInputFiles(['原片.mp4','断线.mp4','第二段 & #.mp4'].map(file));
    await page.getByText('等待上传回执',{exact:true}).waitFor();
    assert(await send.isDisabled());
    assert(await page.evaluate(()=>activeTab().stagedUploads.length===0));
    let timer;
    try {
      const body=await Promise.race([received,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('missing upload')),5000);})]);
      assert(body.equals(file('原片.mp4').buffer));
    } finally {clearTimeout(timer);}
    acknowledge();
    await page.waitForFunction(()=>activeTab().stagedUploads.length===1);
    assert(await send.isDisabled());
    assert.match(await page.locator('#compose').innerText(),/第二段 & #.mp4/);
    await input.press('Enter');
    assert(await page.evaluate(()=>document.activeElement===savedText));
    await page.evaluate(id=>BackendAdapter.switchConversation(id),other);
    await page.evaluate(id=>mergeConversationPage({items:[{id}],page:2}),other);
    unblock();
    await page.waitForFunction(id=>S.tabs.some(tab=>tab.id===id && !tab.uploading),cid);
    assert(await send.isEnabled());
    assert(!/原片.mp4/.test(await page.locator('#compose').innerText()));
    await page.evaluate(id=>BackendAdapter.switchConversation(id),cid);
    await alert.waitFor();
    assert.match(await alert.innerText(),/请先到对话文件核对/);
    assert(await send.isDisabled());
    await input.press('Enter');
    assert.deepEqual(messages,[]);
    assert.equal(await input.inputValue(),'看看原片');
    await page.evaluate(()=>{window.dispatchEvent(new Event('online'));window.dispatchEvent(new Event('focus'));});
    assert.equal(await page.locator('[data-a=uploadRetry]').count(),0);
    assert.deepEqual(files,['原片.mp4','断线.mp4']);
    await remove.first().click();
    await page.waitForFunction(()=>activeTab().stagedUploads.length===2 && !activeTab().uploading);
    assert.match(await page.locator('#compose').innerText(),/已上传.*发送/);
    assert(await send.isEnabled());
    const phases=await page.evaluate(()=>window.phases);
    assert(phases.includes('等待上传回执') && phases.includes('上传中 100%'),JSON.stringify(phases));
    await send.click();
    await page.waitForFunction(()=>!activeTab().stagedUploads.length);
    assert.equal(messages.length,1);
    assert.deepEqual(messages[0].asset_ids,[first,second]);
    assert.equal(messages[0].text,'看看原片');
    block = new Promise(resolve=>{unblock=resolve;});
    const putting = page.waitForRequest(req=>new URL(req.url()).searchParams.get('name')==='cancel.mp4');
    await picker.setInputFiles(file('cancel.mp4'));
    await putting;
    assert(await page.evaluate(()=>!window.dispatchEvent(new Event('beforeunload',{cancelable:true}))));
    await remove.click();
    unblock();
    await page.waitForFunction(()=>!activeTab().uploading);
    assert(await page.evaluate(()=>window.dispatchEvent(new Event('beforeunload',{cancelable:true}))));
    await page.evaluate(()=>{
      const data=new DataTransfer();
      data.items.add(new File(['content'],'<clip>.mp4'));
      document.querySelector('#text').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true}));
    });
    await alert.waitFor();
    assert(await send.isDisabled());
    assert.equal(await page.locator('.upload-name').innerText(),'<clip>.mp4');
    assert.match(await alert.innerText(),/请先到对话文件核对/);
    await remove.click();
    const failures=['busy.mp4','denied.mp4','wrong-status.mp4','bad-id.mp4','bad-name.mp4','empty.mp4'];
    for(const name of failures){
      await picker.setInputFiles(file(name));
      await alert.filter({hasText:ref}).waitFor();
      assert.equal(await page.locator('[data-a=uploadRetry]').count(),0);
      assert.doesNotMatch(await alert.innerText(),/PRIVATE|已上传|请重试/);
      assert.match(await alert.innerText(),name==='busy.mp4'?/未受理.*请移除/:/请先到对话文件核对/);
      assert(await send.isDisabled());
      await remove.click();
    }
    assert(await send.isEnabled());
    assert(await page.evaluate(()=>!activeTab().stagedUploads.length));
    // Custom feedback must not resend a lost upload or accept a previous revision's result.
    const card={id:'e'.repeat(32),status:'pending',title:'修改要求',schema:'ask_user/v1',
      gate_type:'reference_select',media_modality:'image',selection_mode:'single',allow_custom:true,
      allow_upload:true,options:[{id:'one',label:'选项',media:[]}]};
    const revision=n=>page.evaluate(({card,n})=>applyStudioEvent(activeTab(),
      {seq:n,kind:'interaction.required',payload:{...card,revision:n}}),{card,n});
    await revision(1);
    const custom=page.locator('[data-interaction-upload]'), submit=page.locator('[data-a=interactionCustom]');
    await custom.setInputFiles({name:'lost.bin',mimeType:'application/octet-stream',buffer:Buffer.from([0,255])});
    await alert.filter({hasText:'请先到对话文件核对'}).waitFor();
    assert(await submit.isDisabled());
    assert.equal(await page.locator('[data-a=interactionUploadRetry]').count(),0);
    await page.locator('[data-a=interactionUploadRemove]').click();
    assert(await submit.isEnabled());
    block=new Promise(resolve=>{unblock=resolve;});
    const old=page.waitForRequest(req=>new URL(req.url()).searchParams.get('name')==='old-revision.mp4');
    await custom.setInputFiles(file('old-revision.mp4'));
    await old;
    assert(await submit.isDisabled());
    await revision(2);
    unblock();
    await page.waitForFunction(id=>!activeTab().interactionDrafts.get(id).uploading,card.id);
    assert(await page.evaluate(id=>!activeTab().interactionDrafts.get(id).assets.length,card.id));
    assert(await submit.isEnabled());
    assert(!await page.evaluate(()=>/lost\.bin|old-revision\.mp4/.test(JSON.stringify(localStorage))));
    await picker.setInputFiles(file('expired.mp4'));
    await page.waitForURL('**/login.html?**');
    await page.locator('#login .error').filter({hasText:'登录已过期'}).waitFor();
    assert((await page.locator('#login .error').innerText()).includes(ref));
    const multipartCount=await checkParts(browser,base,cid,other);
    finish({
      route(){
        assert.deepEqual(errors,[]);
        assert.deepEqual(files,['原片.mp4','断线.mp4','第二段 & #.mp4','cancel.mp4','<clip>.mp4',...failures,'lost.bin','old-revision.mp4','expired.mp4']);
        return files.length+multipartCount;
      },
      unique(){
        assert.equal(messages.length,1);
        assert.equal(new Set(files).size,files.length);
        return messages.length;
      },
      identity(){
        assert.deepEqual(messages[0].asset_ids,[first,second]);
        return messages[0].asset_ids.length;
      }
    });
    console.log('PASS BOSS multipart, reconciliation, standalone same-origin attachment upload, blocked submit, tab isolation, no replay, ordered send and cancellation');
  } finally {
    server.closeAllConnections();
    await new Promise(resolve=>server.close(resolve));
    await browser.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
