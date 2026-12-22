/* One open statement. No polling or browser storage of financial data. */
const CreditPanel = (() => {
  const kinds = {grant: "发放", freeze: "冻结", settle: "核销", release: "解冻", refund: "退款"};
  const bearer = {pending: "待结算", none: "无需承担", user: "用户承担", shared: "双方承担", platform: "平台承担"};
  const labels = {quoted: "原冻结", frozen: "冻结中", settled: "已核销", released: "已解冻", refunded: "已退款", net: "实际消费"};
  const stages = ["preparing", "provider_submitting", "provider_accepted", "provider_unconfirmed",
    "artifact_downloading", "artifact_pending", "completed", "failed", "cancelled", "expired"];
  const key = id => typeof id === "string" && /^[A-Za-z0-9_.:-]{1,96}$/.test(id) && ![".", ".."].includes(id);
  const text = str => typeof str === "string" && str.trim().length > 0 && str.length <= 160;
  const time = str => text(str) && Number.isFinite(Date.parse(str));
  const date = str => new Date(str).toLocaleString("zh-CN", {hour12: false});
  const amount = x => typeof x === "string" && /^(0|[1-9]\d{0,13})\.\d{4}$/.test(x);
  const units = x => BigInt(x.replace(".", ""));
  const fmt = x => x.replace(/\.?0+$/, "");
  const version = x => typeof x === "string" && /^(0|[1-9]\d{0,18})$/.test(x);
  const account = body => typeof body.account_ref === "string" && /^[a-f0-9]{24}$/.test(body.account_ref);

  function balance(row) {
    return account(row) && version(row.version) && amount(row.available) && amount(row.frozen) &&
      (row.account_exists === true || (row.account_exists === false && row.version === "0" &&
        !units(row.available) && !units(row.frozen)));
  }

  function movement(row) {
    if (!row || !Object.hasOwn(kinds, row.kind) || !version(row.version) || !BigInt(row.version) ||
        !time(row.created_at) || !text(row.reason_message) ||
        !(row.kind === "grant" ? row.order_key === null : key(row.order_key)) ||
        !(["grant", "freeze"].includes(row.kind) ? row.target === null : key(row.target)) ||
        ![row.amount, row.available_before, row.available_after, row.frozen_before, row.frozen_after].every(amount)) return false;
    const n = units(row.amount);
    const da = units(row.available_after) - units(row.available_before);
    const df = units(row.frozen_after) - units(row.frozen_before);
    if (row.kind === "freeze") return n > 0n && da === -n && df === n;
    if (row.kind === "settle") return n > 0n && !da && df === -n;
    return n > 0n && da === n && df === (row.kind === "release" ? -n : 0n);
  }

  function transactions(page, size) {
    return account(page) && page.page_size === size && Array.isArray(page.items) && page.items.length <= size &&
      page.items.every((row, index) => movement(row) && (!index || BigInt(page.items[index-1].version) > BigInt(row.version))) &&
      (page.has_more === true ? page.items.length === size && typeof page.next_cursor === "string" &&
        /^[\w-]{1,128}$/.test(page.next_cursor) : page.has_more === false && page.next_cursor === null);
  }

  function amounts(row) {
    return Object.keys(labels).every(field => amount(row[field])) &&
      units(row.quoted) === units(row.frozen) + units(row.settled) + units(row.released) &&
      units(row.net) === units(row.settled) - units(row.refunded);
  }

  function item(row) {
    if (!row || !key(row.target) || !["image", "video"].includes(row.media) || !amounts(row) ||
        !time(row.deadline) || !text(row.stage_message) || !text(row.reason_message) ||
        !Object.hasOwn(bearer, row.bearer) || !stages.includes(row.stage)) return false;
    if (row.state === "frozen") return row.bearer === "pending" && row.difference === null && row.quoted === row.frozen;
    if (units(row.frozen) || !amount(row.difference) || units(row.difference) !== units(row.quoted) - units(row.net)) return false;
    if (row.state === "released") return !units(row.settled) && ["none","platform"].includes(row.bearer);
    return row.state === "settled" && row.stage === "completed" && units(row.settled) > 0n &&
      ["user", "platform", "shared"].includes(row.bearer);
  }

  function order(body, id) {
    return account(body) && body.order_key === id && time(body.created_at) && version(body.version) && amounts(body) &&
      Array.isArray(body.items) && body.items.length > 0 && body.items.length <= 100 && body.items.every(item) &&
      new Set(body.items.map(row => row.target)).size === body.items.length &&
      Object.keys(labels).every(field => units(body[field]) === body.items.reduce((sum, row) => sum + units(row[field]), 0n));
  }

  const button = (action, label, id="") =>
    `<button class="chip" type="button" data-credit="${action}" data-id="${esc(id)}">${label}</button>`;
  function breakdown(row) {
    return `<dl class="credit-figures">${Object.entries(labels).map(([field, label]) =>
      `<div><dt>${label}</dt><dd>${fmt(row[field])}</dd></div>`).join("")}</dl>`;
  }
  function detail(body) {
    return `<div class="credit-toolbar">${button("back", "返回流水")}${button("order", "刷新订单", body.order_key)}</div>
      <h3>订单明细 · ${body.items.length} 项</h3><small>${esc(body.order_key)} · ${date(body.created_at)}</small>
      ${breakdown(body)}
      <p>实际消费为核销扣除退款后的积分。未交付的项目如有费用，由平台承担。</p>
      ${body.items.map(row => `<article>
        <div class="credit-toolbar"><b>${row.media === "image" ? "图片" : "视频"} · ${esc(row.target)}</b>
          <strong>${bearer[row.bearer]}</strong></div>
        <p>${esc(row.stage_message)}${row.reason_message === row.stage_message ? "" : " · " + esc(row.reason_message)}</p>
        ${breakdown(row)}
        ${row.difference !== null ? `<small>报价与实扣差额 ${fmt(row.difference)} 积分</small>` : ""}
        <small>冻结截止 ${date(row.deadline)}</small>
      </article>`).join("")}`;
  }

  function statement(summary, page, number, previous) {
    const entries = page.items.map(row => `<article>
      <div class="credit-toolbar"><b>${kinds[row.kind]} · ${fmt(row.amount)} 积分</b>
      ${row.order_key ? button("order", "订单明细", row.order_key) : ""}</div>
      <p>${esc(row.reason_message)}${row.target ? " · " + esc(row.target) : ""}</p>
      <div class="credit-change"><span>可用 ${fmt(row.available_before)} → ${fmt(row.available_after)}</span>
        <span>冻结 ${fmt(row.frozen_before)} → ${fmt(row.frozen_after)}</span></div>
      <small>${date(row.created_at)} · 流水 ${row.version}</small>
    </article>`).join("");
    return `<div class="credit-summary"><div>可用积分<strong>${fmt(summary.available)}</strong></div>
      <div>冻结中<strong>${fmt(summary.frozen)}</strong></div></div>
      <p>${summary.account_exists ? "冻结只是预留，交付后才扣除积分。" : "尚未收到积分。"}</p>
      <div class="credit-toolbar"><h3>积分流水</h3>${button("refresh", "刷新")}</div>
      ${entries || "<p>暂无积分流水</p>"}
      <div class="credit-toolbar">${previous ? button("prev", "上一页") : number > 1 ? button("refresh", "回到首页") : ""}
      ${number > 1 || page.has_more ? `<span>第 ${number} 页</span>` : ""}
      ${page.has_more ? button("next", "下一页") : ""}</div>`;
  }

  function mount(host, panel) {
    if (S.creditAbort === panel.abort && host.querySelector(".credit-panel")) return;
    S.creditAbort?.abort();
    S.creditAbort = panel.abort;
    host.innerHTML = wrapSheet("我的积分", `<div class="credit-panel">
      <div role="status"></div><div data-credit-content></div></div>`, true);
    const root = $(".credit-panel", host), status = $('[role="status"]', root), content = $("[data-credit-content]", root);
    const scroll = root.closest(".sheet-scroll");
    const size = Math.min(10, S.bootstrapLimits?.pagination?.max_page_size || 100);
    const alive = () => S.modal === panel && root.isConnected && !panel.abort.signal.aborted;
    const api = (path, valid, signal) => BackendAdapter.json("credits/" + path, {signal},
      {valid, message:"积分记录未能核实，请重新查询"});
    let summary, page, number=1, cursor="", prior=[], at=0, busy=false, latest=0n, retry;
    function show(markup, top=0) {
      content.innerHTML = markup;
      scroll.scrollTop = top;
    }
    function list() {
      return statement(summary, page, number, prior.length);
    }
    function changed() {
      content.replaceChildren();
      status.textContent = "登录账号已变更，请关闭后重新打开我的积分。";
    }
    async function load(action, id) {
      if (busy || !alive()) return;
      if (action === "back" && BigInt(summary.version) === latest) {
        status.textContent = "";
        show(list(), at);
        return;
      }
      busy = true;
      const back = action === "back";
      const signal = AbortSignal.any([panel.abort.signal, AbortSignal.timeout(S.browser.request_timeout_ms || 30000)]);
      status.textContent = "正在查询积分…";
      root.setAttribute("aria-busy", "true");
      try {
        if (action === "order") {
          const current = await api("orders/" + encodeURIComponent(id), row => order(row, id), signal);
          if (!alive()) return;
          if (summary.account_ref !== current.account_ref) return changed();
          if (BigInt(current.version) < latest) throw new Error("订单版本已过期，请刷新查询");
          latest = BigInt(current.version);
          if (!content.querySelector('[data-credit="back"]')) at = scroll.scrollTop;
          show(detail(current));
        } else {
          const fresh = action === "refresh" || back || (action === "prev" && prior.at(-1) === "");
          const next = fresh ? "" : action === "prev" ? prior.at(-1) : page.next_cursor;
          const result = await api("transactions?page_size=" + size + (next ? "&cursor=" + encodeURIComponent(next) : ""),
            row => transactions(row, size), signal);
          if (!alive()) return;
          if (summary && summary.account_ref !== result.account_ref) return changed();
          const top = fresh ? await api("balance", balance, signal) : summary;
          if (!alive()) return;
          if (top.account_ref !== result.account_ref) return changed();
          const first = result.items[0];
          if (BigInt(top.version) < latest || (fresh && ((first?.version || "0") !== top.version ||
              (first && (first.available_after !== top.available || first.frozen_after !== top.frozen)))) ||
              (!fresh && (!first || BigInt(first.version) > latest)) ||
              (action === "next" && BigInt(first.version) >= BigInt(page.items.at(-1).version)))
            throw new Error("积分记录已变化，请刷新查看最新流水");
          if (fresh) { prior=[]; number=1; }
          else if (action === "prev") { prior.pop(); number--; }
          else { prior.push(cursor); prior=prior.slice(-32); number++; }
          latest=BigInt(top.version);
          summary=top; page=result; cursor=next;
          show(list());
        }
        status.textContent = "";
      } catch (error) {
        if (!alive()) return;
        if (error.status === 401) return changed();
        const message = error.name === "TimeoutError" ? "积分查询超时，请稍后重试" : error.message;
        retry = () => load(action, id);
        status.innerHTML = `<span role="alert">${esc(message)}</span> ${button("retry", "重试")}`;
        scroll.scrollTop = 0;
      } finally {
        busy = false;
        root.removeAttribute("aria-busy");
      }
    }
    root.addEventListener("click", event => {
      const control = event.target.closest("[data-credit]");
      if (!control || busy) return;
      const {credit, id} = control.dataset;
      if (credit === "retry") retry?.();
      else void load(credit, id);
    });
    void load("refresh");
  }
  return {mount};
})();
