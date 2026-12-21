// Chromium + controlled HTTP failures. Run against a local frontend with TEST_BASE.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
(async () => {
  const finish = require('./browser_contract_trace.cjs').begin('check_attachment_upload.cjs','chromium.attachment_upload');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page = await browser.newPage({viewport:{width:375,height:740}});
    page.setDefaultTimeout(6000);
    const cid='a'.repeat(32), other='b'.repeat(32), errors=[], puts=[], completions=[], messages=[];
    let rawPosts=0, tickets=0, unblock, block = new Promise(resolve => { unblock=resolve; });
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/api/**',async route=>{
      const req=route.request(), path=new URL(req.url()).pathname;
      let json={};
      if(path.endsWith('/limits')) json={direct_upload:true,max_input_files:3,browser:{idle_poll_ms:60000}};
      if(path.endsWith('/conversations')) json=[{id:cid},{id:other}];
      if(path.endsWith('/history')) json={events:[],more:false,cursor:0};
      if(path.endsWith('/activity')) json={running:false,queued:false,cursor:0};
      if(path.endsWith('/uploads')) {
        const id=String(++tickets).padStart(32,'0');
        json={id,url:new URL('./api/put/'+id+'?secret=never-persist',req.url()).href,headers:{'If-None-Match':'*'}};
      }
      if(path.endsWith('/assets')) {
        rawPosts++;
        return route.abort('failed');
      }
      if(req.method()==='PUT') {
        puts.push(path.split('/').pop());
        assert.equal(req.headers()['if-none-match'],'*');
        if(puts.length===1) { await block; return route.abort('failed'); }
        if(puts.length===4) await block;
        if(puts.length===2) return route.fulfill({status:412});
      }
      if(path.endsWith('/complete')) {
        const id=path.split('/').at(-2); completions.push(id);
        if(completions.length===1) return route.abort('failed');
        json={id,media_type:'video/mp4'};
      }
      if(path.endsWith('/messages')) {
        messages.push(req.postDataJSON());
        return route.fulfill({status:202,json:{turn_id:'c'.repeat(32)}});
      }
      return route.fulfill({status:path.endsWith('/uploads')?201:200,json});
    });
    await page.goto(process.env.TEST_BASE+'?conversation='+cid);
    await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
    const file=name=>({name,mimeType:'video/mp4',buffer:Buffer.alloc(20000)});
    const send=page.locator('#message [type=submit]'), input=page.locator('#text');
    await input.fill('看看原片');
    await page.evaluate(()=>window.savedText=document.activeElement);
    await page.locator('#file-picker').setInputFiles([file('原片.mp4'),file('第二段.mp4')]);
    await page.getByText('原片.mp4',{exact:true}).waitFor();
    assert(await send.isDisabled());
    assert.match(await page.locator('#compose').innerText(),/第二段.mp4/);
    await input.press('Enter');
    assert(await page.evaluate(()=>document.activeElement===savedText));
    await page.evaluate(id=>BackendAdapter.switchConversation(id),other);
    await page.evaluate(id=>mergeConversationPage({items:[{id}],page:2}),other);
    unblock();
    await page.waitForFunction(id=>S.tabs.some(tab=>tab.id===id && !tab.uploading),cid);
    assert(!await send.isDisabled());
    assert(!/原片.mp4/.test(await page.locator('#compose').innerText()));
    await page.evaluate(id=>BackendAdapter.switchConversation(id),cid);
    const retry=page.getByRole('button',{name:'重试',exact:true});
    await retry.waitFor();
    assert(await send.isDisabled());
    await input.press('Enter');
    assert.deepEqual(messages,[]);
    assert.equal(await input.inputValue(),'看看原片');
    assert(!await page.evaluate(()=>JSON.stringify(localStorage).includes('never-persist')));
    await retry.click();
    await page.waitForFunction(()=>!activeTab().uploading);
    assert.match(await page.locator('#compose').innerText(),/确认/);
    assert.equal(tickets,1);
    await retry.click();
    await page.waitForFunction(()=>activeTab().stagedUploads.length===2);
    assert.equal(tickets,2);
    assert.deepEqual(puts,[completions[0],completions[0],completions[2]]);
    assert.deepEqual(completions.slice(0,2),[puts[0],puts[0]]);
    assert.match(await page.locator('#compose').innerText(),/已上传.*发送/);
    assert(await send.isEnabled());
    await send.click();
    await page.waitForFunction(()=>!activeTab().stagedUploads.length);
    assert.equal(messages.length,1);
    assert.deepEqual(messages[0].asset_ids,[puts[0],puts[2]]);
    assert.equal(messages[0].text,'看看原片');
    block = new Promise(resolve=>{unblock=resolve;});
    const putting = page.waitForRequest(req=>req.method()==='PUT');
    await page.locator('#file-picker').setInputFiles(file('cancel.mp4'));
    await putting;
    assert(await page.evaluate(()=>!window.dispatchEvent(new Event('beforeunload',{cancelable:true}))));
    await page.locator('[data-a=uploadRemove]').click();
    unblock();
    await page.waitForFunction(()=>!activeTab().uploading);
    assert(await page.evaluate(()=>window.dispatchEvent(new Event('beforeunload',{cancelable:true}))));
    await page.evaluate(()=>{S.directUpload=false;});
    await page.evaluate(()=>{
      const data=new DataTransfer();
      data.items.add(new File(['content'],'<clip>.mp4'));
      document.querySelector('#text').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true}));
    });
    await page.locator('.upload-item [role=alert]').waitFor();
    assert(await send.isDisabled());
    assert.equal(await retry.count(),0);
    assert.equal(await page.locator('.upload-name').innerText(),'<clip>.mp4');
    assert.match(await page.locator('.upload-item').innerText(),/请先到对话文件核对/);
    await page.locator('[data-a=uploadRemove]').click();
    assert(await send.isEnabled());
    await page.evaluate(()=>{S.directUpload=true;});
    for(const [status,retryable] of [[503,false],[403,true]]){
      await page.route('**/assets/uploads',route=>route.fulfill({status,json:{error:{
        message:'上传校验失败',reference:'upload-ref',retryable,
      }}}),{times:1});
      await page.locator('#file-picker').setInputFiles(file('policy.mp4'));
      await page.locator('.upload-item').filter({hasText:'upload-ref'}).waitFor();
      assert.equal(await page.locator('[data-a=uploadRetry]').count(),Number(retryable));
      await page.locator('[data-a=uploadRemove]').click();
    }
    await page.route('**/assets/uploads',route=>route.fulfill({status:201,json:{
      id:'direct',url:new URL('/denied',process.env.TEST_BASE).href,headers:{'If-None-Match':'*'},
    }}),{times:1});
    await page.route('**/denied',route=>route.fulfill({status:403,body:'PRIVATE'}));
    await page.locator('#file-picker').setInputFiles(file('denied.mp4'));
    await page.locator('.upload-item').filter({hasText:'HTTP 403'}).waitFor();
    assert.doesNotMatch(await page.locator('.upload-item').innerText(),/PRIVATE|过期/);
    await page.locator('[data-a=uploadRemove]').click();
    await page.route('**/assets/uploads',route=>route.fulfill({status:201,json:{},headers:{'X-Trace-Id':'bad-ticket'}}),{times:1});
    await page.locator('#file-picker').setInputFiles({name:'opaque.dat',mimeType:'application/octet-stream',buffer:Buffer.from('fixture')});
    await page.locator('.upload-item').filter({hasText:'bad-ticket'}).waitFor();
    assert.equal(await page.locator('[data-a=uploadRetry]').count(),0);
    assert.doesNotMatch(await page.locator('.upload-item').innerText(),/请重试/);
    await page.locator('[data-a=uploadRemove]').click();
    await page.evaluate(()=>{S.directUpload=false;});
    const ref='a'.repeat(32);
    await page.route(/\/assets\?name=/,route=>route.fulfill({status:401,headers:{'X-Auth-Reason':'session_expired','X-Trace-Id':ref}}),{times:1});
    await page.locator('#file-picker').setInputFiles(file('expired.mp4'));
    await page.waitForURL('**/login.html?**');
    await page.locator('#login .error').filter({hasText:'登录已过期'}).waitFor();
    assert((await page.locator('#login .error').innerText()).includes(ref));
    finish({
      route(){
        assert.deepEqual(errors,[]);
        assert.equal(rawPosts,1);
        assert.equal(puts.length,4);
        assert.equal(completions.length,3);
        return puts.length + completions.length + rawPosts;
      },
      unique(){
        assert.equal(messages.length,1);
        assert.equal(tickets,3);
        assert.equal(new Set(messages[0].asset_ids).size,2);
        return messages.length;
      },
      identity(){
        assert.deepEqual(messages[0].asset_ids,[completions[0],completions[2]]);
        assert(!completions.includes(puts[3]));
        return completions.length;
      }
    });
    console.log('PASS attachment progress, blocked submit, tab isolation, conditional replay, receipt recovery, ordered send');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
