const {chromium}=require('playwright');const assert=require('node:assert/strict');const fs=require('node:fs');const path=require('node:path');
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
const video=fs.readFileSync(path.join(__dirname,'fixtures/chat-preview.mp4'));
const wav=Buffer.alloc(44+16000);wav.write('RIFF');wav.writeUInt32LE(wav.length-8,4);wav.write('WAVEfmt ',8);wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(8000,24);wav.writeUInt32LE(16000,28);wav.writeUInt16LE(2,32);wav.writeUInt16LE(16,34);wav.write('data',36);wav.writeUInt32LE(16000,40);
(async()=>{const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});try{
 const page=await browser.newPage({serviceWorkers:'block'}),cid='a'.repeat(32),base=new URL(process.env.TEST_BASE);
 assert.equal(base.hostname,'127.0.0.1');let reads=0,blocked=0;const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));
 const id=n=>n.toString(16).padStart(32,'0'),url=n=>`./api/conversations/${cid}/assets/${id(n)}`;
 const files=[['sample.mp4','video/mp4'],['image.png','image/png'],['voice.wav','audio/wav'],['document.pdf','application/pdf'],['notes.txt','text/plain'],['page.html','text/html'],['sheet.xlsx','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],['waiting','text/plain']];
 const assets=files.map(([name,media_type],i)=>({id:id(i+1),name,media_type,url:url(i+1)}));
 const events=[{seq:1,kind:'assistant.message',turn_id:'delivery',payload:{text:'文件已保存，可直接查看。',assets}}];
 await page.route('**/*',route=>{if(new URL(route.request().url()).origin!==base.origin){blocked++;return route.abort();}return route.continue();});
 let slowStarted;const slow=new Promise(resolve=>slowStarted=resolve);
 await page.route('**/api/**',async route=>{
  const request=route.request();assert(['GET','HEAD'].includes(request.method()));reads++;
  const target=new URL(request.url()),pathname=target.pathname;let json=[];
  if(pathname.includes('/assets/')){
   assert(pathname.startsWith(`/api/conversations/${cid}/assets/`));
   const n=parseInt(pathname.split('/').at(-1),16);requests.push({n,range:request.headers().range,download:target.searchParams.get('download')});
   if(n===8){slowStarted();await new Promise(resolve=>setTimeout(resolve,400));return route.fulfill({body:'late response'}).catch(()=>{});}
   const data={1:video,2:png,3:wav,4:Buffer.from('%PDF-1.4\n%%EOF'),5:Buffer.alloc(131072,97),6:Buffer.from('<script>window.previewExecuted=true</script>'),7:Buffer.from('unsupported')};
   return route.fulfill({status:200,body:data[n],headers:{'Content-Type':files[n-1][1]}});
  }
  if(pathname.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,request_timeout_ms:2000},sandbox_harnesses:[]};
  else if(pathname.endsWith('/conversations'))json=[{id:cid,title:'聊天文件预览'}];
  else if(pathname.endsWith('/history'))json={events,more:false};
  else if(pathname.endsWith('/activity'))json={running:false,queued:false,cursor:0};
  return route.fulfill({json});
 });
 await page.goto(base.href);await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 const card=n=>page.locator(`.director-body [data-attachment-id="${id(n)}"]`);
 assert.equal(await page.locator('.director-body .attachment-card').count(),8);
 await page.waitForFunction(()=>document.querySelector('.director-body video')?.duration>0);
 assert.equal(await card(1).locator('video').evaluate(v=>v.duration),1);
 await card(2).locator('img').waitFor();await page.waitForFunction(()=>document.querySelector('.attachment-thumbnail img')?.naturalWidth>0);
 assert(!requests.some(r=>[3,4,5,6,7,8].includes(r.n)),'Offscreen documents/media were fetched before user preview');
 await card(2).locator('.attachment-thumbnail').click();await page.waitForFunction(()=>document.querySelector('.fullpreview img')?.naturalWidth>0);
 await page.locator('#layer button[data-a="closeLayer"]').click();
 await card(1).locator('.attachment-open').click();await page.waitForFunction(()=>document.querySelector('.fullpreview video')?.readyState>=2);
 await page.evaluate(()=>{window.previewVideo=document.querySelector('.fullpreview video');for(let i=0;i<10;i++)renderLayer();});
 assert(await page.evaluate(()=>document.querySelector('.fullpreview video')===previewVideo),'Preview refresh replaced player');
 await page.locator('#layer button[data-a="closeLayer"]').click();
 await card(3).locator('.attachment-open').click();await page.waitForFunction(()=>document.querySelector('.fullpreview audio')?.readyState>=2);
 await page.locator('#layer button[data-a="closeLayer"]').click();
 assert.equal(await card(4).locator('.attachment-open').getAttribute('href'),new URL(url(4),base).href);
 assert.equal(await card(4).locator('.attachment-open').getAttribute('target'),'_blank');
 assert(!await card(4).locator('.attachment-open').getAttribute('download'));
 await card(5).locator('.attachment-open').click();await page.waitForFunction(()=>S.modal?.text!==undefined);
 assert.equal(await page.locator('#layer .chat-text-preview').evaluate(n=>n.textContent.length),65536);
 assert.match(await page.locator('#layer').innerText(),/前 64 KB/);assert.equal(requests.find(r=>r.n===5).range,'bytes=0-65535');
 await page.locator('#layer button[data-a="closeLayer"]').click();
 await card(6).locator('.attachment-open').click();await page.waitForFunction(()=>S.modal?.text!==undefined);
 assert.match(await page.locator('#layer .chat-text-preview').innerText(),/<script>/);
 assert.equal(await page.evaluate(()=>window.previewExecuted),undefined);assert.equal(await page.locator('#layer script').count(),0);
 await page.locator('#layer button[data-a="closeLayer"]').click();
 assert.match(await card(7).innerText(),/暂不支持在线预览/);assert.equal(await card(7).locator('.attachment-open').count(),0);assert.equal(await card(7).locator('.file-download').count(),1);
 const aborted=page.waitForEvent('requestfailed',{predicate:r=>new URL(r.url()).pathname.endsWith(id(8)),timeout:5000});
 await card(8).locator('.attachment-open').click();await slow;
 await page.locator('#layer button[data-a="closeLayer"]').click();await aborted;
 assert.equal(await page.locator('#layer').innerText(),'');
 await page.evaluate(()=>{const tab=activeTab();tab.historyView={history:tab.history,more:false};tab.history=[];renderChatStream();});
 await card(5).locator('.attachment-open').click();await page.waitForFunction(()=>S.modal?.text!==undefined);assert.equal(await page.evaluate(()=>S.modal.text.length),65536);
 await page.locator('#layer button[data-a="closeLayer"]').click();
 await page.reload();await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
 assert.equal(await page.locator('.director-body .attachment-card').count(),8);
 for(const width of [320,390,1280]){
  await page.setViewportSize({width,height:900});
  assert(await page.locator('.director-body').evaluate(n=>n.scrollWidth<=n.clientWidth+1));
 }
 assert.deepEqual(errors,[]);assert.equal(blocked,0);assert(requests.every(r=>r.download!=='true'));
 const selector='chat_file_previews',execution=process.env.V6_BROWSER_EXECUTION_ID;
 for(const check of [
  {operation:'dedicated_tools_first',submit_count:0,result_count:reads},
  {operation:'no_duplicate_side_effects',submit_count:0,result_count:1},
  {operation:'original_identity_preserved',matched_count:1,conversation_id:cid,preview_checks:8,text_bytes:65536,reload_checked:true,close_aborts:true},
 ])console.log(JSON.stringify({event:'browser.contract.assertion',case:selector,execution_id:execution,outcome:'passed',...check}));
 console.log(JSON.stringify({case:selector,passed:true,fidelity:'browser_contract',model_calls:0,sql_calls:0,blocked_external_requests:blocked,writes:0,reads}));
 console.log('PASS: saved reply attachments, real MP4/WAV playback, image modal, native PDF URL, bounded text/HTML escaping, unsupported office download, cancellation, old history, node preservation, reload and mobile widths');
}finally{await browser.close();}})().catch(error=>{console.error(error);process.exitCode=1});
