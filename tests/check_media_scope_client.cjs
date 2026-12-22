// Actual Chromium, deterministic HTTP transport; no paid provider requests.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const http=require('node:http');
const fs=require('node:fs/promises');
const path=require('node:path');
const selector='image_video_post_exact_scope_double_submit_and_stale_confirmation';
async function ownedStatic(){
  const root=await fs.realpath(path.join(__dirname,'../frontend')),sockets=new Set();
  const server=http.createServer({maxHeaderSize:4096},async(req,res)=>{
    try {
      if(req.method!=='GET'||req.url.length>2048){res.writeHead(400).end();return;}
      const pathname=decodeURIComponent(new URL(req.url,'http://127.0.0.1').pathname);
      const target=await fs.realpath(path.join(root,pathname==='/'?'index.html':pathname));
      if(!target.startsWith(root+path.sep)){res.writeHead(403).end();return;}
      const stat=await fs.stat(target);
      if(!stat.isFile()||stat.size>4*1024*1024){res.writeHead(413).end();return;}
      const mime={'.html':'text/html','.js':'application/javascript','.css':'text/css','.svg':'image/svg+xml','.png':'image/png','.woff2':'font/woff2'}[path.extname(target)]||'application/octet-stream';
      res.writeHead(200,{'Content-Type':mime,'Content-Length':stat.size});res.end(await fs.readFile(target));
    } catch {if(!res.headersSent)res.writeHead(404);res.end();}
  });
  server.requestTimeout=5000;server.headersTimeout=5000;server.keepAliveTimeout=1000;
  server.on('connection',socket=>{
    if(sockets.size>=16){socket.destroy();return;}
    sockets.add(socket);socket.setTimeout(5000,()=>socket.destroy());
    socket.once('close',()=>sockets.delete(socket));
  });
  await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
  return {base:'http://127.0.0.1:'+server.address().port+'/',async close(){
    await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(new Error('owned static server close deadline')),5000);
      server.close(error=>{clearTimeout(timer);error?reject(error):resolve();});
      server.closeAllConnections();
    });
    assert.equal(server.listening,false);assert.equal(sockets.size,0);
  }};
}
(async()=>{
  const owned=await ownedStatic();let browser,completed=false;
  const received=[],cid='a'.repeat(32);
  let external=0,reads=0,writes=0;
  try {
    browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server']});
    const page=await browser.newPage({serviceWorkers:'block'}), errors=[];
    await page.route('**/*',route=>{
      if(new URL(route.request().url()).origin!==new URL(owned.base).origin){external++;return route.abort();}
      return route.continue();
    });
    page.on('pageerror',error=>errors.push(error.message));
    let fail=false;
    await page.route('**/api/**',async route=>{
      const url=new URL(route.request().url());
      if(url.origin!==new URL(owned.base).origin){external++;return route.abort();}
      if(route.request().method()==='GET') reads++;
      else {
        assert.equal(route.request().method(),'POST');
        assert.equal(route.request().postData(),'{}');
        writes++;
      }
      const path=url.pathname;let json={};
      if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,request_timeout_ms:10000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'分域确认'}];
      else if(path.endsWith('/history'))json={events:[],more:false,cursor:0};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      else if(path.includes('/approvals/')){
        received.push(path);
        if(fail)return route.fulfill({status:409,json:{detail:'当前生成内容已变化，请确认最新范围'}});
        // Hold briefly so a second click exercises the actual in-flight guard.
        await new Promise(resolve=>setTimeout(resolve,100));
        return route.fulfill({status:200,json:{status:'approved',turn_id:'c'.repeat(32)}});
      }
      await route.fulfill({json});
    });
    await page.goto(owned.base);
    await page.waitForFunction(()=>typeof activeTab==='function' && activeTab()?.lastSyncedAt);
    let seq=0;
    async function card(domain,phase,id){
      await page.evaluate(({domain,phase,id,seq})=>{
        applyStudioEvent(activeTab(),{seq,kind:'approval.required',payload:{id,phase,summary:'明确范围 <script>bad()</script>',
          quote:{domain,phase,aspect_ratio:'16:9',resolution:domain==='video'?'720p':null,enable_audio:domain==='video',
                 estimated_credits:25,items:[{id:'approved_one',name:'唯一对象',credits:25,duration_sec:domain==='video'?12:null}]}}});
      },{domain,phase,id,seq:++seq});
      return page.locator('#gate-'+id);
    }
    const image=await card('image','design','1'.repeat(32));
    assert.match(await image.innerText(),/图片生成确认/);
    assert.match(await image.innerText(),/1 张图片/);
    assert(!(await image.innerText()).includes('试拍'));
    assert.equal(await image.locator('script').count(),0);
    await page.evaluate(async()=>{await Promise.all([confirmGateWithSchemeA('1'.repeat(32)),confirmGateWithSchemeA('1'.repeat(32))]);});
    assert.equal(received.length,1,'double confirmation created more than one request');
    const video=await card('video','repair','2'.repeat(32));
    assert.match(await video.innerText(),/视频生成确认/);assert.match(await video.innerText(),/12 秒/);
    assert.match(await video.innerText(),/approved_one/);assert.match(await video.innerText(),/确认视频返修/);
    fail=true;
    await video.getByRole('button',{name:'确认视频返修'}).click();
    await page.waitForFunction(()=>activeTab().pendingGates.find(row=>row.id==='2'.repeat(32))?.draft?.submitting!==true);
    assert.equal(await video.count(),1,'stale approval must remain available with visible error');
    await page.getByText('当前生成内容已变化，请确认最新范围',{exact:true}).waitFor();
    const post=await card('post','post','3'.repeat(32));
    assert.match(await post.innerText(),/后期合片确认/);assert.match(await post.innerText(),/1 部成片/);
    const gesture = await page.evaluate(() => {
      const photo = {kind:'image',asset_id:'a'.repeat(32)};
      const clip = {kind:'video',asset_id:'b'.repeat(32)};
      const item = {mode:'template_to_video', template_id:'bp_gesture_control_dance', id:'shot_01',
        original_audio_sent:true, preserve_original:false, enable_audio:false, duration_sec:5,
        resolution:'720p', aspect_ratio:'9:16', references:[photo,clip]};
      return [item,{...item,original_audio_sent:undefined},{...item,preserve_original:true},
              {...item,template_id:'other'}, {...item,references:[clip,photo]},
              {...item,mode:'dual_reference_to_video'}].map(directReferenceLabel);
    });
    assert.deepEqual(gesture,['手势控舞（将向供应商发送角色图和含音轨的完整原片，输出静音）',
                              null,null,null,null,null]);
    const chainLabels = await page.evaluate(() => {
      const item = {mode:'batch_edit_image', id:'d2', parent_design_id:'d1'};
      return [item, {...item,parent_design_id:undefined}, {...item,parent_design_id:'d2'},
              {...item,parent_design_id:'<script>'}, {...item,references:[]},
              {...item,reference_asset_id:'a'.repeat(32)}].map(directReferenceLabel);
    });
    assert.deepEqual(chainLabels,['同批参考图（d1 交付后编辑）', null, null, null, null, null]);
    const designLabels = await page.evaluate(() => {
      const item = {mode:'design_to_video', duration_sec:4, enable_audio:false, references:[{kind:'image',asset_id:'e'.repeat(32)}]};
      return [item, {...item,enable_audio:true}, {...item,references:[]},
        {...item,references:[{kind:'video',asset_id:'e'.repeat(32)}]}].map(directReferenceLabel);
    });
    assert.deepEqual(designLabels,['画面参考（已确认的定妆原图）',null,null,null]);
    const labels = await page.evaluate(() => {
      const prev = {kind:'video',asset_id:'c'.repeat(32)};
      const photo = {kind:'image',asset_id:'a'.repeat(32)};
      const plain = {mode:'dual_reference_to_video', duration_sec:5, enable_audio:false,
                     resolution:'480p', aspect_ratio:'16:9', references:[photo,prev]};
      const item = {...plain,original_audio_sent:true,preserve_original:false};
      const tail = {...plain,mode:'continuation_to_video', references:[prev]};
      return [item,{...item,references:[prev,photo]},{...item,enable_audio:true},
              tail,{...tail,references:[photo]},plain,{...item,preserve_original:true},
              {...item,resolution:'720p'},{...item,duration_sec:2},
              {...plain,duration_sec:2}].map(directReferenceLabel);
    });
    assert.deepEqual(labels,['画面参考（图片和原片，含音轨的原片将一并发送，输出静音）', null,
                            null, '续拍首帧（来源镜头末帧）', null, null, null, null, null,
                            '画面参考（图片和原片）']);
    const directId='4'.repeat(32);
    await page.evaluate(({id,seq})=>{
      applyStudioEvent(activeTab(),{seq,kind:'approval.required',payload:{id,phase:'batch',summary:'生成视频',
        quote:{direct:true,domain:'video',phase:'batch',provider:'ark<img>',model:'sed2',supports_cancel:false,
          expires_at:Date.now()+300000,estimated_credits:'4.0000',items:[{id:'s',name:'镜头',credits:'4.0000',
            duration_sec:4,aspect_ratio:'16:9',resolution:'480p',enable_audio:false,mode:'image_to_video',
            references:[{kind:'image',asset_id:'e'.repeat(32)}]}]}}});
    },{id:directId,seq:++seq});
    const direct=page.locator('#gate-'+directId), text=await direct.innerText();
    for(const expected of ['ark<img>', 'sed2', '4 秒', '无声', '480p', '受理后无法取消', '下单冻结 4.0000 积分', '报价有效至'])
      assert(text.includes(expected),expected);
    assert.match(text,/画面参考（图片）/);
    assert.doesNotMatch(text,/声音参考/);
    assert(!(await direct.innerHTML()).includes('e'.repeat(32)));
    assert.equal(await direct.locator('img, select, input').count(),0);
    fail=false;
    await Promise.all([page.waitForResponse(r=>r.url().endsWith('/'+directId+'/approved')),
                       direct.getByRole('button',{name:'确认生成视频'}).click()]);
    // Each item has its own ordered visual/audio roles. Don't fetch or display attachment identifiers.
    await page.setViewportSize({width:390,height:844});
    const old={kind:'image',asset_id:'e'.repeat(32)};
    const visual={kind:'video',asset_id:'f'.repeat(32)}, audio={kind:'audio',asset_id:'d'.repeat(32)};
    const sound={id:'s1',name:'有声镜头',mode:'reference_to_video',duration_sec:2,aspect_ratio:'16:9',resolution:'480p',
      credits:'2.0000',enable_audio:true,references:[visual,audio]};
    const quiet={...sound,id:'s2',name:'静音镜头',enable_audio:false,references:[visual]};
    const issued=new Set(['1','2','3','4']);
    async function referencesCard(index,items,domain='video',summary='确认参考素材'){
      assert(!issued.has(index),'approval fixture must have a distinct ID');
      issued.add(index);
      const id=index.repeat(32),phase=domain==='video'?'batch':'design';
      await page.evaluate(({seq,id,domain,items,phase,summary})=>{
        applyStudioEvent(activeTab(),{seq,kind:'approval.required',payload:{id,phase,summary,
          quote:{direct:true,domain,phase,model:domain==='video'?'happywan':'gpt-image-2',supports_cancel:false,
                 expires_at:Date.now()+300000,estimated_credits:'4.0000',items}}});
      },{seq:++seq,id,domain,items,phase,summary});
      const card=page.locator('#gate-'+id);
      await card.waitFor({state:'visible'});
      const markup=await card.innerHTML();
      for(const value of [old.asset_id,visual.asset_id,audio.asset_id,'private-marker'])
        assert(!markup.includes(value),'unexpected attachment data');
      assert.equal(await card.locator('a,img,video,audio,script').count(),0);
      return card;
    }
    const batch=await referencesCard('5',[sound,quiet]);
    const [withAudio,silent]=await batch.locator('.gate-items li').allInnerTexts();
    assert.match(withAudio,/画面参考（原片）.*声音参考（不保留原声）.*2 秒.*有声/);
    assert.match(silent,/画面参考（原片）.*2 秒.*无声/);
    assert.doesNotMatch(silent,/声音参考/);
    assert(await batch.getByRole('button',{name:'确认生成视频'}).isEnabled());
    assert(await batch.locator('.gate-items').evaluate(node=>node.scrollWidth<=node.clientWidth));
    const edit=await referencesCard('6',[{id:'e',mode:'edit_image',reference_asset_id:old.asset_id,credits:'4.0000'}],'image');
    assert.match(await edit.innerText(),/含参考图/);
    assert(await edit.getByRole('button',{name:'确认生成图片'}).isEnabled());
    const plain=await referencesCard('8',[{...quiet,mode:'text_to_video',credits:'4.0000',references:undefined}]);
    assert.doesNotMatch(await plain.locator('.gate-items').innerText(),/参考/);
    assert(await plain.getByRole('button',{name:'确认生成视频'}).isEnabled());
    const malformed=await referencesCard('7',[
      {...sound,references:[visual,{kind:'<img src=private-marker>',asset_id:audio.asset_id}]},
      {...quiet,references:[visual,audio]}, {...sound,references:[audio,visual]}, {...sound,references:[visual,audio,audio]},
      {...sound,references:undefined}, {...quiet,references:[{kind:'video',asset_id:'private-marker'}]},
    ]);
    for(const row of await malformed.locator('.gate-items li').allInnerTexts())assert.match(row,/参考素材信息不完整，请重新报价/);
    assert(await malformed.getByRole('button',{name:'确认生成视频'}).isDisabled());
    assert(await malformed.getByRole('button',{name:'暂缓并修改'}).isEnabled());
    await page.evaluate(()=>confirmGateWithSchemeA('7'.repeat(32)));
    const reshoot={...quiet,id:'s3',mode:'dual_reference_to_video',duration_sec:5,references:[old,visual]};
    const outdated=await referencesCard('b',[reshoot]);
    assert(await outdated.getByRole('button',{name:'确认生成视频'}).isDisabled());
    assert(await outdated.getByRole('button',{name:'暂缓并修改'}).isEnabled());
    await page.evaluate(()=>confirmGateWithSchemeA('b'.repeat(32)));
    const transfer='确认即同意将下方标注的参考图及含音轨的完整原片发送给 HappyWan，相关镜头输出静音。';
    const mixed=await referencesCard('c',[{...reshoot,original_audio_sent:true,preserve_original:false},
        {...reshoot,id:'s4',duration_sec:2}],'video',transfer);
    assert((await mixed.innerText()).includes(transfer));
    const [aac,mute]=await mixed.locator('.gate-items li').allInnerTexts();
    assert.match(aac,/含音轨的原片将一并发送，输出静音/);
    assert.doesNotMatch(aac,/无声/);
    assert.doesNotMatch(mute,/音轨/);
    assert(await mixed.getByRole('button',{name:'同意发送原片音轨并生成'}).isEnabled());
    const template={...quiet,id:'shot_01',mode:'template_to_video',template_id:'bp_gesture_control_dance',
      original_audio_sent:true,preserve_original:false,duration_sec:5,aspect_ratio:'9:16',
      resolution:'720p',references:[old,visual]};
    const broken=await referencesCard('0',[{...template,original_audio_sent:undefined}]);
    assert(await broken.getByRole('button',{name:'确认生成视频'}).isDisabled());
    await page.evaluate(()=>confirmGateWithSchemeA('0'.repeat(32)));
    const summary='确认即同意手势控舞将角色图及含音轨的完整原片发送给 HappyWan，生成视频静音。';
    const templateCard=await referencesCard('9',[template],'video',summary);
    assert((await templateCard.innerText()).includes(summary));
    assert.match(await templateCard.locator('.gate-items').innerText(),/含音轨的完整原片，输出静音/);
    const gateId='9'.repeat(32);
    await Promise.all([page.waitForResponse(r=>r.url().endsWith('/'+gateId+'/approved')),
      templateCard.getByRole('button',{name:'同意发送原片音轨并生成'}).click()]);
    for(const replay of [false,true]){
      const receipt=await page.evaluate(({seq,id,summary,replay})=>{
        const tab=activeTab();
        if(replay)tab.history=tab.history.filter(item=>item.approvalId!==id);
        applyStudioEvent(tab,replay?{seq,kind:'approval.required',payload:{id,summary,_approval_status:'consumed'}}:
          {seq,kind:'approval.decided',payload:{id,status:'approved'}});
        return tab.history.find(item=>item.kind==='receipt'&&item.approvalId===id);
      },{seq:++seq,id:gateId,summary,replay});
      assert.equal(receipt.title,summary);assert.equal(receipt.confirmed,true);
    }
    assert.deepEqual(errors,[]);assert.equal(external,0,'unexpected external request');
    assert.deepEqual(received,['1','2','4','9'].map(n=>'/api/conversations/'+cid+'/approvals/'+n.repeat(32)+'/approved'));
    assert.equal(writes,received.length);
    assert(reads>0&&reads<50);
    completed=true;
    console.log('PASS: exact server scope, separate image/video/post cards, escaped content, single concurrent submit, stale confirmation visible');
  } finally {try {if(browser)await browser.close();}finally{await owned.close();}}
  assert(completed);
  const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',
    execution_id:process.env.V6_BROWSER_EXECUTION_ID,case:selector,operation,outcome:'passed',...data}));
  checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
  checkpoint('no_duplicate_side_effects',{submit_count:writes,result_count:1});
  checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,
    approval_paths:received,stale_card_retained:true});
  console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',owned_server_closed:true,
    reads,writes,blocked_external_requests:external,sql_calls:0,model_calls:0}));
})().catch(error=>{console.error(error);process.exitCode=1;});
