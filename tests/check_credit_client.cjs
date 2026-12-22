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
const selector = process.argv[2];
const {begin} = require("./browser_contract_trace.cjs");
const T = "transactions?page_size=1", B = "balance", O = "orders/" + order_key;
const routes = {
  credit_ui_snapshot_conflict: [T,B,T+"&cursor=next",T,B,T,B],
  credit_ui_refund_detail_narrow: [T,B,O,O],
  credit_ui_order_wrong_id: [T,B,O,O,O],
  credit_ui_stale_order: [T,B,O,O],
  credit_ui_malformed_amount: [T,B,T,T,B],
  credit_ui_invalid_balance: [T,B,T,B,T,B],
  credit_ui_invalid_order_total: [T,B,O,O],
  credit_ui_duplicate_target: [T,B,O,O],
  credit_ui_balance_account_changed: [T,B,T,B],
  credit_ui_history_account_changed: [T,B,T],
  credit_ui_order_account_changed: [T,B,O],
  credit_ui_late_reply: [T,B,O,T,B],
};
assert(Object.hasOwn(routes, selector));

(async () => {
  const finish = begin(selector, "chromium.frontend");
  const errors = [], calls = [], writes = [], origins = new Set();
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH, args:["--no-sandbox"]});
  try {
    const page = await browser.newPage({viewport:{width:320,height:640},serviceWorkers:"block"});
    page.setDefaultTimeout(5000);
    page.on("pageerror", e => errors.push(e.message));
    let answer = order, history = page1, summary = balance;
    await page.route("**/*", async route => {
      const request = route.request(), url = new URL(request.url()), path = url.pathname;
      if (url.origin !== base.origin) {
        errors.push("Unexpected remote request");
        return route.abort();
      }
      if (!path.includes("/api/")) return route.continue();
      if (request.method() !== "GET") writes.push(path);
      let json = {};
      if (path.endsWith("/limits")) json = {browser:{request_timeout_ms:4000,idle_poll_ms:60000,
        activity_poll_ms:60000}, pagination:{max_page_size:1}, sandbox_harnesses:[]};
      if (path.endsWith("/conversations")) json = [{id:"b".repeat(32), title:"积分测试"}];
      if (path.endsWith("/studio/presets")) json = {items:[],page:1,has_more:false};
      if (path.endsWith("/agent-settings/profiles")) json = {items:[],page:1,has_more:false};
      if (path.endsWith("/history")) json = {events:[],more:false,cursor:0};
      if (path.endsWith("/activity")) json = {running:false,queued:false,cursor:0};
      if (path.includes("/credits/")) {
        assert(calls.length < 16);
        assert(path.startsWith("/api/credits/"));
        calls.push(path.slice("/api/credits/".length) + url.search);
        origins.add(url.origin);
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
    const refund = {refunded:"1.5000",net:"2.5000"};
    const shared = {...order, ...refund, items:[{...item,...refund,difference:"1.5000",bearer:"shared",reason_message:"已部分退款"}]};
    const showOrder = async () => {
      await control("order").click();
      await control("back").waitFor();
      assert.match(await read(), /实际消费/);
    };
    const retry = async () => {
      await control("retry").waitFor();
      assert.match(await read(), /trace-fixture/);
    };
    const changed = async () => {
      await panel.getByText(/登录账号已变更/).waitFor();
      assert.doesNotMatch(await read(), /1\.0001|订单明细/);
    };
    switch (selector) {
      case "credit_ui_snapshot_conflict":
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
        break;
      case "credit_ui_refund_detail_narrow": {
        await showOrder();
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
        answer = shared;
        await control("order").click();
        await panel.getByText("双方承担").waitFor();
        assert.match(await read(), /2\.5/);
        await control("back").click();
        await control("next").waitFor();
        break;
      }
      case "credit_ui_order_wrong_id":
        await showOrder();
        answer = {...order, order_key:"other"};
        await control("order").click();
        await retry();
        assert.match(await read(), /用户承担/);
        answer = shared;
        await control("retry").click();
        await panel.getByText("双方承担").waitFor();
        assert.match(await read(), /2\.5/);
        break;
      case "credit_ui_stale_order":
        answer = shared;
        await showOrder();
        answer = {...order, version:"2"};
        await control("order").click();
        await control("retry").waitFor();
        assert.match(await read(), /订单版本已过期/);
        assert.match(await read(), /双方承担/);
        break;
      case "credit_ui_malformed_amount":
      case "credit_ui_invalid_balance": {
        if (selector === "credit_ui_malformed_amount") history = {...page1, items:[{...movement, amount:4}]};
        else summary = {...balance, available:"0"};
        await control("refresh").click();
        await retry();
        const available = panel.locator(".credit-summary strong").first();
        assert.equal(await available.innerText(), "1.0001");
        assert.match(await read(), /流水 3/);
        // Retry removes the error immediately. Only a new, matching pair of
        // snapshots proves the second GET finished and the panel recovered.
        summary = {...balance, version:"4", available:"2.0001"};
        history = {...page1, items:[{...movement, version:summary.version, kind:"grant",
          order_key:null, target:null, amount:"1.0000", reason_message:"已发放",
          available_before:balance.available, available_after:summary.available, frozen_before:balance.frozen}]};
        await control("retry").click();
        await panel.locator(".credit-summary").getByText("2.0001", {exact:true}).waitFor();
        assert.equal(await available.innerText(), "2.0001");
        assert.match(await read(), /流水 4/);
        assert.equal(await panel.getAttribute("aria-busy"), null);
        assert.equal(await panel.getByRole("status").innerText(), "");
        assert.equal(await control("retry").count(), 0);
        break;
      }
      case "credit_ui_invalid_order_total":
      case "credit_ui_duplicate_target":
        answer = selector === "credit_ui_invalid_order_total"
          ? {...order, ...refund}
          : {...order, quoted:"8.0000", settled:"8.0000", net:"8.0000", items:[item, item]};
        await control("order").click();
        await retry();
        assert.equal(await control("back").count(), 0);
        assert.doesNotMatch(await read(), /订单明细 ·|用户承担/);
        answer = order;
        await control("retry").click();
        await control("back").waitFor();
        assert.match(await read(), /用户承担/);
        break;
      case "credit_ui_balance_account_changed":
        summary = {...balance,account_ref:"b".repeat(24)};
        await control("refresh").click();
        await changed();
        break;
      case "credit_ui_history_account_changed":
        history = {...page1,account_ref:"b".repeat(24)};
        await control("refresh").click();
        await changed();
        break;
      case "credit_ui_order_account_changed":
        answer = {...order,account_ref:"b".repeat(24)};
        await control("order").click();
        await changed();
        break;
      case "credit_ui_late_reply":
        // Hold the original validated browser response until the next dialog opens.
        await page.evaluate(() => {
          const original = BackendAdapter.json.bind(BackendAdapter);
          BackendAdapter.json = async (path,...args) => {
            const result = await original(path,...args);
            if (path.startsWith("credits/orders/")) {
              await new Promise(resolve => { window.releaseOldOrder = resolve; });
            }
            return result;
          };
        });
        await control("order").click();
        await page.waitForFunction(() => typeof window.releaseOldOrder === "function");
        await close();
        await open();
        await page.evaluate(() => window.releaseOldOrder());
        assert.equal(await control("back").count(),0);
        assert.match(await read(), /1\.0001/);
        break;
      default:
        assert.fail("Unknown credit UI case");
    }
    await page.keyboard.press("Escape");
    await panel.waitFor({state:"detached"});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
  finish({
    route() {
      assert.deepEqual([...origins], [base.origin]);
      assert.deepEqual(calls, routes[selector]);
      return calls.length;
    },
    unique() {
      assert.deepEqual(writes, []);
      return writes.length;
    },
    identity() {
      assert.deepEqual(calls.filter(x => x.startsWith("orders/")), routes[selector].filter(x => x === O));
      assert.equal(calls[0], T);
      assert.equal(calls[1], B);
      return calls.length;
    }
  });
})().catch(error=>{console.error(error); process.exitCode=1;});
