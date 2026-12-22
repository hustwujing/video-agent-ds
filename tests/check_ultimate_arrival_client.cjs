/* Real published product JS against the owned HTTP/SQL/Redis pressure lab. */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
const {chromium}=require('playwright');
const fixture=JSON.parse(fs.readFileSync(process.env.ULTIMATE_BROWSER_INPUT,'utf8'));
function identity(index){
 const key=kind=>crypto.createHash('sha256').update(`${fixture.nonce}:${kind}:${index}`).digest('hex').slice(0,32);
 return {cid:key('conversation'),rid:key('request'),cookie:`ultimate-${fixture.nonce}-${index.toString(16)}`};
}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  if(process.argv[2]==='waiting'){
   const who=identity(fixture.waiting);const context=await browser.newContext();
   await context.addCookies([{name:'xiaobai_session',value:who.cookie,url:fixture.base}]);
   const page=await context.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.goto(fixture.base+'/?conversation='+who.cid);
   await page.waitForFunction(cid=>typeof activeTab==='function' && activeTab()?.id===cid && !activeTab().historyPending,who.cid);
   const draft='压力测试：等待时必须保留的正文';
   const result=await page.evaluate(async({cid,rid,draft})=>{
    const tab=activeTab();
    const item={kind:'user',id:rid,requestId:rid,text:draft,uploads:[],attachments:[],sandboxHarness:null,sentAt:Date.now(),delivery:'sending'};
    tab.history.push(item);
    deliverMessage(tab,item).catch(()=>{});
    const deadline=Date.now()+5000;
    while(item.delivery!=='waiting' && Date.now()<deadline)await new Promise(r=>setTimeout(r,50));
    return {delivery:item.delivery,saved:JSON.parse(localStorage.getItem('xiaobai:pending:'+cid)),jobs:tab.jobs.size};
   },{...who,draft});
   assert.equal(result.delivery,'waiting');assert.equal(result.saved.text,draft);assert.equal(result.jobs,0);
   const visible=await page.locator('#chat').innerText();
   assert(visible.includes('等待空位中，内容已保存在此浏览器'));
   assert(visible.includes('等待提交'));assert(!visible.includes('已收到，正在排队'));
   await page.getByRole('button',{name:'取消等待',exact:true}).click();
   assert((await page.locator('#chat').innerText()).includes('已取消等待，内容保留，可重试'));
   assert((await page.locator('#chat').innerText()).includes(draft));
   assert.deepEqual(errors,[]);console.log('PASS: real queue-full product DOM shows waiting, retained draft and cancellation; no false accepted task');
  }else{
   for(const completed of fixture.completed){
    const context=await browser.newContext();
    // Find the controlled actor's cookie without putting credentials in results.
    let who;
    const count=Number(process.env.ULTIMATE_USERS||100000);
    for(let n=0;n<count;n++){const candidate=identity(n);if(candidate.cid===completed.conversation_id){who=candidate;break;}}
    assert(who,'completed actor not in fixture');
    await context.addCookies([{name:'xiaobai_session',value:who.cookie,url:fixture.base}]);
    const page=await context.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
    await page.goto(fixture.base+'/?conversation='+who.cid);
    await page.waitForSelector(`[data-job-card="${completed.job_id}"]`);
    const card=await page.locator(`[data-job-card="${completed.job_id}"]`).innerText();
    assert(card.includes('已完成'));
    if(completed.kind==='sandbox')assert(card.includes('终极压力测试产物'));
    await page.reload();await page.waitForSelector(`[data-job-card="${completed.job_id}"]`);
    // The asset endpoint is queried from the terminal card's public event data.
    const completedEvent=await page.evaluate(job=>activeTab().history.find(item=>item.jobId===job),completed.job_id);
    assert(completedEvent && completedEvent.items?.length,'missing delivered item');
    const delivered=new URL(completedEvent.items[0].url,page.url()).href;
    const download=await context.request.get(delivered);assert.equal(download.status(),200);
    const bytes=await download.body();assert.equal(bytes.length,completed.ref.size);
    assert.equal(crypto.createHash('sha256').update(bytes).digest('hex'),completed.ref.sha256);
    assert.deepEqual(errors,[]);await context.close();
   }
   console.log('PASS: three real history/asset task cards retain ownership and survive reload');
  }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
