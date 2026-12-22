// Chromium with controlled same-origin HTTP. No real files or external storage.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const http = require('node:http');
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
      // A stale server flag must not select any alternate upload route.
      if(path.endsWith('/limits')) json={direct_upload:true,max_input_files:3,browser:{idle_poll_ms:60000}};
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
    finish({
      route(){
        assert.deepEqual(errors,[]);
        assert.deepEqual(files,['原片.mp4','断线.mp4','第二段 & #.mp4','cancel.mp4','<clip>.mp4',...failures,'lost.bin','old-revision.mp4','expired.mp4']);
        return files.length;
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
    console.log('PASS same-origin attachment upload, blocked submit, tab isolation, no replay, ordered send and cancellation');
  } finally {
    server.closeAllConnections();
    await new Promise(resolve=>server.close(resolve));
    await browser.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
