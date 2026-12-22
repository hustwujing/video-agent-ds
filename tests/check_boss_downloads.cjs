// Chromium redirect and CORS fixture only. Both origins are isolated, without a bucket or credentials.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const https = require('node:https');
const path = require('node:path');
const {chromium} = require('playwright');
const {begin} = require('./browser_contract_trace.cjs');
const {downloadChecks, failed} = require('./browser_fixture_checks.cjs');

const project = path.resolve(__dirname, '..');
const cid = 'a'.repeat(32), aid = 'b'.repeat(32), item = 'c'.repeat(32), job = 'd'.repeat(32);
const asset = '/api/conversations/' + cid + '/assets/' + aid;
const work = '/api/conversations/' + cid + '/workspace-media';
const itemPath = '/api/library/items/' + item, exportPath = '/api/library/exports/' + job;
const zip = Buffer.from('PK-owned-browser-fixture');
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aUpQAAAAASUVORK5CYII=','base64');
const preview = Buffer.from('平台预览 <test>');
const detail = {id:job,scope:'all',status:'completed',phase:'completed',total:1,
  processed:1,byte_count:zip.length,download_url:'.'+exportPath+'/download'};
const reads = [], remote = [], downloads = [], errors = [];
let behavior = 'ok', site, files, policy;
const header = {'Cache-Control':'private, no-store','Referrer-Policy':'no-referrer'};

function certificate() {
  const tmp = path.join(project, '.data', 'tmp');
  fs.mkdirSync(tmp, {recursive:true});
  const dir = fs.mkdtempSync(path.join(tmp,'browser-tls-'));
  try {
    const key = path.join(dir,'fixture.key');
    const cert = execFileSync('openssl',['req','-x509','-newkey','rsa:2048','-nodes','-days','1',
      '-keyout',key,'-subj','/CN=*.fixture.test'],{timeout:10000,stdio:['ignore','pipe','ignore']});
    return {key:fs.readFileSync(key),cert};
  } finally { fs.rmSync(dir,{recursive:true,force:true}); }
}

function reply(req,res) {
  const url = new URL(req.url,site), name=url.pathname, method=req.method;
  if (!name.startsWith('/api/')) {
    const rel = name.slice(1) || 'index.html';
    if (!/^(?:vendor\/)?[\w.-]+\.(js|css|html)$/.test(rel)) return res.writeHead(404).end();
    res.writeHead(200,{'Content-Type':{'.js':'text/javascript','.css':'text/css','.html':'text/html'}[path.extname(rel)],
      'Content-Security-Policy':policy});
    return res.end(fs.readFileSync(path.join(project,'frontend',rel)));
  }
  if (reads.length >= 500 || errors.length >= 32) {
    if (errors.length < 32) errors.push('API observation limit');
    return res.writeHead(503).end();
  }
  if (!['GET','HEAD'].includes(method) || req.headers.cookie!=='session=app') {
    errors.push('unexpected API request');
    return res.writeHead(403).end();
  }
  reads.push({name,method,download:url.searchParams.get('download')});
  const json = data=>res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify(data));
  if (name==='/api/limits') return json({browser:{idle_poll_ms:60000,request_timeout_ms:1500},direct_upload:true,boss_origin:files});
  if (name==='/api/conversations') return json([{id:cid,title:'文件下载'}]);
  if (name.endsWith('/history')) return json({events:[{seq:1,kind:'assistant.message',turn_id:'original',
    payload:{text:'附件',assets:[{id:aid,name:'notes.txt',media_type:'text/plain',url:'.'+asset}]}}],more:false});
  if (name.endsWith('/activity')) return json({running:false,queued:false,cursor:0});
  if (name==='/api/library/items') return json({items:[{id:item,title:'示例',kind:'blueprint',file_count:1,
    size_bytes:zip.length,tags:[],preview_url:'.'+itemPath+'/preview'}],counts:{blueprint:1},revision:1});
  if (name==='/api/library/exports') return json({owner_id:cid,items:[detail],poll_seconds:60});
  if (name===exportPath && behavior!=='control-redirect') return json(detail);
  let kind;
  if (name===asset) kind=url.searchParams.has('download')?'attachment':'text';
  else if (name===work && url.searchParams.get('path')==='作品/clip #1.mp4') kind='workspace';
  else if (name===itemPath+'/preview') kind='image';
  else if (name===itemPath+'/download') kind='package';
  else if (/^\/api\/library\/examples\/\w+\/download$/.test(name)) kind='example';
  else if (name===exportPath+'/download') kind='export';
  else if (name===exportPath) kind='forbidden';
  else return json([]);
  if (behavior==='login') return res.writeHead(401,{'X-Auth-Reason':'session_expired'}).end();
  if (behavior==='denied') return res.writeHead(403).end();
  if (behavior==='empty') return res.writeHead(416,{'Content-Range':'bytes */0'}).end();
  reads.at(-1).redirect=kind;
  return res.writeHead(307,{...header,Location:files+'/'+kind+'?fixtureTicket='+reads.length}).end();
}

function follow(req,res) {
  const url=new URL(req.url,files), kind=url.pathname.slice(1);
  if (remote.length >= 500 || errors.length >= 32) {
    if (errors.length < 32) errors.push('redirect observation limit');
    return res.writeHead(503).end();
  }
  const headers=req.headers;
  if (kind==='favicon.ico' && req.method==='GET' && !headers.referer && !headers.authorization &&
      !headers.cookie?.includes('session=')) return res.writeHead(404).end();
  if (req.method!=='GET' || !url.searchParams.has('fixtureTicket') ||
      headers.cookie?.includes('session=') || headers.authorization || headers.referer || kind==='forbidden') {
    errors.push('wrong method, destination or credentials');
    return res.writeHead(403).end();
  }
  remote.push({kind,sequence:Number(url.searchParams.get('fixtureTicket'))});
  if (kind==='text') {
    if (headers.cookie || headers.origin!==site || headers.range!=='bytes=0-65535') errors.push('unexpected preview request');
    const cors = behavior==='cors' ? {} : {'Access-Control-Allow-Origin':site};
    if (behavior==='expired') return res.writeHead(401,{...cors,'Content-Type':'application/json'})
      .end('{"error":{"message":"foreign-secret","code":"session_expired"}}');
    const body = behavior==='long' ? Buffer.alloc(65536,65) : preview;
    res.writeHead(206,{...cors,...header,'Content-Length':body.length,
      'Content-Range':'bytes 0-'+(body.length-1)+'/'+(behavior==='long'?99999:body.length)});
    if (behavior==='interrupted') {
      res.write(body.subarray(0,3));
      return setTimeout(()=>res.destroy(),50);
    }
    if (behavior==='timeout') return;
    return res.end(body);
  }
  if (behavior==='expired-file') return res.writeHead(403,header).end('expired');
  // No CORS permission on images or native downloads. HEAD must stop at the platform.
  if (kind==='image') return res.writeHead(200,{...header,'Content-Type':'image/png'}).end(png);
  res.writeHead(200,{...header,'Content-Type':'application/octet-stream','Content-Length':zip.length,
    'Content-Disposition':'attachment; filename="'+kind+'.zip"'}).end(zip);
}

async function verify(browser) {
  const page = await browser.newPage({serviceWorkers:'block',ignoreHTTPSErrors:true});
  page.setDefaultTimeout(7000);
  page.on('pageerror',()=>{if (errors.length < 32) errors.push('page error');});
  await page.context().addCookies([{name:'session',value:'app',url:site,httpOnly:true,sameSite:'Strict'},
    {name:'remote',value:'own',url:files,httpOnly:true}]);
  await page.goto(site+'/');
  await page.waitForFunction(()=>activeTab()?.lastSyncedAt);
  async function download(locator,kind) {
    const count=remote.length;
    assert(new URL(await locator.getAttribute('href'),site).origin===site);
    const [file]=await Promise.all([page.waitForEvent('download'),locator.click()]);
    assert.equal(await file.failure(),null);
    assert.equal(file.suggestedFilename(),kind+'.zip');
    assert.deepEqual(fs.readFileSync(await file.path()),zip);
    assert.deepEqual(remote.slice(count).map(row=>row.kind),[kind]);
    assert.equal(new URL(page.url()).origin,site);
    downloads.push(remote[count].kind);
  }
  const link=page.locator('.attachment-card .file-download');
  behavior='denied';
  await link.click();
  await page.waitForFunction(()=>document.querySelector('#toast').textContent.includes('没有权限'));
  assert.equal(remote.length,0);
  behavior='ok';
  await download(link,'attachment');
  const open=page.locator('.attachment-card .attachment-open');
  for (const mode of ['expired','cors','interrupted','timeout','long','empty','ok']) {
    behavior=mode;
    const count=reads.filter(row=>row.name===asset).length;
    await open.click();
    await page.waitForFunction(()=>S.modal?.error||S.modal?.text!==undefined);
    const text=await page.evaluate(()=>S.modal.text);
    if (mode==='ok') assert.equal(text,preview.toString());
    else if (mode==='long') assert.equal(text.length,65536);
    else if (mode==='empty') assert.equal(text,'');
    else {
      assert.equal(text,undefined);
      assert(!/foreign-secret|fixtureTicket/.test(await page.locator('#layer').innerText()));
      assert.equal(await page.locator('#layer .file-download').count(),1);
    }
    await page.locator('#layer button[data-a="closeLayer"]').click();
    assert.equal(reads.filter(row=>row.name===asset).length,count+1);
  }
  await page.evaluate(cid=>{
    S.modal={type:'conversationFiles',cid,files:{assets:[],workspace:[{path:'作品/clip #1.mp4',size_bytes:18}]}};
    renderLayer();
  },cid);
  await download(page.locator('#layer .conversation-file .file-download'),'workspace');
  await page.locator('#layer button[data-a="closeLayer"]').click();
  assert.deepEqual(reads.filter(r=>r.name===work || r.download==='true').map(r=>r.method),['HEAD','HEAD','GET','HEAD','GET']);
  behavior='login';
  await link.click();
  await page.waitForURL(url=>url.pathname==='/login.html' && url.searchParams.get('reason')==='session_expired' && url.searchParams.get('conversation')===cid);
  behavior='ok';
  await page.goto(site+'/library.html');
  await page.waitForFunction(()=>document.querySelector('#grid img')?.naturalWidth>0);
  behavior='expired-file';
  const pack=page.locator('#grid [data-download]');
  const [failed]=await Promise.all([page.context().waitForEvent('page',{timeout:5000}),pack.click()]);
  await failed.waitForLoadState();
  assert.equal(await failed.evaluate(()=>window.opener),null);
  assert.equal(await failed.locator('body').innerText(),'expired');
  await failed.close();
  assert.equal(new URL(page.url()).pathname,'/library.html');
  assert.equal(remote.filter(row=>row.kind==='package').length,1);
  behavior='ok';
  await download(pack,'package');
  await page.locator('#open-upload').click();
  await download(page.locator('.example-link').first(),'example');
  await page.keyboard.press('Escape');
  await page.locator('#open-export-center').click();
  const result=page.locator('#export-center [data-download]');
  behavior='control-redirect';
  await result.click();
  await page.waitForFunction(()=>document.querySelector('#toast').textContent.includes('任务中心'));
  assert.equal(remote.filter(r=>r.kind==='export').length,0);
  behavior='ok';
  await download(result,'export');
  assert.equal(remote.length,new Set(remote.map(row=>row.sequence)).size);
  assert(!await page.evaluate(()=>[document.body.innerHTML,JSON.stringify(sessionStorage),JSON.stringify(localStorage)]
    .some(value=>value.includes('fixtureTicket'))));
  assert.deepEqual(errors,[]);
}

(async()=>{
  const finish=begin(path.basename(__filename),'chromium.boss_downloads');
  const tls=certificate();
  const servers=[reply,follow].map(handler=>https.createServer(tls,handler));
  let browser;
  try {
    for(const server of servers)await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
    site='https://app.fixture.test:'+servers[0].address().port;
    files='https://files.fixture.test:'+servers[1].address().port;
    policy=execFileSync('python3',['-B','-c',
      'import sys;from shared.web_policy import content_security_policy;print(content_security_policy(sys.argv[1]))',files],
      {cwd:project,encoding:'utf8',timeout:5000}).trim();
    browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox','--no-proxy-server',
      '--host-resolver-rules=MAP *.fixture.test 127.0.0.1,MAP * ~NOTFOUND']});
    await verify(browser);
  }finally{
    try {await browser?.close();}
    finally {
      for(const server of servers)if(server.listening)await new Promise(resolve=>{
        server.close(resolve);
        server.closeAllConnections();
      });
    }
  }
  finish(downloadChecks(reads,remote,downloads,errors));
  console.log('PASS Chromium HTTPS redirects, original authenticated URLs, no CORS HEAD, bounded text, auth isolation, manual recovery, original and exported packages');
})().catch(error=>failed(__filename,error));
