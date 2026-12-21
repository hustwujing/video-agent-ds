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

const BackendAdapter = {
  supportsConversations: true,

  async json(path, options = {}, receipt = {}) {
    const res = await request("./api/" + path, {
      ...options,
      headers: {"Content-Type": "application/json", ...options.headers},
      cache: "no-store",
    });
    if (!res.ok) throw await responseError(res);
    const action = options.method === "POST" && path.endsWith("/studio-actions");
    const message = action || (options.method === "POST" && path.endsWith("/messages"));
    const result = receipt.status ? await readMutationReceipt(res, receipt) : await readReceipt(res, message ? body =>
      res.status === 202 && typeof body?.turn_id === "string" && !!body.turn_id.trim() : receipt.valid,
      action ? "规格修改受理结果尚未确认，请先核对原对话" :
      message ? "消息受理结果尚未确认，请先核对原对话" : receipt.message);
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
    const resp = await fetch("./healthz");
    return resp.ok ? {ok: true} : null;
  },

  limits() {
    return this.json("limits");
  },

  async conversationJson(path, options = {}, receipt = {}) {
    try {
      return await this.json(path, {...options, signal: AbortSignal.timeout(S.browser.request_timeout_ms || 30000)}, receipt);
    } catch (error) {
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
    return this.conversationJson("conversations", {method: "POST", body: JSON.stringify(payload)});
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
      if (S.activeTabId !== id) this.resetRunList();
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
        const result = await readReceipt(response, body =>
          response.status === 202 && body?.id === gateId && typeof body.status === 'string' && !!body.status,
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

  transferFile(cid, file, url, name) {
    let endpoint = "/assets/import";
    if (file?.id) endpoint = "/assets/" + encodeURIComponent(file.id) + "/export";
    else if (file?.path) endpoint = "/workspace-export?path=" + encodeURIComponent(file.path);
    return this.json(this.conversation(cid) + endpoint, {
      method: "POST", body: JSON.stringify(file ? {url} : {url, name}),
    });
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

  async uploadFile(file, cid, attempt = {}, progress = () => {}) {
    const base = this.conversation(cid) + "/assets/uploads";
    const signal = (attempt.controller ||= new AbortController()).signal;
    const post = (path, body, receipt) => this.json(path, {
      method: "POST", body: JSON.stringify(body),
      signal: AbortSignal.any([signal, AbortSignal.timeout(S.browser.request_timeout_ms)]),
    }, receipt);
    if (!S.directUpload) {
      // A raw POST has no idempotency key. Never replay a lost response.
      attempt.raw = true;
      const url = "./api/" + this.conversation(cid) + "/assets?name=" + encodeURIComponent(file.name);
      const res = await transferAttachment(url, file, {"Content-Type": file.type || "application/octet-stream"}, false, progress, signal);
      if (!res.ok) throw await responseError(res);
      const asset = await readReceipt(res, body => !!body?.id, "文件上传结果尚未确认，请核对原文件");
      return attachmentView(asset, cid, file.name, file.type);
    }

    if (!attempt.ticket) {
      attempt.ticket = await post(base, {name: file.name, size: file.size}, {
        valid: ticket => typeof ticket?.id === "string" && ticket.id.trim() &&
          typeof ticket.url === "string" && ticket.url.trim() && ticket.headers?.["If-None-Match"] === "*",
        message: "未能获取有效的上传链接",
      });
    }
    const ticket = attempt.ticket;
    if (!attempt.transferred) {
      // Retrying a lost PUT uses the same signed create-only object. A 412 still
      // needs the server's size, type and ETag check before it can be staged.
      const res = await transferAttachment(ticket.url, file, ticket.headers, true, progress, signal);
      if (!res.ok && res.status !== 412) {
        const reason = res.status >= 500 ? "文件上传服务暂不可用" :
          res.status === 403 ? "存储服务拒绝了上传请求，具体原因尚未确认" : "文件传输被拒绝";
        throw Object.assign(new Error(reason + "（HTTP " + res.status + "）"), {status:res.status});
      }
      attempt.transferred = true;
    }
    progress("正在确认");
    const asset = await post(base + "/" + encodeURIComponent(ticket.id) + "/complete", {}, {
      valid: asset => asset?.id === ticket.id, message: "未收到匹配的文件回执，请先核对原文件",
    });
    return attachmentView(asset, cid, file.name, asset.media_type);
  },
};

function transferAttachment(url, file, headers, direct, progress, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const xhr = new XMLHttpRequest();
    xhr.open(direct ? "PUT" : "POST", url);
    xhr.withCredentials = false;
    xhr.timeout = 15 * 60 * 1000;
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
    xhr.upload.onprogress = event => {
      if (event.lengthComputable && event.total) {
        progress("上传中", Math.floor(100 * event.loaded / event.total));
      }
    };
    xhr.upload.onload = () => progress("等待上传回执");
    xhr.onload = () => {
      if (direct) return resolve({ok:xhr.status >= 200 && xhr.status < 300, status:xhr.status});
      const headers = {"Retry-After":xhr.getResponseHeader("Retry-After") || "",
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
    return await fetch(url, options);
  } catch (error) {
    if (error.name === "TimeoutError" || error.name === "AbortError") throw error;
    throw new Error(navigator.onLine === false ? "当前设备已离线，请联网后重试" : "无法连接服务，请检查网络后重试");
  }
}

async function readReceipt(res, valid, message = "服务返回了无法解析的数据") {
  let body;
  try { body = await res.json(); } catch { /* Never display fragments of the raw response. */ }
  if (body !== undefined && (!valid || valid(body))) return body;
  const reference = res.headers.get("X-Trace-Id");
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

async function startFileDownload(link) {
  if (link.getAttribute("aria-busy") === "true") return;
  link.setAttribute("aria-busy", "true");
  try {
    const res = await request(link.href, {method: "HEAD", cache: "no-store", signal: AbortSignal.timeout(S.browser.request_timeout_ms)});
    if (!res.ok) {
      if (res.status === 401) throw await responseError(res);
      const detail = await request(link.href, {headers: {Range: "bytes=0-0"}, cache: "no-store",
                                              signal: AbortSignal.timeout(S.browser.request_timeout_ms)});
      if (!detail.ok) throw await responseError(detail);
      await detail.body?.cancel();
    }
    const download = document.createElement("a");
    download.href = link.href;
    download.download = "";
    document.body.append(download);
    download.click();
    download.remove();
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
