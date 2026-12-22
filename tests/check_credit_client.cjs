// Chromium against a loopback static server. All API replies controlled in process.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const base = new URL(process.env.TEST_BASE);
assert.equal(base.hostname, "127.0.0.1");
const stamp = "2026-12-22T08:01:08+00:00";
const account_ref = "a".repeat(24);
const order_key = "direct." + "1".repeat(32);
const balance = {account_ref, account_exists:true, version:"3", available:"1.0001", frozen:"0.0000"};
const movement = {order_key, amount:"4.0000", target:"shot-01", reason_message:"已按实际交付核销",
  created_at:stamp, version:"3", kind:"settle", available_before:"1.0001", available_after:"1.0001",
  frozen_before:"4.0000", frozen_after:"0.0000"};
const page1 = {account_ref, items:[movement], page_size:1, has_more:true, next_cursor:"next"};
const page2 = {...page1, items:[{...movement, version:"2", target:null, kind:"freeze", reason_message:"已冻结",
  available_before:"5.0001", frozen_before:"0.0000", frozen_after:"4.0000"}], has_more:false, next_cursor:null};
const amounts = {quoted:"4.0000", frozen:"0.0000", settled:"4.0000", released:"0.0000", refunded:"0.0000", net:"4.0000"};
const item = {...amounts, target:"shot-01", media:"video", state:"settled", stage:"completed", stage_message:"生成结果已交付",
  reason_message:"按实际交付核销", bearer:"user", deadline:stamp, difference:"0.0000"};
const order = {...amounts, account_ref, version:"3", order_key, created_at:stamp, items:[item]};
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH, args:["--no-sandbox"]});
  try {
    const page = await browser.newPage({viewport:{width:320,height:640},serviceWorkers:"block"});
    page.setDefaultTimeout(5000);
    const errors = [], calls = [], writes = [];
    page.on("pageerror", e => errors.push(e.message));
    let answer = order, history = page1, summary = balance;
    await page.route("**/*", async route => {
      const request = route.request(), url = new URL(request.url()), path = url.pathname;
      if (url.origin !== base.origin) return route.abort();
      if (!path.includes("/api/")) return route.continue();
      if (request.method() !== "GET") writes.push(path);
      let json = {};
      if (path.endsWith("/limits")) json = {browser:{request_timeout_ms:4000,idle_poll_ms:60000,
        activity_poll_ms:60000}, pagination:{max_page_size:1}, sandbox_harnesses:[]};
      if (path.endsWith("/conversations")) json = [{id:"b".repeat(32), title:"积分测试"}];
      if (path.endsWith("/history")) json = {events:[],more:false,cursor:0};
      if (path.endsWith("/activity")) json = {running:false,queued:false,cursor:0};
      if (path.includes("/credits/")) {
        calls.push(path);
        if (path.endsWith("/balance")) json = summary;
        else if (path.endsWith("/transactions")) {
          assert.equal(url.searchParams.get("page_size"), "1");
          json = url.searchParams.get("cursor") === "next" ? page2 : history;
        } else if (path.endsWith("/orders/" + order_key)) json = answer;
        else throw new Error("unexpected credit request");
      }
      return route.fulfill({json,headers:{"X-Trace-Id":"trace-fixture"}});
    });
    await page.goto(base.href);
    await page.waitForFunction(() => typeof activeTab === "function" && activeTab()?.lastSyncedAt);
    const panel = page.locator(".credit-panel");
    const control = name => panel.locator('[data-credit="'+name+'"]');
    const open = async () => {
      await page.click("#btn-studio-settings");
      await page.click('[data-a="openCredits"]');
      await control("refresh").waitFor();
    };
    const close = () => page.click('.sheet [data-a="closeLayer"]');
    const read = () => panel.innerText();
    assert.equal(calls.length, 0);
    await open();
    assert.match(await read(), /1\.0001/);
    await control("next").click();
    await control("prev").waitFor();
    assert.match(await read(), /第 2 页/);
    summary = {...balance, available:"9.0000"};
    await control("prev").click();
    await control("retry").waitFor();
    assert.match(await read(), /积分记录已变化/);
    assert.match(await read(), /第 2 页/);
    summary = balance;
    await control("retry").click();
    await control("next").waitFor();
    await control("order").click();
    await control("back").waitFor();
    assert.match(await read(), /实际消费/);
    assert.match(await read(), /用户承担/);
    const before = calls.length;
    assert(await page.evaluate(() => {
      const original = document.querySelector(".credit-panel");
      renderStudio();
      return original === document.querySelector(".credit-panel");
    }));
    assert.equal(calls.length,before);
    for (const [width,height] of [[320,640],[390,780],[568,280]]) {
      await page.setViewportSize({width,height});
      assert(await panel.evaluate(p => p.scrollWidth <= p.clientWidth+1));
      await control("back").click({trial:true});
    }
    await page.setViewportSize({width:390,height:780});
    answer = {...order, order_key:"other"};
    await control("order").click();
    await control("retry").waitFor();
    assert.match(await read(), /trace-fixture/);
    assert.match(await read(), /用户承担/);
    const refund = {refunded:"1.5000",net:"2.5000"};
    answer = {...order, ...refund, items:[{...item,...refund,difference:"1.5000",bearer:"shared",reason_message:"已部分退款"}]};
    await control("retry").click();
    await panel.getByText("双方承担").waitFor();
    assert.match(await read(), /2\.5/);
    answer = {...order, version:"2"};
    await control("order").click();
    await control("retry").waitFor();
    assert.match(await read(), /双方承担/);
    await control("back").click();
    await control("next").waitFor();
    history = {...page1,items:[{...movement,amount:4}]};
    await control("refresh").click();
    await control("retry").waitFor();
    assert.match(await read(), /1\.0001/);
    history = page1;
    summary = {...balance,account_ref:"b".repeat(24)};
    await control("retry").click();
    await panel.getByText(/登录账号已变更/).waitFor();
    assert.doesNotMatch(await read(), /1\.0001/);
    await close();
    summary = balance;
    await open();
    // Simulate an uncancellable old response after close and a new dialog.
    await page.evaluate(() => {
      const original = BackendAdapter.json.bind(BackendAdapter);
      BackendAdapter.json = (path,...args) => path.startsWith("credits/orders/")
        ? new Promise(resolve => {window.releaseOldOrder=resolve;}) : original(path,...args);
    });
    await control("order").click();
    await page.waitForFunction(() => typeof window.releaseOldOrder === "function");
    await close();
    await open();
    await page.evaluate(row => window.releaseOldOrder(row), order);
    assert.equal(await control("back").count(),0);
    await page.keyboard.press("Escape");
    await panel.waitFor({state:"detached"});
    assert.deepEqual(errors, []);
    assert.deepEqual(writes, []);
    console.log("PASS: credit pagination, detail, refunds, account/version isolation, malformed and late replies, narrow screens");
  } finally { await browser.close(); }
})().catch(error=>{console.error(error); process.exitCode=1;});
