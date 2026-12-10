const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try {
    const page=await browser.newPage();
    const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.goto(process.env.TEST_BASE);
    const input=page.locator('#opening-query');
    await input.fill('首页在 API 不可用时仍应可以输入');
    await input.press('Enter');
    await page.waitForFunction(()=>document.querySelector('.opening-status')?.textContent.trim().length>0);
    assert.match(await page.locator('.opening-status').innerText(),/失败|暂不可用|稍后|无法/);
    assert(await input.isVisible());
    assert.equal(await input.inputValue(),'首页在 API 不可用时仍应可以输入');
    const styled=await page.locator('#homepage').evaluate(element=>getComputedStyle(element).fontFamily);
    assert(!styled.includes('Times New Roman'),styled);
    assert.deepEqual(errors,[]);
    console.log('PASS: API outage leaves homepage styled, input usable and failure feedback visible');
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
