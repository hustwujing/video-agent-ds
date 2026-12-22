// Actual browser traffic only: no route.fulfill, injected state or auth bypass.
// The Python parent runs owned services and controlled director continuations.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const work = process.env.V4_BROWSER_WORK;
const fixture = JSON.parse(fs.readFileSync(path.join(work,'fixture.json'),'utf8'));
const pause = ms => new Promise(resolve=>setTimeout(resolve,ms));
async function finished(phase, page) {
  const name=path.join(work,'finished-'+phase+'.json'), deadline=Date.now()+75000;
  let streamReady=false;
  while(Date.now()<deadline) {
    if(!streamReady&&fs.existsSync(path.join(work,'claimed-'+phase+'.json'))) {
      try { await page.waitForFunction(()=>S.eventSource?.readyState===EventSource.OPEN,undefined,{timeout:65000}); }
      catch(error) {
        console.error('Live subscription state',await page.evaluate(()=>({hidden:document.hidden,open:document.querySelector('#studio')?.open,
          mode:S.mode,generation:S.liveWatchGeneration,stream:S.eventSource?.readyState,streamId:S.openStreamId,
          cursor:activeTab()?.cursor,busy:activeTab()?.busy,historyPending:activeTab()?.historyPending,
          statusOk:activeTab()?.liveStatusOk,syncError:activeTab()?.liveSyncError})));
        throw error;
      }
      fs.writeFileSync(path.join(work,'stream-'+phase+'.json'),'{}');streamReady=true;
    }
    if(fs.existsSync(name)) return JSON.parse(fs.readFileSync(name,'utf8')); await pause(100);
  }
  throw new Error('Director did not finish '+phase);
}
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  const checks=[], errors=[], responses=[];
  try {
    const context=await browser.newContext(), page=await context.newPage();
    page.setDefaultTimeout(40000);
    page.on('pageerror',error=>errors.push(error.message));
    page.on('response',response=>{
      if (response.status()>=500) errors.push('Server error '+response.status());
    });
    page.on('response',response=>{if(response.url().includes('/events?')) responses.push(response.status());});
    await page.goto(fixture.base+'/login.html?conversation='+fixture.cid);
    await page.locator('input[name="username"]').fill(fixture.username);
    await page.locator('input[name="password"]').fill(fixture.password);
    const login=page.waitForResponse(response=>response.url().endsWith('/api/login'));
    await page.locator('#auth-submit').click();
    const logged=await login; if(logged.status()!==200) throw new Error('Login rejected: '+await logged.text());
    await page.waitForURL(fixture.base+'/?conversation='+fixture.cid);
    const card=id=>page.locator('[data-interaction-id="'+id+'"]');
    await card(fixture.first.id).waitFor();
    await page.waitForFunction(()=>document.querySelector('[data-interaction-media]')?.naturalWidth>0);
    const preview=new URL(fixture.first.options[0].media[0].url,fixture.base+'/').href;
    const image=await context.request.get(preview);
    assert.equal(image.status(),200); assert.equal((await image.body()).toString('hex'),fixture.image_hex);
    assert.equal((await context.request.head(preview)).status(),200);
    const range=await context.request.get(preview,{headers:{Range:'bytes=0-15'}});
    assert.equal(range.status(),206);assert.equal((await range.body()).toString('hex'),fixture.image_hex.slice(0,32));
    checks.push('real login and immutable preview GET/HEAD/Range');
    async function submit(phase, locator) {
      const responsePromise=page.waitForResponse(response=>response.url().endsWith('/responses')&&response.request().method()==='POST');
      await locator.click();const response=await responsePromise;
      assert.equal(response.status(),202,await response.text());
      fs.writeFileSync(path.join(work,'submitted-'+phase+'.json'),JSON.stringify(await response.json()));
      return finished(phase,page);
    }
    const refreshed=await submit('refresh',card(fixture.first.id).locator('[data-a="interactionRefreshOne"]').first());
    assert.equal(refreshed.revision,2);
    assert.equal(refreshed.id,fixture.first.id);
    assert.equal(refreshed.gate_type,'catalog_assets');
    assert.equal(refreshed.selection_mode,'multi');
    assert.equal(refreshed.options[0].ref_token,'char:char_replacement');
    const replacement=await context.request.get(new URL(refreshed.options[0].media[0].url,fixture.base+'/').href);
    assert.equal(replacement.status(),200);
    assert.equal((await replacement.body()).toString('hex'),fixture.replacement_hex);
    assert.equal((await context.request.get(preview)).status(),409);
    await page.waitForFunction(id=>activeTab()?.interactions.get(id)?.revision===2&&activeTab().interactions.get(id).status==='pending',fixture.first.id);
    await card(fixture.first.id).locator('[data-a="interactionPick"]').first().click();
    const custom=await submit('select',card(fixture.first.id).locator('[data-a="interactionConfirm"]'));
    await card(custom.id).waitFor();
    checks.push('single refresh, new revision and selected continuation through real HTTP');
    const directUpload=await page.evaluate(()=>S.bootstrapLimits?.direct_upload===true);
    const uploadResult=page.waitForResponse(response=>response.url().includes(directUpload?'/assets/commit':'/assets?name=')&&response.request().method()==='POST');
    await card(custom.id).locator('[data-interaction-upload]').setInputFiles({name:'configuration.bin',mimeType:'application/octet-stream',buffer:Buffer.from([0,255,1,42])});
    const uploaded=await uploadResult; assert.equal(uploaded.status(),201,await uploaded.text());
    await page.waitForFunction(id=>{const draft=activeTab()?.interactionDrafts.get(id);return draft?.assets.length===1&&!draft.uploading;},custom.id);
    await card(custom.id).locator('[data-interaction-text]').fill('按附件里的信息继续');
    const script=await submit('custom',card(custom.id).locator('[data-a="interactionCustom"]'));
    await card(script.id).waitFor();
    checks.push('arbitrary binary upload retained in authoritative custom response');
    await card(script.id).getByRole('button',{name:'修改剧本',exact:true}).click();
    await card(script.id).locator('[data-script-field="title"]').fill('雨后重逢');
    assert(await card(script.id).getByRole('button',{name:'确认这版内容'}).isDisabled());
    const updated=await submit('edit',card(script.id).getByRole('button',{name:'保存修改，重新确认'}));
    await card(updated.id).getByRole('heading',{name:'雨后重逢',exact:true}).waitFor();
    checks.push('script edit uses actual compiler, creates new unconfirmed version');
    await submit('confirm',card(updated.id).getByRole('button',{name:'确认这版内容'}));
    await page.reload();
    await card(updated.id).getByRole('heading',{name:'雨后重逢',exact:true}).waitFor();
    assert.equal(await card(updated.id).locator('[data-a="interactionConfirm"]').count(),0);
    checks.push('confirmation survives reload and does not request paid generation');
    await page.locator('#text').fill('保留这份未提交的草稿');
    await page.locator('[data-a="newChat"]:visible').first().click();
    await page.waitForFunction(cid=>activeTab()?.id && activeTab().id!==cid && activeTab().liveStatusOk,fixture.cid);
    const disposable=await page.evaluate(()=>activeTab().id);
    await page.locator('#text').fill('随测试对话删除的草稿');
    await page.locator('[data-a="requestResetTab"][data-v="'+disposable+'"]').click();
    const deleted=page.waitForResponse(r=>r.request().method()==='DELETE' && r.url().endsWith('/conversations/'+disposable));
    await page.locator('[data-a="confirmDeleteTab"][data-v="'+disposable+'"]').click();
    assert.equal((await deleted).status(),200);
    await page.waitForFunction(cid=>activeTab()?.id===cid,fixture.cid);
    assert.equal(await page.locator('#text').inputValue(),'保留这份未提交的草稿');
    assert.equal(await page.evaluate(id=>localStorage.getItem('xiaobai:draft:'+id),disposable),null);
    await page.reload();
    await page.waitForFunction(cid=>activeTab()?.id===cid && activeTab().lastSyncedAt,fixture.cid);
    assert.equal(await page.locator('#text').inputValue(),'保留这份未提交的草稿');
    assert.equal(await page.locator('[data-chat="'+disposable+'"]').count(),0);
    checks.push('confirmed deletion preserves the other draft and survives reload');
    const second=await browser.newContext();
    const outsider='outsider-'+Date.now();
    const registered=await second.request.post(fixture.base+'/api/register',{data:{username:outsider,password:'owned-private-test-password'}});
    assert.equal(registered.status(),201,await registered.text());
    assert.equal((await second.request.get(preview)).status(),404);
    await second.close();checks.push('another logged-in owner cannot read frozen preview');
    assert.deepEqual(errors,[]);
    assert(responses.length>=1&&responses.every(status=>status===200),'Real SSE subscription was not exercised');
    fs.writeFileSync(path.join(work,'browser-report.json'),JSON.stringify({checks,sse_responses:responses,page_errors:errors},null,2));
    console.log('PASS '+checks.length+' actual browser/API paths');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
