/* Durable selection cards. Server revisions and receipts remain authoritative. */
function interactionDraft(tab, card) {
  tab.interactionDrafts ||= new Map();
  let draft = tab.interactionDrafts.get(card.id);
  if (!draft) {
    let saved;
    try {
      const raw = localStorage.getItem('xiaobai:interaction:' + tab.id);
      if (raw && raw.length <= 131072) saved = JSON.parse(raw);
    } catch { /* Keep the visible draft; submission requires a successful save. */ }
    draft = saved?.id === card.id ? saved : {id: card.id, revision: card.revision, text: '', assets: [],
      selected: card.options.filter(item => item.default_selected).map(item => item.id)};
    draft.selected = Array.isArray(draft.selected) ? draft.selected.slice(0, 12) : [];
    draft.assets = Array.isArray(draft.assets) ? draft.assets.slice(0, 8) : [];
    draft.text = typeof draft.text === 'string' ? draft.text.slice(0, 4000) : '';
    draft.scriptEdits = draft.scriptEdits && typeof draft.scriptEdits === 'object' ? draft.scriptEdits : {};
    tab.interactionDrafts.set(card.id, draft);
  }
  if (draft.revision !== card.revision && !draft.pending) {
    draft.revision = card.revision;
    draft.selected = [];
  }
  return draft;
}

function saveInteractionDraft(tab, draft) {
  const saved = {id: draft.id, revision: draft.revision, text: draft.text, assets: draft.assets,
    selected: draft.selected, scriptEdits: draft.scriptEdits, editingScript: !!draft.editingScript, pending: draft.pending || null};
  const serialized = JSON.stringify(saved);
  if (serialized.length > 131072) throw new Error('选择内容过长，请精简后再提交');
  localStorage.setItem('xiaobai:interaction:' + tab.id, serialized);
}

function applyInteractionSnapshot(tab, card, sequence = 0) {
  if (!card?.id || !Array.isArray(card.options) || card.options.length > 12) return;
  tab.interactions ||= new Map();
  const old = tab.interactions.get(card.id);
  if (old && (card.revision < old.revision || sequence && sequence < (old.eventSeq || 0))) return;
  tab.interactions.set(card.id, {...old, ...card, eventSeq: Math.max(sequence, old?.eventSeq || 0)});
  if (!tab.history.some(item => item.kind === 'interaction' && item.gateId === card.id)) {
    tab.history.push({kind: 'interaction', id: 'interaction-' + card.id, gateId: card.id});
  }
}

function applyInteractionEvent(tab, event) {
  const row = event.payload;
  if ('_interaction' in row) {
    if (row._interaction) applyInteractionSnapshot(tab, row._interaction, event.seq);
    return;
  }
  if (event.kind === 'interaction.required') applyInteractionSnapshot(tab, row, event.seq);
  else {
    const previous = tab.interactions?.get(row.id);
    if (previous) applyInteractionSnapshot(tab, {...previous, ...row}, event.seq);
  }
}

function interactionMediaUrl(value) {
  try {
    const url = new URL(value, location.href);
    return url.origin === location.origin || url.protocol === 'https:' ? url.href : '';
  } catch { return ''; }
}

function renderInteractionScript(doc) {
  if (!doc) return '';
  const specs = doc.video_specs || {};
  return `<section class="interaction-script"><h3>${esc(doc.title || '创作剧本')}</h3>
    <p>${esc(doc.concept_direction || '')}</p>
    <p class="micro">${esc([specs.task_type, specs.aspect_ratio, specs.duration_sec != null ? specs.duration_sec + ' 秒' : '', specs.style_name, specs.tone].filter(Boolean).join(' · '))}</p>
    ${(doc.highlights || []).length ? '<ul>' + doc.highlights.map(item => '<li>' + esc(item) + '</li>').join('') + '</ul>' : ''}
    ${(doc.cast_list || []).length ? '<p>出场：' + doc.cast_list.map(item => esc(item.name || item.role || '')).join('、') + '</p>' : ''}
    ${(doc.shots_outline || []).map(shot => `<details data-render-key="script-${esc(shot.shot_id)}"><summary>${esc(shot.index)} · ${esc(shot.title)} <small>${esc(shot.duration_sec)} 秒</small></summary><p>${esc(shot.action || '')}</p><p class="interaction-dialogue">${esc(shot.dialogue || '无对白')}</p></details>`).join('')}
    <p class="micro">确认这版创作内容后，再单独确认生成费用。</p></section>`;
}

function renderInteractionScriptEditor(card, draft, disabled) {
  const doc = card.script_doc, edits = draft.scriptEdits;
  const field = (key, label, original, limit, shotId = '') => {
    const value = shotId ? edits.shots_outline?.find(item => item.shot_id === shotId)?.dialogue ?? original : edits[key] ?? original;
    return `<label class="interaction-script-field" data-render-key="edit-${esc(shotId || key)}">${esc(label)}
      <textarea data-interaction-script="${esc(card.id)}" data-script-field="${key}" data-shot-id="${esc(shotId)}"
      maxlength="${limit}" ${disabled ? 'disabled' : ''}>${esc(value || '')}</textarea></label>`;
  };
  return `<section class="interaction-script-editor" data-render-key="script-editor">
    <p>直接修改文字和台词，保存后再确认新版剧本。</p>
    ${field('title', '标题', doc.title, 160)}${field('concept_direction', '创作方向', doc.concept_direction, 1000)}
    ${field('tone', '语气与氛围', doc.video_specs?.tone, 200)}
    ${(doc.shots_outline || []).map(shot => field('dialogue', shot.title || shot.shot_id, shot.dialogue, 4000, shot.shot_id)).join('')}
    ${B('interactionSaveScript', '保存修改，重新确认', 'btn-primary', card.id, '', disabled ? 'disabled' : '')}
    ${B('interactionCancelScript', '取消编辑', 'chip', card.id, '', disabled ? 'disabled' : '')}</section>`;
}

function renderInteractionCard(tab, card, readOnly = false) {
  if (!card) return '';
  const draft = interactionDraft(tab, card);
  const pending = card.status === 'pending' && !readOnly;
  const disabled = !pending || draft.sending || draft.uploading || !!draft.pending;
  const statuses = {pending: '等你选择', refreshing: '正在寻找新候选', answered: '已收到你的选择', declined: '已跳过',
    superseded: '已有新的选择卡片', invalidated: '方案已更新，请查看新的卡片', expired: '这张卡片已过期',
    refresh_failed: '这次换选未完成，请在对话中说明如何继续', cancelled: '已停止换选'};
  const avatar = card.media_modality === 'image' && (card.options.some(option => /^(char|character):/.test(option.ref_token || '')) || /角色|人物/.test(card.title));
  const layout = card.media_modality === 'video' ? 'reference-list' : avatar ? 'avatar-grid' : card.media_modality === 'text' ? 'text-list' : 'image-grid';
  const options = card.options.map((option, index) => {
    const media = (option.media || []).map((item, mediaIndex) => {
      const src = interactionMediaUrl(item.url);
      if (!src) return '';
      const key = card.id + '|' + index + '|' + mediaIndex;
      if (item.kind === 'source') return `<a href="${esc(src)}" target="_blank" rel="noopener noreferrer">查看原视频 ↗</a>`;
      if (draft.failedMedia?.[key] === src) return `<div class="image-load-error" role="status">预览暂时未能加载 ${B('interactionRetryMedia', '重新加载', 'chip', key)}</div>`;
      const retry = draft.mediaRetries?.[key];
      const url = new URL(src); if (retry && url.origin === location.origin) url.searchParams.set('preview_retry', retry);
      const data = `data-interaction-media="${esc(key)}" data-media-source="${esc(src)}"`;
      if (item.kind === 'audio') return `<label class="interaction-audition">试听${esc(option.label)}干声
        <audio controls preload="none" aria-label="试听${esc(option.label)}干声" src="${esc(url.href)}" ${data}></audio></label>`;
      return item.kind === 'video' ? `<video controls playsinline preload="metadata" src="${esc(url.href)}" ${data}></video>` :
        `<img loading="lazy" src="${esc(url.href)}" alt="${esc(option.label)}" referrerpolicy="no-referrer" ${data}>`;
    }).join('');
    const chosen = (card.status === 'answered' ? card.response?.selected_ids || [] : draft.selected).includes(option.id);
    return `<section class="interaction-option${chosen ? ' selected' : ''}" data-render-key="option-${esc(option.id)}">${media}
      ${B('interactionPick', esc(option.label) + (chosen ? ' ✓' : ''), 'interaction-pick', card.id + '|' + index, '',
        `aria-pressed="${chosen}" ${disabled ? 'disabled' : ''}`)}
      ${option.subtitle ? '<p>' + esc(option.subtitle) + '</p>' : ''}${option.badge ? '<small>' + esc(option.badge) + '</small>' : ''}
      ${pending && card.allow_refresh ? B('interactionRefreshOne', '换一个', 'chip', card.id + '|' + index, '', disabled ? 'disabled' : '') : ''}</section>`;
  }).join('');
  const custom = pending && card.allow_custom ? `<div class="interaction-custom" data-render-key="custom">
    <label for="interaction-text-${esc(card.id)}">修改要求 / 其他想法</label>
    <textarea id="interaction-text-${esc(card.id)}" data-interaction-text="${esc(card.id)}" maxlength="4000" ${disabled ? 'disabled' : ''}>${esc(draft.text)}</textarea>
    <div class="line">${draft.assets.map((asset, index) => B('interactionRemoveAsset', esc(asset.filename) + ' ×', 'chip', card.id + '|' + index, '', disabled ? 'disabled' : '')).join('')}
    ${card.allow_upload ? `<label class="chip">添加文件<input type="file" class="sr" multiple data-interaction-upload="${esc(card.id)}" ${disabled ? 'disabled' : ''}></label>` : ''}</div>
    ${B('interactionCustom', draft.uploading ? '正在上传…' : '提交修改要求', 'chip', card.id, '', disabled ? 'disabled' : '')}</div>` : '';
  return `<article class="gate-card interaction-card" data-interaction-id="${esc(card.id)}"><div class="card-head"><span class="eyebrow">${esc(statuses[card.status] || '选择记录')}</span><h2>${esc(card.title)}</h2></div>
    ${card.description ? '<p>' + esc(card.description) + '</p>' : ''}${renderInteractionScript(card.script_doc)}
    ${pending && card.script_doc ? draft.editingScript ? renderInteractionScriptEditor(card, draft, disabled) :
      B('interactionEditScript', '修改剧本', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}
    ${card.response?.action === 'edit' ? '<p role="status">剧本修改已提交，请查看后续的新版剧本；本次修改没有确认生成费用。</p>' : ''}
    <div class="interaction-options ${layout}">${options}</div>
    ${pending && card.allow_custom ? B('interactionEditRequirements', '修改要求', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}${custom}
    ${card.status === 'answered' && card.response?.action === 'custom' ? `<div class="interaction-response"><p>${esc(card.response.text || '')}</p>${(card.response.attachments || []).map(item=>'<p>'+esc(item.name)+'</p>').join('')}</div>` : ''}
    ${pending ? `<div class="interaction-actions">${B('interactionConfirm', card.selection_mode === 'confirm' ? '确认这版内容' : '就选这些', 'btn-primary', card.id, '', disabled || draft.editingScript ? 'disabled' : '')}
      ${card.allow_refresh ? B('interactionRefresh', '换一批', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}${B('interactionDecline', '先跳过', 'chip', card.id, '', disabled ? 'disabled' : '')}</div>` : ''}
    ${readOnly ? '<p class="micro">历史选择记录；操作请回到最新消息。</p>' : ''}
    ${!readOnly && draft.pending && !draft.sending ? B('interactionRetry', '核对并继续提交上次选择', 'chip', card.id) : ''}
    ${!readOnly && draft.pending && draft.rejected && !draft.sending ? B('interactionDismissPending', '保留内容，重新选择', 'chip', card.id) : ''}
    ${draft.sending ? '<p role="status">正在提交你的选择，内容已保留…</p>' : ''}
    ${draft.error ? '<p class="interaction-error" role="alert">' + esc(draft.error) + '</p>' : ''}</article>`;
}

async function sendInteraction(tab, card, action, selected = []) {
  const draft = interactionDraft(tab, card);
  if (draft.sending || draft.uploading) return;
  if (!draft.pending) {
    if (card.status !== 'pending') return;
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    draft.pending = {request_id: [...bytes].map(value => value.toString(16).padStart(2, '0')).join(''), revision: card.revision,
      action, selected_ids: selected, text: action === 'custom' ? draft.text : '',
      asset_ids: action === 'custom' ? draft.assets.map(asset => asset.upload_id || asset.asset_id) : []};
    if (action === 'edit') draft.pending.script_edits = structuredClone(draft.scriptEdits);
  }
  try { saveInteractionDraft(tab, draft); }
  catch { draft.error = '暂时无法保存选择，请保留此页面，恢复浏览器存储后重试'; renderStudioEvents(tab); return; }
  draft.sending = true; draft.error = ''; renderStudioEvents(tab);
  try {
    const result = await BackendAdapter.respondInteraction(tab.id, card.id, draft.pending, () =>
      S.tabs.includes(tab) && draft.pending != null);
    if (!result) return;
    // Mark accepted before touching browser storage. A cleanup failure is not
    // a failed server request and must never create another request identity.
    draft.pending = null; draft.accepted = true;
    applyInteractionSnapshot(tab, {...card, ...result});
    try { localStorage.removeItem('xiaobai:interaction:' + tab.id); }
    catch { draft.error = '选择已受理，但本地草稿清理失败；无需重复提交'; }
    void syncLiveHistory(tab).catch(() => {});
    // BackendAdapter.json schedules the one shared observer wake after POST.
  } catch (error) {
    draft.error = error.message;
    draft.rejected = [400, 404, 409, 422].includes(error.status);
    if (draft.rejected) void syncLiveHistory(tab).catch(() => {});
    // Unknown delivery retains the exact request. Even explicit rejections
    // retain the user's text/files until a new authoritative card is loaded.
  } finally { draft.sending = false; renderStudioEvents(tab); }
}

async function interactionAction(action, value, tab) {
  if (!tab) return;
  const [id, indexText, mediaText] = value.split('|');
  const card = (action === 'interactionRetryMedia' && tab.historyView?.interactions || tab.interactions)?.get(id); if (!card) return;
  const draft = interactionDraft(tab, card), index = Number(indexText);
  if (action === 'interactionRetryMedia') {
    if (!card.options[index]?.media?.[Number(mediaText)]) return;
    delete (draft.failedMedia ||= {})[value]; (draft.mediaRetries ||= {})[value] = Date.now();
  } else if (action === 'interactionRetry') return sendInteraction(tab, card);
  else if (action === 'interactionDismissPending' && draft.rejected) {
    draft.pending = null; draft.rejected = false; draft.error = '';
    try { saveInteractionDraft(tab, draft); } catch { draft.error = '暂时无法保存草稿，请保留此页面'; }
  }
  else {
    if (card.status !== 'pending' || draft.pending || draft.sending || draft.uploading) return;
    if (action === 'interactionEditRequirements') {
      document.getElementById('interaction-text-' + card.id)?.focus();
      return;
    }
    if (action === 'interactionPick') {
      const option = card.options[index]; if (!option) return;
      draft.selected = card.selection_mode === 'multi' ? draft.selected.includes(option.id) ?
        draft.selected.filter(key => key !== option.id) : [...draft.selected, option.id] : [option.id];
    } else if (action === 'interactionRemoveAsset') draft.assets.splice(index, 1);
    else if (action === 'interactionEditScript' && card.script_doc) draft.editingScript = true;
    else if (action === 'interactionCancelScript') { draft.editingScript = false; draft.scriptEdits = {}; }
    else if (action === 'interactionSaveScript') {
      if (!Object.keys(draft.scriptEdits).length) draft.error = '请先修改内容，或取消编辑';
      else return sendInteraction(tab, card, 'edit');
    }
    else if (action === 'interactionConfirm') {
      if (card.selection_mode !== 'confirm' && !draft.selected.length) { draft.error = '请先选择一个选项'; }
      else return sendInteraction(tab, card, card.selection_mode === 'confirm' ? 'confirm' : 'select', draft.selected);
    } else if (action === 'interactionRefreshOne') return sendInteraction(tab, card, 'refresh', [card.options[index].id]);
    else if (action === 'interactionRefresh') return sendInteraction(tab, card, 'refresh');
    else if (action === 'interactionDecline') return sendInteraction(tab, card, 'decline');
    else if (action === 'interactionCustom') {
      if (!draft.text.trim() && !draft.assets.length) draft.error = '请填写想法或添加文件';
      else return sendInteraction(tab, card, 'custom');
    }
    try { saveInteractionDraft(tab, draft); } catch { draft.error = '暂时无法保存草稿，请保留此页面'; }
  }
  renderStudioEvents(tab);
}

document.addEventListener('input', event => {
  const scriptId = event.target.dataset?.interactionScript;
  if (scriptId) {
    const tab = activeTab(), card = tab?.interactions?.get(scriptId); if (!card || card.status !== 'pending') return;
    const draft = interactionDraft(tab, card); if (draft.pending || draft.sending) return;
    const key = event.target.dataset.scriptField, shotId = event.target.dataset.shotId;
    if (shotId) {
      const shot = card.script_doc?.shots_outline?.find(item => item.shot_id === shotId); if (!shot) return;
      const rows = (draft.scriptEdits.shots_outline || []).filter(item => item.shot_id !== shotId);
      if (event.target.value !== shot.dialogue) rows.push({shot_id: shotId, dialogue: event.target.value});
      if (rows.length) draft.scriptEdits.shots_outline = rows; else delete draft.scriptEdits.shots_outline;
    } else if (['title', 'concept_direction', 'tone'].includes(key)) {
      const original = key === 'tone' ? card.script_doc.video_specs?.tone : card.script_doc[key];
      if (event.target.value !== (original || '')) draft.scriptEdits[key] = event.target.value; else delete draft.scriptEdits[key];
    }
    try { saveInteractionDraft(tab, draft); } catch { /* Retain input; submission checks storage again. */ }
    return;
  }
  const id = event.target.dataset?.interactionText, tab = activeTab();
  const card = tab?.interactions?.get(id); if (!card) return;
  const draft = interactionDraft(tab, card); if (draft.pending || draft.sending) return;
  draft.text = event.target.value.slice(0, 4000);
  try { saveInteractionDraft(tab, draft); } catch { /* Submission checks again; keep typing in place. */ }
});

document.addEventListener('change', async event => {
  const id = event.target.dataset?.interactionUpload, tab = activeTab();
  const card = tab?.interactions?.get(id); if (!card) return;
  const draft = interactionDraft(tab, card), files = Array.from(event.target.files || []);
  if (draft.pending || draft.uploading || card.status !== 'pending') return;
  if (draft.assets.length + files.length > 8) { showToast('一条回复最多添加 8 个文件'); event.target.value = ''; return; }
  draft.uploading = true; draft.error = ''; renderStudioEvents(tab);
  try {
    for (const file of files) {
      const asset = await BackendAdapter.uploadFile(file, tab.id);
      draft.assets.push(asset); saveInteractionDraft(tab, draft);
    }
  } catch (error) { draft.error = error.message; }
  finally { draft.uploading = false; event.target.value = ''; renderStudioEvents(tab); }
});

document.addEventListener('error', event => {
  const key = event.target.dataset?.interactionMedia;
  if (!key || typeof activeTab !== 'function') return;
  const tab = activeTab();
  const card = (tab?.historyView?.interactions || tab?.interactions)?.get(key.split('|')[0]); if (!card) return;
  const draft = interactionDraft(tab, card);
  (draft.failedMedia ||= {})[key] = event.target.dataset.mediaSource;
  renderStudioEvents(tab);
}, true);

// Only an explicit user play starts audition. Stable card refresh keeps playback;
// a replaced revision, switched conversation or hidden page stops the old voice.
let interactionPlayingAudio = null;
function stopInteractionAudio() {
  if (interactionPlayingAudio) interactionPlayingAudio.pause();
  interactionPlayingAudio = null;
}
document.addEventListener('play', event => {
  if (!event.target.matches?.('audio[data-interaction-media]')) return;
  if (interactionPlayingAudio && interactionPlayingAudio !== event.target) interactionPlayingAudio.pause();
  interactionPlayingAudio = event.target;
}, true);
document.addEventListener('visibilitychange', () => { if (document.hidden) stopInteractionAudio(); });
window.addEventListener('pagehide', stopInteractionAudio);
new MutationObserver(() => {
  if (interactionPlayingAudio && !interactionPlayingAudio.isConnected) stopInteractionAudio();
}).observe(document.body, {childList:true, subtree:true});
