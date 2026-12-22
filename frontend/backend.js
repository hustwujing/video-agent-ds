function loginPage(failure) {
  AuthNotice.redirect(failure);
}

const cancellationMessages = Object.freeze({
  cancelling: "已请求取消，正在等待任务停止", cancelled: "任务已取消",
  completed: "任务已完成，未执行取消", failed: "任务已失败，请查看原任务的失败原因",
  interrupted: "任务已中断，请查看原任务",
});

async function readMutationReceipt(res, {status, valid, message}) {
  return readReceipt(res, body => res.status === status && body && typeof body === "object" &&
    !Array.isArray(body) && !body.error && valid(body), message);
}

function receiptKey(value) {
  return typeof value === "string" && value.trim().length > 0;
}

function validStudioEvent(event) {
  return Number.isSafeInteger(event?.seq) && event.seq > 0 && receiptKey(event.kind) &&
    !!event.payload && typeof event.payload === "object" && !Array.isArray(event.payload);
}

function validHistoryState(state) {
  const identified = rows => Array.isArray(rows) && rows.every(row => receiptKey(row?.id));
  return identified(state?.turns) && identified(state.jobs) && Array.isArray(state.approvals) &&
    state.approvals.every(receiptKey) && (state.interactions === undefined || identified(state.interactions));
}

function validActivity(row) {
  return typeof row?.running === "boolean" && typeof row.queued === "boolean" &&
    Number.isSafeInteger(row.cursor) && row.cursor >= 0;
}

function validRead(path, status, row) {
  const key = path.split("?")[0];
  const page = Array.isArray(row) ? row : row?.items;
  if (status === 202) return key.endsWith("/activity") && row?.state === "refreshing";
  if (status !== 200 || !row || typeof row !== "object") return false;
  // Failed turns are successful reads. Their structured cause must reach action().
  if (row.error && !(/^conversations\/[^/]+\/turns\/[^/]+$/.test(key) &&
      ["failed","cancelled","interrupted"].includes(row.status))) return false;
  if (key === "conversations") return Array.isArray(page) && page.every(item => receiptKey(item?.id));
  if (key === "limits") return !!row.browser && typeof row.browser === "object" &&
    (row.direct_upload === undefined || row.direct_upload === false ||
      (row.direct_upload === true && validBossOrigin(row.boss_origin)));
  if (key === "studio/catalog") return Array.isArray(row.results);
  if (key === "agent-settings/profiles") return Array.isArray(row.items);
  if (key === "studio/presets" || key.endsWith("/runs")) return Array.isArray(page);
  if (Array.isArray(row)) return false;
  const parts = key.split("/");
  if (parts[0] === "conversations" && parts.length === 2) return row.id === decodeURIComponent(parts[1]);
  if (key.endsWith("/activity")) return validActivity(row);
  if (key.endsWith("/history")) return Array.isArray(row.events) &&
    row.events.every((event,i) => validStudioEvent(event) && (!i || event.seq > row.events[i-1].seq)) &&
    (row.state === undefined || validHistoryState(row.state)) &&
    (row.context === undefined || (Array.isArray(row.context) && row.context.every(validStudioEvent))) &&
    (row.cursor === undefined || (Number.isSafeInteger(row.cursor) && row.cursor >= (row.events.at(-1)?.seq || 0)));
  if (key.endsWith("/files")) return Array.isArray(row.assets) && Array.isArray(row.workspace) &&
    row.assets.every(file => receiptKey(file?.id) && Number.isSafeInteger(file.size_bytes) && file.size_bytes >= 0) &&
    row.workspace.every(file => receiptKey(file?.path) && Number.isSafeInteger(file.size_bytes) && file.size_bytes >= 0);
  if (key.endsWith("/view")) return row.run_id === decodeURIComponent(parts.at(-2));
  if (parts[2] === "agent-settings") return row.role === parts[3] && receiptKey(row.owner_id) &&
    Number.isInteger(row.selection?.revision) && Number.isInteger(row.policy?.revision) &&
    Array.isArray(row.policy.allowed_models) && Number.isInteger(row.limits?.profile_page_size);
  if (key.startsWith("agent-settings/builtins/")) return row.role === parts[2] && typeof row.text === "string" &&
    row.reference?.builtin === decodeURIComponent(parts[3]) && row.reference.sha256 === new URLSearchParams(path.split("?")[1]).get("sha256");
  if (key.startsWith("agent-settings/profiles/")) return row.profile_id === parts[2] &&
    row.version === Number(parts[4]) && typeof row.text === "string";
  if (key.startsWith("agent-settings/policies/")) return row.role === parts[2] && Number.isInteger(row.revision) && typeof row.text === "string";
  if (parts[4] === "script-pages") return row.index === Number(parts[5]) && Array.isArray(row.rows);
  return Object.keys(row).length > 0;
}

const BackendAdapter = {
  supportsConversations: true,

  async json(path, options = {}, receipt = {}) {
    const reading = !options.method || options.method === "GET";
    const action = options.method === "POST" && path.endsWith("/studio-actions");
    const message = action || (options.method === "POST" && path.endsWith("/messages"));
    if (!reading && !message && typeof receipt.valid !== "function")
      throw new Error("操作缺少回执校验，尚未提交");
    const res = await request("./api/" + path, {
      ...options,
      signal: options.signal || AbortSignal.timeout(30000),
      headers: {"Content-Type": "application/json", ...options.headers},
      cache: "no-store",
    });
    if (!res.ok) throw await responseError(res);
    const check = row => reading ? validRead(path, res.status, row) && (!receipt.valid || receipt.valid(row)) :
      res.status === 200 && !row?.error && !!receipt.valid?.(row);
    const result = receipt.status ? await readMutationReceipt(res, receipt) : await readReceipt(res, message ? body =>
      res.status === 202 && typeof body?.turn_id === "string" && !!body.turn_id.trim() && !body.error : check,
      action ? "规格修改受理结果尚未确认，请先核对原对话" :
      message ? "消息受理结果尚未确认，请先核对原对话" :
      receipt.message || (path.split("?")[0].endsWith("/history") ? "对话历史回执不完整或事件顺序异常，请刷新核对" : "服务回执不完整，请刷新核对"));
    if (options.method === "POST" && path.startsWith("conversations/") && typeof connectLiveSse === "function") {
      setTimeout(connectLiveSse, 0);
    }
    return result;
  },

  conversation(id = activeTab()?.id) {
    if (!id) throw new Error("请先开启一个对话");
    return "conversations/" + encodeURIComponent(id);
  },

  async probeHealth() {
    const resp = await fetch("./healthz", {signal: AbortSignal.timeout(10000)});
    if (!resp.ok) throw await responseError(resp);
    await readReceipt(resp, row => resp.status === 200 && row?.status === "ok", "服务健康状态尚未确认");
    return {ok: true};
  },

  limits() {
    return this.json("limits");
  },

  async conversationJson(path, options = {}, receipt = {}) {
    try {
      return await this.json(path, {...options, signal: AbortSignal.timeout(S.browser.request_timeout_ms || 30000)}, receipt);
    } catch (error) {
      if (receipt.message && !error.status && error.name === "Error") throw new Error("连接中断，" + receipt.message);
      if (error.name === "TimeoutError") throw new Error(receipt.message ? "请求超时，" + receipt.message : "对话请求超时");
      throw error;
    }
  },

  async listConversations(page = 1) {
    const cursor=page===1 ? '' : S.conversationCursors?.[page];
    const result = await this.conversationJson("conversations?paged=1" + (cursor!==undefined ? '&cursor='+encodeURIComponent(cursor) : ''));
    result.page=page;
    return Array.isArray(result) ? {items: result, page, has_more: false} : result;
  },

  createConversation(payload = {}) {
    return this.conversationJson("conversations", {method: "POST", body: JSON.stringify(payload)}, {
      status: 201, valid: row => receiptKey(row.id) && row.id !== payload.copy_from && receiptKey(row.title),
      message: payload.copy_from ? "复制结果尚未确认，请核对对话列表" : "新建结果尚未确认，请核对对话列表",
    });
  },

  resetRunList() {
    S.runListRequest = null;
    S.runs = [];
    S.runPaging = null;
    S.runCursors = {1: ""};
  },

  async switchConversation(id) {
    const tab = S.tabs.find(item => item.id === id);
    if (!tab) return;
    if (S.activeTabId !== id || S.openStreamId !== id) {
      // activeTab() falls back to another tab after a deletion.
      const previous = S.tabs.find(item => item.id === S.activeTabId);
      if (previous && previous !== tab) previous.inputText = S.inputText;
      if (S.activeTabId !== id) { S.modal = null; this.resetRunList(); }
      S.stagedUploads = tab.stagedUploads;
      S.citedRefs = tab.citedRefs;
      S.inputText = tab.inputText;
    }
    S.activeTabId = id;tab.lastOpenedAt=Date.now();
    if(typeof releaseInactiveTabs==='function')releaseInactiveTabs();
    S.activeJobs = [...tab.jobs.values()];
    const url = new URL(location.href);
    url.searchParams.set("conversation", id);
    history.replaceState(null, "", url);
    connectLiveSse();
    renderStudio();
    if (tab.runId && !tab.view && !tab.historyPending) loadRunView(tab.runId, tab);
  },

  async deleteConversation(id) {
    await this.conversationJson(this.conversation(id), {method: "DELETE"}, {
      status: 200, valid: body => body.id === id && body.status === "deleting",
      message: "移除结果尚未确认，草稿已保留",
    });
    // Only the confirmed DELETE invalidates older page and activity snapshots.
    S.conversationRequest = Symbol();
    if (S.conversationPageIds) S.conversationPageIds = S.conversationPageIds.filter(value => value !== id);
    if (S.conversationPaging?.items) {
      S.conversationPaging.items = S.conversationPaging.items.filter(item => item.id !== id);
    }
    try { localStorage.removeItem("xiaobai:draft:" + id); } catch { /* storage may be unavailable */ }
    const removed = S.tabs.find(item => item.id === id);
    if (removed) {
      removed.runViewRequests.clear();
      removed.viewReads?.abort();
      for (const owner of [removed, ...removed.interactionDrafts.values()]) owner.uploadQueue?.[0]?.controller?.abort();
    }
    S.tabs = S.tabs.filter(item => item.id !== id);
    if (!S.tabs.length) {
      // The removal has committed even if the replacement cannot be created.
      this.resetRunList();
      S.activeTabId = null;
      S.inputText = "";
      S.stagedUploads = [];
      S.citedRefs = [];
      S.activeJobs = [];
      const url = new URL(location.href);
      url.searchParams.delete("conversation");
      history.replaceState(null, "", url);
      connectLiveSse();
      hydrateHomepageProjects();
      renderStudio();
      try { await createLiveTab(); }
      catch (error) { return {creationError: error.message}; }
    } else if (id === S.activeTabId) {
      await this.switchConversation(S.tabs[0].id);
    }
    hydrateHomepageProjects();
  },

  async sendPrompt(cid, message, uploadIds, requestId = uid(), sandboxHarness = null, waiting = () => {}, shouldContinue = () => true) {
    for (;;) {
      if (!shouldContinue()) return {waiting_cancelled: true};
      try { return await this.json(this.conversation(cid) + "/messages", {
      method: "POST",
      body: JSON.stringify({text: message, asset_ids: uploadIds, request_id: requestId, sandbox_harness: sandboxHarness}),
      headers:{"X-Client-Message-Id":requestId},
      signal: AbortSignal.timeout(S.browser.request_timeout_ms),
      }); } catch (error) {
        if (!error.canWait) throw error;
        waiting();
        do {
          await new Promise(resolve => setTimeout(resolve, (error.retryAfter || 30) * 1000 * (1 + Math.random())));
          if (!shouldContinue()) return {waiting_cancelled: true};
        } while (document.hidden || navigator.onLine === false);
      }
    }
  },

  cancelTask(cid, resource, id) {
    return this.conversationJson(this.conversation(cid) + "/" + resource + "/" + encodeURIComponent(id) + "/cancel",
      {method: "POST", body: "{}"}, {
        status: 200,
        valid: body => typeof body.status === "string" && Object.hasOwn(cancellationMessages, body.status) &&
          (resource === "turns" || body.status !== "interrupted"),
        message: resource === "turns" ? "停止回复的结果尚未确认，请查看原对话" : "取消结果尚未确认，请查看原媒体任务",
      });
  },

  stopReply(cid, turnId) {
    return this.cancelTask(cid, "turns", turnId);
  },

  cancelJob(cid, jobId) {
    return this.cancelTask(cid, "jobs", jobId);
  },

  respondUi(payload, cid = activeTab()?.id) {
    const decision = payload.confirmed ? "approved" : "declined";
    return this.conversationJson(this.conversation(cid) + "/approvals/" + encodeURIComponent(payload.id) + "/" + decision,
      {method: "POST", body: "{}"}, {
        status: 200, valid: body => body.status === decision,
        message: "审批结果尚未确认，请先核对原确认单",
      });
  },

  async respondInteraction(cid, gateId, body, shouldContinue) {
    for (;;) {
      if (!shouldContinue()) return null;
      if (document.hidden || navigator.onLine === false) {
        await new Promise(resolve => setTimeout(resolve, 5000));
        continue;
      }
      try {
        const response = await request('./api/' + this.conversation(cid) + '/interactions/' + encodeURIComponent(gateId) + '/responses', {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
          signal: AbortSignal.timeout(S.browser.request_timeout_ms || 30000), cache: 'no-store',
        });
        if (!response.ok) throw await responseError(response);
        const expected = body.action === "refresh" ? "refreshing" : body.action === "decline" ? "declined" : "answered";
        const result = await readReceipt(response, row =>
          response.status === 202 && row?.id === gateId && row.status === expected && !row.error &&
          (!body.refresh_prompt || (row.response?.refresh_prompt === true && row.response.action === 'custom')) &&
          receiptKey(row.turn_id) && row.revision === body.revision + Number(body.action === "refresh"),
          '选择尚未确认受理，内容已保留，请核对后继续');
        if (typeof connectLiveSse === 'function') setTimeout(connectLiveSse, 0);
        return result;
      } catch (error) {
        if (!error.canWait) throw error;
        await new Promise(resolve => setTimeout(resolve, Math.max(5, error.retryAfter || 30) * 1000 * (1 + Math.random())));
      }
    }
  },

  async action(cid, action, args, requestId = uid()) {
    const base = this.conversation(cid);
    const timeout = () => AbortSignal.timeout(S.browser.request_timeout_ms || 30000);
    const timedOut = message => error => {
      if (error.name === "TimeoutError") throw new Error(message);
      throw error;
    };
    const result = await this.json(base + "/studio-actions", {
      signal: timeout(),
      method: "POST",
      body: JSON.stringify({action, args, request_id: requestId}),
      headers:{"X-Client-Message-Id":requestId},
    }).catch(timedOut("规格修改提交超时，受理结果尚未确认，请先核对原对话"));
    const deadline = Date.now() + S.browser.action_timeout_ms;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, S.browser.action_poll_ms));
      let state;
      try {
        state = await this.json(base + "/turns/" + encodeURIComponent(result.turn_id), {signal: timeout()}, {
          valid: row => ["queued","running","completed","failed","interrupted","cancelled"].includes(row?.status),
          message: "规格修改已受理，但未能确认处理状态，请查看原对话",
        }).catch(timedOut("规格修改已受理，查询状态超时，请查看原对话"));
      } catch (error) {
        const delay = (error.retryAfter || 30)*1000*(1+Math.random());
        if (![429,503].includes(error.status) || error.retryable !== true ||
            Date.now()+delay+S.browser.action_poll_ms >= deadline) throw error;
        await new Promise(resolve => setTimeout(resolve,delay));
        continue;
      }
      if (state.status === "completed") return state;
      if (["failed", "interrupted", "cancelled"].includes(state.status)) {
        throw new Error(describeFailure(state.error, state.message || "操作未完成"));
      }
    }
    throw new Error("任务已受理，处理尚未完成，可在对话中查看后续结果");
  },

  async listRuns(cid, page = 1, cursor = "") {
    const result = await this.json(this.conversation(cid) + "/runs?paged=1"+(cursor?'&cursor='+encodeURIComponent(cursor):''),
      {signal: AbortSignal.timeout(S.browser.request_timeout_ms)});
    result.page = page;
    return Array.isArray(result) ? {items: result, page, has_more: false} : result;
  },

  listFiles(cid, page = 1) {
    S.fileCursors ||= {};S.fileCursors[cid] ||= {1:{asset:"",workspace:"",assetsDone:false,workspaceDone:false}};const cursor=S.fileCursors[cid][page]||{};
    const query=new URLSearchParams({paged:'1'});if(cursor.asset)query.set('asset_cursor',cursor.asset);if(cursor.workspace)query.set('workspace_cursor',cursor.workspace);if(cursor.assetsDone)query.set('assets_done','1');if(cursor.workspaceDone)query.set('workspace_done','1');
    return this.json(this.conversation(cid) + "/files?"+query).then(result=>{result.page=page;if(result.has_more)S.fileCursors[cid][page+1]={asset:result.next_asset_cursor||'',workspace:result.next_workspace_cursor||'',assetsDone:result.assets_done,workspaceDone:result.workspace_done};return result});
  },

  async transferFile(cid, file, url, name) {
    let endpoint = "/assets/import";
    if (file?.id) endpoint = "/assets/" + encodeURIComponent(file.id) + "/export";
    else if (file?.path) endpoint = "/workspace-export?path=" + encodeURIComponent(file.path);
    else if (file) throw new Error("文件标识缺失，请刷新文件列表");
    if (file && (!Number.isSafeInteger(file.size_bytes) || file.size_bytes < 0))
      throw new Error("源文件大小尚未确认，请刷新文件列表");
    const message = file ? "传输结果尚未确认，请核对目标文件和字节数" : "导入结果尚未确认，请核对当前对话文件";
    try {
      return await this.json(this.conversation(cid) + endpoint, {
        method: "POST", signal: AbortSignal.timeout(900000), body: JSON.stringify(file ? {url} : {url, name}),
      }, {
        status: file ? 200 : 201, message,
        valid: row => file ? row.size_bytes === file.size_bytes : receiptKey(row.id) && receiptKey(row.name),
      });
    } catch (error) {
      if (error.status) throw error;
      throw new Error((error.name === "TimeoutError" ? "传输超时，" : "连接中断，") + message);
    }
  },

  getRunView(runId, cid, lifetime) {
    const timeout = AbortSignal.timeout(S.browser.request_timeout_ms);
    return this.json(this.conversation(cid) + "/runs/" + encodeURIComponent(runId) + "/view",
      {signal: lifetime ? AbortSignal.any([lifetime, timeout]) : timeout});
  },

  patchRun(runId, stage, payload) {
    return this.action(activeTab()?.id, "plan_patch", {run_id: runId, stage, payload});
  },

  videoRead(runId, source) {
    return this.action(activeTab()?.id, "video_read", {run_id: runId, source, mode: "qc_audit"});
  },

  async assemble(runId, body) {
    const tab = activeTab();
    await this.action(tab?.id, "post_assemble", {
      run_id: runId,
      editing_preset: body.editing_preset_id || body.editing_preset || tab?.selectedPresetId,
      resolution: body.profile_resolution || body.resolution || tab?.postRes,
      hook_title: body.hook_title || "",
      fallback_source: Boolean(body.fallback_source),
    });
    return {};
  },

  async listCatalog(page = 1, q = "", kind = "all") {
    const key=q+'\u0000'+kind;
    if(S.catalogCursorKey!==key){S.catalogCursorKey=key;S.catalogCursors={1:""}}
    S.catalogCursors ||= {1:""};const cursor=S.catalogCursors[page];
    const query=new URLSearchParams({q,kind});if(cursor)query.set('cursor',cursor);
    const result=await this.json("studio/catalog?"+query);result.page=page;
    if(result.next_cursor)S.catalogCursors[page+1]=result.next_cursor;
    return result;
  },

  async listPresets(page = 1) {
    S.presetCursors ||= {1:""};const cursor=S.presetCursors[page];
    const result = await this.json("studio/presets?paged=1"+(cursor?'&cursor='+encodeURIComponent(cursor):''));
    result.page=page;if(result.next_cursor)S.presetCursors[page+1]=result.next_cursor;
    return Array.isArray(result) ? {items: result, page, has_more: false} : result;
  },

  async uploadFile(file, cid, signal, progress, item) {
    const path = "./api/" + this.conversation(cid) + "/assets";
    if (item.bossOrigin) {
      const deadline = AbortSignal.any([signal, AbortSignal.timeout(15 * 60 * 1000)]);
      const asset = await uploadAttachmentParts(path, file, item, deadline, progress);
      return attachmentView(asset, cid, file.name, file.type);
    }
    // Standalone test servers have no BOSS configuration or idempotent POST.
    const res = await transferAttachment(path + "?name=" + encodeURIComponent(file.name), file, progress, signal);
    if (!res.ok) throw await responseError(res);
    const asset = await readMutationReceipt(res, {
      status: 201, valid: validAttachment, message: "文件上传结果尚未确认",
    });
    return attachmentView(asset, cid, file.name, file.type);
  },
};

function validAttachment(row) {
  return typeof row.id === "string" && /^[a-f0-9]{32}$/.test(row.id) &&
    typeof row.name === "string" && row.name.startsWith(row.id + "-") &&
    /^[^/\\\x00-\x1f]{1,140}$/u.test(row.name.slice(33));
}

// Signed URLs never enter a serializable draft, request error or storage key.
const attachmentSessions = new WeakMap();
const attachmentPartSize = 8 * 1024 * 1024;

function validBossOrigin(value) {
  if (typeof value !== "string" || !value.startsWith("https://")) return false;
  try { return new URL(value).origin === value; } catch { return false; }
}

function validAttachmentPlan(row, origin, size) {
  const count = Math.ceil(size / attachmentPartSize);
  if (typeof row.id !== "string" || !/^[a-f0-9]{32}$/.test(row.id) ||
      row.part_size !== attachmentPartSize || !Number.isSafeInteger(row.expires_at) ||
      row.expires_at <= Date.now() / 1000 || count > 128 ||
      !Array.isArray(row.parts) || row.parts.length !== count) return false;
  const urls = new Set();
  return row.parts.every((part, index) => {
    if (part?.part_number !== index + 1 || part.size !== Math.min(attachmentPartSize, size - index * attachmentPartSize) ||
        !part.headers || typeof part.headers !== "object" || Array.isArray(part.headers) || Object.keys(part.headers).length ||
        typeof part.url !== "string" || part.url.length > 8192 || !part.url.startsWith(origin + "/") ||
        /[\s\\#]/.test(part.url) || urls.has(part.url)) return false;
    urls.add(part.url);
    try {
      const url = new URL(part.url);
      return url.origin === origin && !url.username && !url.password && !!url.search;
    } catch { return false; }
  });
}

async function attachmentControl(path, operation, body, signal, valid) {
  signal.throwIfAborted();
  const timeout = operation === "commit" ? 130000 : 30000;
  const res = await request(path + "/" + operation, {
    method: "POST", body: JSON.stringify(body), headers: {"Content-Type": "application/json"},
    credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store",
    signal: AbortSignal.any([signal, AbortSignal.timeout(timeout)]),
  });
  let row;
  try { row = await res.json(); } catch { /* Never forward fragments of a signing response. */ }
  signal.throwIfAborted();
  const status = operation === "prepare" || operation === "commit" ? 201 : 200;
  if (res.status === status && row && !row.error && valid(row)) return row;
  const ref = res.headers.get("X-Trace-Id") || row?.error?.reference;
  const reference = typeof ref === "string" && /^[0-9a-f]{32}$/.test(ref) ? ref : null;
  if (res.status === 401) loginPage({code: row?.error?.code || res.headers.get("X-Auth-Reason"), reference});
  const reason = {
    401: "登录已过期", 403: "无权上传文件", 409: "文件状态已变化", 410: "上传授权已过期",
    413: "文件超过大小限制", 422: "请检查文件名和大小", 429: "请求过于频繁", 503: "服务繁忙，请稍后继续",
  }[res.status] || (res.ok ? "文件上传回执不完整" : "文件上传失败");
  throw Object.assign(new Error(describeFailure({reference}, reason)), {status: res.status});
}

async function uploadAttachmentParts(path, file, item, signal, progress) {
  let session = attachmentSessions.get(item);
  let received = new Set();
  if (!session) {
    progress("准备上传");
    const plan = await attachmentControl(path, "prepare", {name: file.name, size: file.size}, signal,
      row => validAttachmentPlan(row, item.bossOrigin, file.size));
    session = {file, path, plan};
    attachmentSessions.set(item, session);
  } else {
    if (session.path !== path || session.file !== file) throw new Error("上传文件或对话已变化");
    progress("核对已上传分片");
    const {id, parts} = session.plan;
    const status = await attachmentControl(path, "status", {id}, signal, row => row.id === id &&
      Array.isArray(row.received) && row.received.length <= parts.length &&
      row.received.every(n => Number.isInteger(n) && n >= 1 && n <= parts.length) &&
      new Set(row.received).size === row.received.length);
    received = new Set(status.received);
  }
  const {parts, expires_at, id} = session.plan;
  let bytes = parts.reduce((sum, part) => sum + (received.has(part.part_number) ? part.size : 0), 0);
  const report = () => progress("上传中", file.size ? Math.floor(100 * bytes / file.size) : 100);
  report();
  for (const part of parts) {
    if (received.has(part.part_number)) continue;
    signal.throwIfAborted();
    if (expires_at <= Date.now() / 1000) throw Object.assign(new Error("上传授权已过期"), {status: 410});
    const start = (part.part_number - 1) * attachmentPartSize;
    const res = await request(part.url, {
      method: "PUT", body: file.slice(start, start + part.size), headers: part.headers,
      credentials: "omit", mode: "cors", redirect: "error", referrerPolicy: "no-referrer",
      cache: "no-store", signal: AbortSignal.any([signal, AbortSignal.timeout(130000)]),
    });
    await res.body?.cancel();
    if (res.status !== 200) throw new Error("文件分片传输未确认");
    bytes += part.size;
    report();
  }
  progress("等待上传回执");
  const asset = await attachmentControl(path, "commit", {id}, signal, row => row.id === id && validAttachment(row));
  attachmentSessions.delete(item);
  return asset;
}

function cancelAttachment(item) {
  item.controller?.abort();
  const session = attachmentSessions.get(item);
  if (!session) return;
  attachmentSessions.delete(item);
  const {id} = session.plan;
  void attachmentControl(session.path, "abort", {id}, AbortSignal.timeout(30000),
    row => row.id === id && row.cancelled === true).catch(() => {
    showToast("已停止本页上传，服务端取消结果未确认，请核对原对话文件");
  });
}

function transferAttachment(url, file, progress, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.withCredentials = false;
    xhr.timeout = 15 * 60 * 1000;
    xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    xhr.upload.onprogress = event => {
      if (event.lengthComputable && event.total) {
        progress("上传中", Math.floor(100 * event.loaded / event.total));
      }
    };
    xhr.upload.onload = () => progress("等待上传回执");
    xhr.onload = () => {
      const headers = {"X-Auth-Reason":xhr.getResponseHeader("X-Auth-Reason") || "",
        "Retry-After":xhr.getResponseHeader("Retry-After") || "",
        "X-Trace-Id":xhr.getResponseHeader("X-Trace-Id") || ""};
      resolve(new Response([204,205,304].includes(xhr.status) ? null : xhr.responseText, {status:xhr.status, headers}));
    };
    xhr.ontimeout = () => reject(new DOMException("文件传输超时", "TimeoutError"));
    xhr.onabort = xhr.onerror = () => reject(new Error(navigator.onLine === false
      ? "设备已离线，请检查网络" : "文件传输中断，请检查网络"));
    progress("上传中", 0);
    const abort = () => xhr.abort();
    signal.addEventListener("abort", abort, {once:true});
    xhr.onloadend = () => signal.removeEventListener("abort", abort);
    xhr.send(file);
  });
}

async function request(url, options) {
  try {
    return await fetch(url, {credentials: "same-origin", mode: "same-origin", redirect: "error", ...options});
  } catch (error) {
    if (error.name === "TimeoutError" || error.name === "AbortError") throw error;
    throw new Error(navigator.onLine === false ? "当前设备已离线，请联网后重试" : "无法连接服务，请检查网络后重试");
  }
}

async function readReceipt(res, valid, message = "服务返回了无法解析的数据") {
  let body;
  try { body = await res.json(); } catch { /* Never display fragments of the raw response. */ }
  if (body !== undefined && (!valid || valid(body))) return body;
  const reference = res.headers.get("X-Trace-Id") || (typeof body?.error?.reference === "string" ? body.error.reference : null);
  throw Object.assign(new Error(describeFailure({reference}, message)),
    {status: res.status, reference, code: "invalid_receipt", phase: "response_validation", sideEffectState: "unknown"});
}

async function responseError(res, {redirectUnauthorized = true} = {}) {
  const statusMessages = {
    401: "请先登录", 403: "没有权限执行此操作", 404: "请求的文件或页面不存在",
    413: "请求超过服务大小限制", 416: "无法读取所请求的文件范围",
    429: "请求过于频繁，请稍后重试", 502: "网关无法连接后端服务",
    503: "服务暂时不可用", 504: "网关等待服务响应超时",
  };
  let data;
  try { data = await res.json(); } catch { /* HEAD and proxy failures may have no JSON body. */ }
  if (res.status === 401 && redirectUnauthorized) {
    loginPage({code: data?.error?.code || res.headers.get("X-Auth-Reason"), reference: data?.error?.reference || res.headers.get("X-Trace-Id")});
  }
  const fallback = typeof data?.detail === "string" ? data.detail :
    (statusMessages[res.status] || "请求失败") + "（HTTP " + res.status + "）";
  const error = data?.error;
  const reference = error?.reference || res.headers.get("X-Trace-Id");
  const notAccepted = error?.side_effect_state === "none" && error.retryable === true &&
    ((data.waiting === true && error.phase === "admission") ||
     (error.phase === "material_export" && error.code === "export_queue_full"));
  const canWait = [429, 503].includes(res.status) && notAccepted;
  return Object.assign(new Error(describeFailure({...error, reference}, fallback)),
    {status: res.status, code: error?.code, phase: error?.phase, reference, canWait, notAccepted,
      retryable: error?.retryable, sideEffectState: error?.side_effect_state,
      retryAfter: Math.max(5, Math.min(300, Number(res.headers.get("Retry-After")) || 30))});
}

function downloadFromPlatform(path) {
  const url = new URL(path, location.href);
  if (url.origin !== location.origin || url.username || url.password ||
      !url.pathname.startsWith(new URL("./api/", location.href).pathname)) {
    throw new Error("下载地址无效，请刷新后重试");
  }
  const download = document.createElement("a");
  download.href = url.href;
  download.target = "_blank";
  download.rel = "noopener noreferrer";
  download.referrerPolicy = "no-referrer";
  document.body.append(download);
  download.click();
  download.remove();
}

async function startFileDownload(link) {
  if (link.getAttribute("aria-busy") === "true") return;
  link.setAttribute("aria-busy", "true");
  try {
    const endpoint = fileEndpoint(link.href);
    if (!endpoint) throw new Error("下载地址无效，请刷新后重试");
    // HEAD and GET have separate signatures. Do not require a readable cross-origin HEAD.
    const res = await request(endpoint.href, {method: "HEAD", redirect: "manual", cache: "no-store",
      referrerPolicy: "no-referrer", signal: AbortSignal.timeout(S.browser.request_timeout_ms)});
    if (!link.isConnected || link.href !== endpoint.href) return;
    if (res.type !== "opaqueredirect" && !res.ok) throw await responseError(res);
    downloadFromPlatform(endpoint.href);
  } catch (error) {
    showToast(error.name === "TimeoutError" ? "检查下载文件时超时，请稍后重试" : error.message, 6500);
  } finally {
    link.removeAttribute("aria-busy");
  }
}

function describeFailure(error, fallback) {
  if (!error) return fallback;
  return [error.message || fallback, error.guidance,
          error.reference ? "排查编号 " + error.reference : null].filter(Boolean).join(" · ");
}

function attachmentView(asset, cid, filename = asset.name, type = asset.media_type) {
  return {
    upload_id: asset.id,
    filename,
    kind: type === "application/pdf" || /\.pdf$/i.test(filename) ? "pdf" : (type || "").split("/")[0],
    url: "./api/" + BackendAdapter.conversation(cid) + "/assets/" + encodeURIComponent(asset.id),
  };
}
