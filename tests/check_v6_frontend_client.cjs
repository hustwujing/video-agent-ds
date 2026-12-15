// Isolated browser fixtures: verifies V6 presentation without production writes.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, args: ['--no-sandbox']});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', error => errors.push(error.message));
    let requests = 0;
    await page.route('**/api/**', async route => {
      requests++;
      const path = new URL(route.request().url()).pathname;
      const json = path.endsWith('/limits') ? {browser:{idle_poll_ms:60000,queue_poll_ms:15000},sandbox_harnesses:[]} :
        path.endsWith('/conversations') ? [{id:'v6',title:'V6 fixture'}] :
        path.endsWith('/history') ? {events:[],more:false} : {running:false,queued:false,cursor:0};
      await route.fulfill({json});
    });
    await page.goto(process.env.TEST_BASE);
    await page.waitForFunction(() => activeTab()?.lastSyncedAt);
    await page.evaluate(() => {
      activeTab().view = {overview:{title:'测试'},readable_shots:[],artifacts:[{id:'test',folder:'refs',kind:'image',label:'参考'}]};
      renderTopTabs(); renderArchiveStrip();
      window.archiveNode = document.querySelector('#archive .shelf-print');
    });
    await page.locator('#archive').waitFor({state:'visible'});
    await page.waitForTimeout(1500);
    await page.evaluate(() => { for(let i=0;i<20;i++) renderArchiveStrip(); });
    assert(await page.evaluate(() => archiveNode === document.querySelector('#archive .shelf-print')), 'refresh recreated archive media');
    await page.locator('#archive').waitFor({state:'hidden',timeout:2200});
    assert.equal(await page.locator('.file-progress').count(), 0, 'fabricated stage percentage');
    await page.locator('#top [data-a="toggleArchive"]').click();
    await page.waitForTimeout(3100);
    assert(await page.locator('#archive').isVisible(), 'manual expansion auto collapsed');
    const before = requests;
    await page.locator('#archive [data-a="openCloud"]').click();
    await page.getByText('剧本',{exact:true}).waitFor();
    await page.getByText('音频',{exact:true}).waitFor();
    assert.equal(requests,before,'opening local directory triggered remote scan');
    await page.locator('button[data-a="closeLayer"]').first().click();
    await page.evaluate(() => {
      const card={id:'choice',revision:1,status:'pending',title:'角色选择',media_modality:'image',selection_mode:'single',allow_custom:true,
        options:[{id:'one',ref_token:'character:one',label:'角色一',media:[]},{id:'two',label:'角色二',media:[]}]};
      applyInteractionSnapshot(activeTab(), card); renderStudioEvents(activeTab());
    });
    assert.equal(await page.locator('.avatar-grid .interaction-option').count(),2);
    await page.locator('[data-a="interactionEditRequirements"]').click();
    assert(await page.locator('[data-interaction-text]').evaluate(node => document.activeElement === node));
    await page.locator('[data-interaction-text]').fill('只修改服装');
    await page.evaluate(() => { renderStudioEvents(activeTab()); });
    assert.equal(await page.locator('[data-interaction-text]').inputValue(),'只修改服装');
    await page.evaluate(() => {
      applyInteractionSnapshot(activeTab(), {id:'video-choice',revision:1,status:'pending',title:'参考视频',media_modality:'video',selection_mode:'single',
        options:[{id:'v',label:'参考原片',media:[{kind:'source',url:'https://example.com/reference'}]}]});
      renderStudioEvents(activeTab());
    });
    assert.equal(await page.locator('.reference-list a').getAttribute('rel'),'noopener noreferrer');
    for (const width of [320,390]) {
      await page.setViewportSize({width,height:700});
      assert(await page.locator('.avatar-grid').evaluate(node => node.scrollWidth <= node.clientWidth), 'mobile grid overflow');
    }
    const text=await page.evaluate(() => renderQcCardHtml({report:{engine:'L0',verdict:'pass',tech_checks:{has_audio:true},audit_scope:{audio_evidence:'technical_only',semantic_review:false}}}));
    assert(text.includes('基础技术检查') && text.includes('未听验台词'));
    assert(!text.includes('纯视觉/配乐') && !text.includes('已完成音视频核验'));
    const audits = await page.evaluate(() => [true,false,null].map(tech_ok => renderL0Audit({tech_ok,semantic_reviewed:false,tech_blockers:[],tech_warnings:[]})));
    assert(audits[0].includes('技术检查通过') && audits[1].includes('发现问题') && audits[2].includes('未完成'));
    assert(audits.every(text => text.includes('未验证内容、台词或口型')));
    await page.evaluate(() => {
      S.modal={type:'preview',artifact:{id:'shot:test',kind:'video',label:'测试镜头',takes:[{},{}],active_take_index:1,l0_tech_audit:{tech_ok:true}},takeIdx:0};
      renderLayer();
    });
    assert.equal(await page.locator('[data-render-key="l0-audit"]').count(),0,'current Take audit leaked onto old Take');
    await page.evaluate(() => {S.modal.takeIdx=1; renderLayer();});
    assert.equal(await page.locator('[data-render-key="l0-audit"]').count(),1);
    assert.deepEqual(errors,[]);
    console.log('PASS: archive intro bounded to 3s across refresh, manual expansion, stable DOM, no extra fetch, folders, character/video cards, draft focus, mobile and L0 evidence');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
