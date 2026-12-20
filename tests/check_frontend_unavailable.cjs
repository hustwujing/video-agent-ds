const contract=require('./browser_contract_trace.cjs').frontend(__filename,['limits'],[]);
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page=contract.page(await browser.newPage());
    const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.goto(process.env.TEST_BASE);
    assert.equal(await page.evaluate(()=>typeof AgentSettingsUI.mount),'function');
    const draft='首页在 API 不可用时仍应可以输入';
    const input=page.locator('#opening-query');
    if(process.env.TEST_ENTRY_WAIT==='1') {
      await page.waitForFunction(()=>S.bootstrapFailures>=1);
      assert(await page.locator('#entry-wait').isVisible());
      assert(await page.locator('#entry-wait-retry').isDisabled());
      await page.locator('#entry-wait-write').click();
      await page.locator('#entry-wait-draft').fill(draft);
      assert.equal(await page.locator('#entry-wait-draft').inputValue(),draft);
      assert.equal(await page.evaluate(()=>localStorage.getItem('xiaobai:entry-draft')),draft);
    } else {
      await input.fill(draft);
      await input.press('Enter');
    }
    await page.waitForFunction(()=>document.querySelector('.opening-status')?.textContent.trim().length>0);
    assert.match(await page.locator('.opening-status').innerText(),/失败|暂不可用|稍后|无法/);
    assert(await input.isVisible());
    assert.equal(await input.inputValue(),draft);
    const styled=await page.locator('#homepage').evaluate(element=>getComputedStyle(element).fontFamily);
    assert(!styled.includes('Times New Roman'),styled);
    assert.deepEqual(errors,[]);
    contract.verify();
    console.log('PASS: API outage leaves homepage styled, input usable and failure feedback visible');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
