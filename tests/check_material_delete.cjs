const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();let deletes=0;
  let rows=[{id:'managed',kind:'blueprint',title:'可管理模板',can_manage:true},{id:'foreign',kind:'character',title:'其他用户素材',can_manage:false},{id:'system',kind:'shared',title:'系统基础资源',can_manage:true}].map(r=>({...r,readiness:'ready',tags:[],file_count:1,size_bytes:100,description:'',preview_url:null}));
  await page.route('**/api/library/**',async route=>{
   const req=route.request(),path=new URL(req.url()).pathname;
   if(req.method()==='DELETE'){deletes++;assert(path.endsWith('/managed'));rows=rows.filter(r=>r.id!=='managed');return route.fulfill({json:{deleted:true,revision:2}})}
   if(path.endsWith('/items'))return route.fulfill({json:{items:rows,total:rows.length,counts:{blueprint:1,character:1,shared:1},revision:1}});
   const row=rows.find(r=>path.endsWith('/'+r.id));return route.fulfill({json:{...row,file_index:[],entity_id:row?.id,revision:1,permission_hint:row?.can_manage?'':'仅上传者可修改或删除这份素材。'}});
  });
  await page.goto(process.env.TEST_BASE||'http://127.0.0.1:3460/library.html');
  await page.locator('[data-item="managed"] [data-delete]').waitFor();
  assert.equal(await page.locator('[data-item="foreign"] [data-delete]').count(),0);
  assert.equal(await page.locator('[data-item="system"] [data-delete]').count(),0);
  page.once('dialog',dialog=>dialog.dismiss());await page.locator('.card-delete').click();assert.equal(deletes,0);
  assert.equal(await page.locator('#detail[open]').count(),0,'delete click opened detail instead');
  page.once('dialog',dialog=>dialog.accept());await page.locator('.card-delete').click();
  await page.locator('[data-item="managed"]').waitFor({state:'detached'});assert.equal(deletes,1);
  await page.locator('[data-item="foreign"]').click();await page.locator('#detail[open] .readonly-note').waitFor();
  assert.equal(await page.locator('#detail [data-delete]').count(),0);
  console.log('PASS: visible card delete, cancel keeps item, confirm deletes once, permissions and system protections retained');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
