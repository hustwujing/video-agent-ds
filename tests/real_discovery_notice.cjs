const {chromium}=require("playwright");
const fs=require("node:fs");
const assert=require("node:assert/strict");
const crypto=require("node:crypto");
const hash=text=>crypto.createHash('sha256').update(text).digest("hex");
let stage='session';
(async()=>{
 const {cid,sid,items}=JSON.parse(fs.readFileSync(0,'utf8'));
 const base="http://127.0.0.1/updream-video-agent-ds/";
 assert(/^[a-f0-9]{32}$/.test(cid)&&sid&&items.length>0&&items.length<=5);
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:["--no-sandbox"]});
 try{
  const context=await browser.newContext({serviceWorkers:'block',viewport:{width:1280,height:900}});
  await context.addCookies([{name:"xiaobai_session",value:sid,url:base}]);
  const page=await context.newPage();
  const writes=[],errors=[],pending=new Set();
  let lastAsset=0,assetResponses=0;
  const ownedMedia=request=>{
   const url=request.url();
   return url.startsWith(base+"api/conversations/"+cid+"/") &&
    (url.includes("/assets/")||url.includes("/media/"));
  };
  page.on("request",request=>{
   if(!ownedMedia(request))return;
   pending.add(request);lastAsset=Date.now();
  });
  for(const event of ["requestfinished","requestfailed"])page.on(event,request=>{
   if(pending.delete(request))lastAsset=Date.now();
  });
  page.on("response",response=>{
   if(!ownedMedia(response.request()))return;
   assetResponses++;
   if(response.status()>=400)errors.push("media_http_"+response.status());
  });
  page.on("pageerror",e=>errors.push(e.name));
  await page.route("**/*",route=>{
   const method=route.request().method();
   if(["GET","HEAD","OPTIONS"].includes(method))return route.continue();
   writes.push(method);
   return route.abort();
  });
  page.setDefaultTimeout(20000);
  stage='navigate';
  await page.goto(base+"?conversation="+cid,{waitUntil:"domcontentloaded"});
  const verdicts=[];
  for(const {id,message} of items){
   assert(/^[a-f0-9]{32}$/.test(id)&&message.length<=1200);
   stage='card';
   const card=page.locator('[data-job-card="'+id+'"]');
   await card.first().waitFor({state:"visible"});
   stage='message';
   const p=card.getByText(message,{exact:true});
   await p.first().waitFor({state:"visible"});
   await p.first().scrollIntoViewIfNeeded();
   stage='viewport';
   await p.first().evaluate(node=>node.scrollIntoView({block:'center',behavior:'instant'}));
   await p.first().click({trial:true,timeout:5000});
   const b=await p.first().boundingBox();
   assert(b&&b.width>0&&b.height>0&&b.x>=0&&b.y>=0&&b.y+b.height<=900&&b.x+b.width<=1281);
   const text=await p.first().innerText();
   assert.equal(text,message);
   const reason=["B 站要求额外验证","参考网站暂时拒绝了访问请求","参考网站暂时限制了访问频率",
    "参考网站暂时无法提供服务","暂时无法读取部分参考来源","部分检索或素材处理未完成"]
    .find(label=>text.includes(label))||"other";
   verdicts.push({id,visible:true,reason,message_sha256:hash(text),copies:await p.count(),width:b.width,height:b.height});
  }
  stage="requests";
  // Scrolling can trigger a second lazy load. Keep the owner alive until
  // same-session preview requests settle. SSE remains open and is unrelated.
  const deadline=Date.now()+10000;
  lastAsset=Date.now();
  while(pending.size||Date.now()-lastAsset<1000){
   assert(Date.now()<deadline);
   await page.waitForTimeout(100);
  }
  await context.close();
  assert(!pending.size&&!writes.length&&!errors.length);
  process.stdout.write(JSON.stringify({verdicts,writes,errors,assetResponses}));
 }finally{await browser.close()}
})().catch(()=>{process.stderr.write(stage);process.exitCode=1});
