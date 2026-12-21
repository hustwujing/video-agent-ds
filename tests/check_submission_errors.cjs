// Controlled browser responses only. No provider, live account or network writes.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
(async()=>{
  const base = new URL(process.env.TEST_BASE);
  assert.equal(base.hostname,'127.0.0.1');
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page = await browser.newPage({serviceWorkers:'block'});
    page.setDefaultTimeout(5000);
    const posts=[];
    await page.route('**/api/**',route=>{
      const req=route.request(), path=new URL(req.url()).pathname;
      if(req.method()==='POST'){
        posts.push(req.postDataJSON());
        return route.fulfill({status:posts.length===1?200:202,headers:{'X-Trace-Id':'export-ref'},body:'broken'});
      }
      if(path.endsWith('/exports'))return route.fulfill({json:{owner_id:'owner',items:[]}});
      return route.fulfill({json:{items:[],counts:{},revision:1}});
    });
    await page.goto(new URL('library.html',base).href);
    await page.click('#export-all');
    await page.click('#export-confirm-submit');
    await page.locator('#export-center-notice').filter({hasText:'export-ref'}).waitFor();
    await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
    await page.waitForTimeout(450);
    assert.equal(posts.length,1);
    await page.click('#export-pending button');
    await page.waitForFunction(()=>!document.querySelector('#export-pending button').disabled);
    assert.equal(posts.length,2);
    assert.deepEqual(posts[0],posts[1]);
    assert.match(await page.innerText('#export-center-notice'),/尚未确认/);
    const results=await page.evaluate(async()=>{
      window.S={browser:{request_timeout_ms:1000}};
      const rows=[];
      for(const type of ['message','interaction']){
        for(const status of [503,429,202]){
          let calls=0;
          window.fetch=async()=>{
            calls++;
            if(calls>1)throw Error('duplicate');
            const error={message:'服务不可用',guidance:'请核对原任务',phase:'infrastructure',
              retryable:false,side_effect_state:'unknown',code:'test_failure'};
            return new Response(status===202?'PRIVATE':JSON.stringify({error}),
              {status,headers:{'X-Trace-Id':'header-ref'}});
          };
          try{
            if(type==='message')await BackendAdapter.sendPrompt('cid','test',[],'id');
            else await BackendAdapter.respondInteraction('cid','gate',{},()=>true);
          }catch(error){rows.push({calls,status,message:error.message,ref:error.reference,code:error.code});}
        }
      }
      return rows;
    });
    assert.equal(results.length,6);
    for(const row of results){
      assert.equal(row.calls,1);
      assert.equal(row.ref,'header-ref');
      assert.match(row.message,/header-ref/);
      assert.doesNotMatch(row.message,/PRIVATE/);
      assert.equal(row.code,row.status===202?'invalid_receipt':'test_failure');
      if(row.status!==202)assert.match(row.message,/请核对原任务/);
    }
    const actions=await page.evaluate(async()=>{
      Object.assign(S.browser,{action_timeout_ms:1000,action_poll_ms:1});
      const results=[];
      for(const fault of ['missing','malformed','denied']){
        let calls=0;
        window.fetch=async()=>{
          calls++;
          const headers={'X-Trace-Id':'action-ref'};
          if(calls===1)return Response.json(fault==='missing'?{}:{turn_id:'turn'},{status:202,headers});
          if(fault==='malformed')return Response.json({},{headers});
          return Response.json({error:{message:'查询被拒绝',retryable:false}},{status:503,headers});
        };
        try{await BackendAdapter.action('cid','revise_approval',{},'original');}
        catch(error){results.push([calls,error.message]);}
      }
      return results;
    });
    assert.deepEqual(actions.map(row=>row[0]),[1,2,2]);
    for(const [,message] of actions)assert.match(message,/action-ref/);
    assert.match(actions[2][1],/查询被拒绝/);
    console.log('PASS: failed submissions, malformed acknowledgements, trace fallback and export identity');
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
