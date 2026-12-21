// Actual browser audio playback with owned WAV and explicitly stubbed HTTP API.
const assert=require('node:assert/strict');
const {chromium}=require('playwright');
const wav=Buffer.alloc(44+16000*8);
wav.write('RIFF');wav.writeUInt32LE(wav.length-8,4);wav.write('WAVEfmt ',8);wav.writeUInt32LE(16,16);
wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(8000,24);wav.writeUInt32LE(16000,28);
wav.writeUInt16LE(2,32);wav.writeUInt16LE(16,34);wav.write('data',36);wav.writeUInt32LE(wav.length-44,40);
for(let i=44;i<wav.length;i+=2)wav.writeInt16LE(Math.round(1000*Math.sin((i-44)*Math.PI*440/8000)),i);
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();let requests=0;const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/**',async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path.includes('/media/')){requests++;return route.fulfill({contentType:'audio/wav',body:wav})}
   const json=path.endsWith('/limits')?{browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]}:
    path.endsWith('/conversations')?[{id:'audio',title:'声音试听'}]:path.endsWith('/history')?{events:[],more:false}:{running:false,queued:false,cursor:0};
   await route.fulfill({json});
  });
  await page.goto(process.env.TEST_BASE);await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  await page.evaluate(()=>{
   window.audioCard={id:'voices',revision:1,status:'pending',title:'选择角色',media_modality:'image',selection_mode:'single',
    options:['a','b'].map(id=>({id,label:'角色'+id,ref_token:'char:'+id,media:[{kind:'audio',url:'./api/conversations/audio/interactions/voices/media/'+id+'/1?revision=1'}]}))};
   applyInteractionSnapshot(activeTab(),audioCard);renderStudioEvents(activeTab());
  });
  const audio=page.locator('audio[data-interaction-media]');assert.equal(await audio.count(),2);
  await page.waitForTimeout(150);assert.equal(requests,0,'preload downloaded voice before play');
  await audio.nth(0).evaluate(async node=>{node.muted=true;await node.play();window.firstVoice=node});
  await page.waitForFunction(()=>firstVoice.currentTime>0);
  await page.evaluate(()=>{for(let i=0;i<20;i++)renderStudioEvents(activeTab())});
  assert(await page.evaluate(()=>firstVoice.isConnected&&!firstVoice.paused),'refresh stopped current playback');
  assert.equal(requests,1,'refresh fetched voice again');
  await audio.nth(1).evaluate(async node=>{node.muted=true;await node.play();window.secondVoice=node});
  await page.waitForFunction(()=>firstVoice.paused&&!secondVoice.paused);
  await page.evaluate(()=>{
   const revised=JSON.parse(JSON.stringify(audioCard));revised.revision=2;
   for(const option of revised.options)option.media[0].url=option.media[0].url.replace('revision=1','revision=2');
   applyInteractionSnapshot(activeTab(),revised);renderStudioEvents(activeTab());
  });
  await page.waitForFunction(()=>secondVoice.paused);
  assert(await audio.evaluateAll(nodes=>nodes.every(node=>node.paused)),'revised audio autoplayed');
  assert.equal(requests,2,'revision refresh downloaded voice before play');
  await audio.nth(0).evaluate(async node=>{node.muted=true;await node.play();window.thirdVoice=node});
  await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pagehide')));
  assert(await page.evaluate(()=>thirdVoice.paused),'page exit left voice playing');
  for(const width of [320,390]){await page.setViewportSize({width,height:700});assert(await page.locator('.avatar-grid').evaluate(n=>n.scrollWidth<=n.clientWidth),'audio overflows mobile grid')}
  await audio.nth(1).evaluate(node=>{
   Object.defineProperty(node,'error',{value:{code:3,message:'PRIVATE'}});
   node.dispatchEvent(new Event('error'));
  });
  const reason=await page.locator('.image-load-error').innerText({timeout:2000});
  assert.match(reason,/音频.*解码/);
  assert.doesNotMatch(reason,/PRIVATE/);
  const before=requests;
  await page.click('[data-a="interactionRetryMedia"]');
  assert.equal(await audio.count(),2);
  assert.equal(requests,before,'manual reset autoplayed audio');
  assert.deepEqual(errors,[]);
  console.log('PASS: no audio preload; real WAV play, single active voice, stable refresh, revision stops/no replay, page exit, mobile');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
