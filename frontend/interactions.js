/* Durable selection cards. Server revisions and receipts remain authoritative. */
function interactionStorageKeys(tab, card) {
  const base = 'xiaobai:interaction:' + tab.id;
  const slot = Array.isArray(card.member_ids) ? card.member_ids.indexOf(card.id) : -1;
  // A single card may become the first member while the user is editing it.
  // Keep its key stable and also recover drafts from previously grouped cards.
  if (slot === 0) return [base, base + ':slot:0'];
  return [slot > 0 && slot < 4 ? base + ':slot:' + slot : base];
}
function interactionDraft(tab, card) {
  tab.interactionDrafts ||= new Map();
  let draft = tab.interactionDrafts.get(card.id);
  if (!draft) {
    let saved;
    for (const key of interactionStorageKeys(tab, card)) {
      try {
        const raw = localStorage.getItem(key);
        if (raw && raw.length <= 131072) saved = JSON.parse(raw);
        if (saved?.id === card.id) break;
      } catch { /* Keep the visible draft; submission requires a successful save. */ }
    }
    draft = saved?.id === card.id ? saved : {id: card.id, revision: card.revision, text: '', assets: [],
      selected: card.options.filter(item => item.default_selected).map(item => item.id)};
    draft.selected = Array.isArray(draft.selected) ? draft.selected.slice(0, 12) : [];
    draft.assets = Array.isArray(draft.assets) ? draft.assets.slice(0, 8) : [];
    draft.text = typeof draft.text === 'string' ? draft.text.slice(0, 4000) : '';
    draft.scriptEdits = draft.scriptEdits && typeof draft.scriptEdits === 'object' ? draft.scriptEdits : {};
    tab.interactionDrafts.set(card.id, draft);
  }
  const current = tab.interactions?.get(card.id);
  if (draft.uploadQueue?.length && current && (current.revision !== draft.uploadRevision || current.status !== 'pending')) {
    cancelAttachment(draft.uploadQueue[0]);
    draft.uploadQueue = [];
  }
  if (draft.revision !== card.revision && !draft.pending && !draft.uploadQueue?.length) {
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
  const card = tab.interactions.get(draft.id);
  if (!card || card.status !== 'pending' || (!draft.pending && card.revision !== draft.revision))
    throw new Error('卡片状态已变化，请重新核对');
  localStorage.setItem(interactionStorageKeys(tab, card)[0], serialized);
}

function applyInteractionSnapshot(tab, card, sequence = 0) {
  if (!card?.id || !Array.isArray(card.options) || card.options.length > 12) return;
  tab.interactions ||= new Map();
  const old = tab.interactions.get(card.id);
  if (old && (card.revision < old.revision || sequence && sequence < (old.eventSeq || 0))) return;
  // A POST receipt can arrive before the matching SSE update. A delayed
  // membership update must not reopen a closed card at the same revision.
  if (old && old.revision === card.revision && !['pending','refreshing'].includes(old.status) &&
      ['pending','refreshing'].includes(card.status)) {
    if (!card.question_group || !Array.isArray(card.member_ids) || card.member_ids.length > 4 ||
        !card.member_ids.includes(card.id)) return;
    card = {...old, question_group:card.question_group, member_ids:card.member_ids};
  }
  if (tab.writerPage?.id === card.id && (tab.writerPage.revision !== card.revision ||
      card.script_hash && tab.writerPage.hash !== card.script_hash)) tab.writerPage = null;
  tab.interactions.set(card.id, {...old, ...card, eventSeq: Math.max(sequence, old?.eventSeq || 0)});
  // A group extension is one server transaction but one event per member.
  // Apply the exact appended order together so the strip never splits while
  // those events arrive. No other member's revision or status is inferred.
  const ids = card.member_ids;
  if (card.question_group && Array.isArray(ids) && ids.length <= 4 &&
      ids.includes(card.id) && new Set(ids).size === ids.length) {
    for (const id of ids) {
      const peer = tab.interactions.get(id);
      if (peer?.question_group === card.question_group && Array.isArray(peer.member_ids) &&
          peer.member_ids.length < ids.length && peer.member_ids.every((member,i)=>member === ids[i]))
        tab.interactions.set(id,{...peer,member_ids:ids});
    }
  }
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

function renderWriterScript(card) {
  const artifact = card.script_artifact;
  if (!artifact) return '';
  const names = new Map((artifact.characters_bible || []).map(row => [row.slot_id, row.name]));
  return `<section class="interaction-script">
    <p class="micro">第 ${esc(card.script_version)} 稿 · 按场景核对人物、动作和对白</p>
    ${(artifact.characters_bible || []).map(row => `<p><strong>${esc(row.name)}</strong> ${esc(row.role || '')}
      ${esc(row.persona || '')}${row.key_props?.length ? ' · 道具：' + row.key_props.map(esc).join('、') : ''}</p>`).join('')}
    ${artifact.script_doc?.video_specs?.enable_audio == null ? '' : '<p>声音：' + (artifact.script_doc.video_specs.enable_audio ? '有声' : '无声') + '</p>'}
    ${(artifact.scenes || []).map(scene => `<details data-render-key="writer-scene-${esc(scene.scene_id)}">
      <summary>${esc(scene.title || scene.scene_id)}${scene.est_duration_sec == null ? '' : ' · ' + esc(scene.est_duration_sec) + ' 秒'}</summary>
      <p>${esc(scene.action_beat || '')}</p>
      <p class="micro">${esc([scene.location, scene.value_shift, scene.hook_note, scene.sound_mode].filter(Boolean).join(' · '))}</p>
      <p>出场：${(scene.present_slots || []).map(slot => esc(names.get(slot) || slot)).join('、') || '空场景'}</p>
      ${(scene.dialogue_lines || []).map(line => `<p class="interaction-dialogue"><strong>${esc(names.get(line.slot_id) || line.slot_id)}</strong>：${esc(line.text)}
        <small>${esc([{spoken:'对白',inner_monologue:'内心独白',voiceover:'旁白',none:'无对白'}[line.delivery] || line.delivery,
          line.emotion, line.subtext].filter(Boolean).join(' · '))}</small></p>`).join('')}
      ${scene.dialogue_lines?.length ? '' : '<p>无对白</p>'}</details>`).join('')}
  </section>`;
}

function writerPageState(tab, card) {
  const state = tab.writerPage;
  return state?.id === card.id && state.revision === card.revision && state.hash === card.script_hash ? state : null;
}

function writerCardView(tab, card) {
  if (!card.script_pages) return card;
  const state = writerPageState(tab, card), catalogue = state?.catalog;
  if (!catalogue || !state.page) return card;
  const indices = new Set(state.page.rows.filter(row => row.path?.[0] === 'scenes').map(row => row.path[1]));
  const scenes = [...indices].map(index => ({...catalogue.scenes[index],
    present_slots: catalogue.scenes[index]?.present_slot ? [catalogue.scenes[index].present_slot] : [],
    dialogue_lines: state.page.rows.filter(row => row.path?.[0] === 'scenes' && row.path[1] === index && row.line_id)
      .map(row => ({...row.line, line_id:row.line_id, text:row.value}))}));
  return {...card, script_artifact:{script_doc:{...catalogue.script_doc, video_specs:{enable_audio:catalogue.enable_audio}},
    characters_bible:catalogue.characters, scenes}, pageHighlights:state.page.rows.filter(row => row.path?.length === 3 && row.path[0] === 'script_doc' && row.path[1] === 'highlights'),
    originalLineCount:catalogue.line_count, originalHighlightCount:catalogue.highlight_count};
}

function renderWriterPages(tab, card) {
  const state = writerPageState(tab, card), page = state?.page;
  const labels = {script_doc:'创作概要',title:'标题',concept_direction:'创作方向',highlights:'创作亮点',
    video_specs:'制作条件',duration_sec:'时长（秒）',aspect_ratio:'画幅',enable_audio:'开启声音',task_type:'任务类型',
    style_name:'画风',tone:'调性',characters_bible:'人物',slot_id:'角色编号',name:'姓名',role:'定位',persona:'人物设定',
    key_props:'关键道具',scenes:'场景',scene_id:'场景编号',action_beat:'动作',location:'地点',present_slots:'出场角色',
    value_shift:'情绪转变',hook_note:'悬念',sound_mode:'声音方式',est_duration_sec:'预计时长（秒）',
    dialogue_lines:'台词',line_id:'台词编号',text:'文字',delivery:'表达方式',emotion:'情绪',subtext:'潜台词',
    dramatic_spine:'故事主线',story_form:'故事形式',controlling_idea:'核心立意',inciting_incident:'起因',climax_turn:'高潮转折'};
  const values = {spoken:'对白',voiceover:'旁白',inner_monologue:'内心独白',silent_visual:'无声画面'};
  const body = page ? page.rows.filter(row => !['line_id','scene_id'].includes(row.path.at(-1)) &&
    !(row.path[0] === 'characters_bible' && row.path.at(-1) === 'slot_id')).map(row => {
    const label = row.path.map(part => typeof part === 'number' ? String(part + 1) : labels[part] || '补充说明').join(' · ');
    let content = typeof row.value === 'boolean' ? row.value ? '是' : '否' :
      typeof row.value === 'string' ? ['delivery','sound_mode'].includes(row.path.at(-1)) && Object.hasOwn(values,row.value) ? values[row.value] : row.value : JSON.stringify(row.value);
    if (row.path.at(-1) === 'slot_id' || row.path.includes('present_slots'))
      content = state.catalog?.characters.find(person => person.slot_id === row.value)?.name || content;
    return `<div><small>${esc(label)}</small><p class="interaction-dialogue">${esc(content)}</p></div>`;
  }).join('') : '<p>这份剧本较长，请打开后逐页核对完整内容。</p>';
  return `<section class="interaction-script" data-render-key="writer-pages-${esc(card.id)}-${page?.index ?? 'closed'}">
    <p>第 ${esc(card.script_version)} 稿${page ? ' · 第 ' + (page.index + 1) + ' / ' + page.count + ' 页' : ''}</p>${body}
    ${page ? B('interactionScriptPage','上一页','chip',card.id+'|'+(page.index-1),'',state.loading||page.index===0?'disabled':'') +
      B('interactionScriptPage','下一页','chip',card.id+'|'+(page.index+1),'',state.loading||page.index+1>=page.count?'disabled':'') :
      B('interactionScriptPage','打开完整剧本','chip',card.id+'|0','',state?.loading?'disabled':'')}
    ${state?.loading ? '<p role="status">正在读取剧本…</p>' : ''}
    ${state?.error ? '<p role="alert">'+esc(state.error)+'</p>'+B('interactionScriptPage','重新读取这一页','chip',card.id+'|'+state.requested) : ''}</section>`;
}

async function loadWriterPage(tab, card, index) {
  if (!Number.isInteger(index) || index < 0 || index >= card.script_pages.count) return;
  if (tab.writerPageLoading) return;
  let state = writerPageState(tab, card);
  if (!state) state = tab.writerPage = {id:card.id, revision:card.revision, hash:card.script_hash};
  if (state.loading) return;
  if (index && !state.catalog) return;
  const draft = interactionDraft(tab, card);
  try { if (draft.editingScript || Object.keys(draft.scriptEdits).length || draft.pending) saveInteractionDraft(tab, draft); }
  catch { draft.error = '暂时无法保存修改，请保留此页面'; renderStudioEvents(tab); return; }
  state.loading = true; tab.writerPageLoading = true; state.error = ''; state.requested = index; renderStudioEvents(tab);
  try {
    const page = await BackendAdapter.json(BackendAdapter.conversation(tab.id) + '/interactions/' + encodeURIComponent(card.id) +
      '/script-pages/' + index + '?revision=' + card.revision, {signal:AbortSignal.timeout(S.browser.request_timeout_ms || 30000)});
    if (tab.writerPage !== state || !S.tabs.includes(tab)) return;
    if (page.index !== index || page.count !== card.script_pages.count || !Array.isArray(page.rows) || page.rows.length > 256)
      throw new Error('剧本页面已变化，请重新读取');
    if (index === 0) {
      if (!page.catalog || !Array.isArray(page.catalog.scenes) || !Array.isArray(page.catalog.characters)) throw new Error('剧本目录暂时无法读取');
      state.catalog = page.catalog;
    }
    state.page = {index:page.index,count:page.count,rows:page.rows};
  } catch (error) { if (tab.writerPage === state) state.error = error.name === 'TimeoutError' ? '这一页读取超时，请稍后重试；修改内容已保留' : error.message; }
  finally { state.loading = false; tab.writerPageLoading = false; if (tab.writerPage === state) renderStudioEvents(tab); }
}

function writerEditOps(draft) {
  if (Array.isArray(draft.scriptEdits.dialogue_edits)) {
    draft.scriptEdits.dialogue_ops = draft.scriptEdits.dialogue_edits.map(row => ({...row, op: 'update'}));
    delete draft.scriptEdits.dialogue_edits;
  }
  return draft.scriptEdits.dialogue_ops || [];
}

function saveWriterOps(draft, rows) {
  if (rows.length) draft.scriptEdits.dialogue_ops = rows;
  else delete draft.scriptEdits.dialogue_ops;
}

function renderWriterEditor(card, draft, disabled) {
  const artifact = card.script_artifact, edits = draft.scriptEdits, ops = writerEditOps(draft);
  const doc = artifact.script_doc || card.script_doc, cast = artifact.characters_bible || [];
  const field = (key, label, original) => `<label class="field" data-render-key="writer-doc-${key}">${label}
    <textarea data-interaction-script="${esc(card.id)}" data-writer-field="${key}" maxlength="65536"
      ${disabled ? 'disabled' : ''}>${esc(edits[key] ?? original ?? '')}</textarea></label>`;
  const highlights = edits.highlights ?? doc.highlights ?? [];
  const pageHighlights = card.script_pages ? (card.pageHighlights || []).map(row => `<label class="field" data-render-key="writer-highlight-${row.path[2]}">创作亮点 ${row.path[2] + 1}
    <textarea data-interaction-script="${esc(card.id)}" data-writer-field="highlight_patch" data-highlight="${row.path[2]}"
      maxlength="65536" ${disabled ? 'disabled' : ''}>${esc(edits.highlight_edits?.find(item => item.index === row.path[2])?.text ?? row.value)}</textarea></label>`).join('') : '';
  return `<section class="interaction-script-editor" data-render-key="writer-editor">
    <p>修改创作方向、亮点或台词。保存后请确认新版，生成费用仍需单独确认。</p>
    ${field('title', '标题', doc.title)}${field('concept_direction', '创作方向', doc.concept_direction)}
    ${highlights.map((text, index) => `<label class="field" data-render-key="writer-highlight-${index}">创作亮点 ${index + 1}
      <textarea data-interaction-script="${esc(card.id)}" data-writer-field="highlights" data-highlight="${index}"
        maxlength="65536" ${disabled ? 'disabled' : ''}>${esc(text)}</textarea></label>`).join('')}
    ${pageHighlights}${!highlights.length && (!card.script_pages || card.originalHighlightCount === 0) ? field('new_highlight', '创作亮点', '') : ''}
    ${(artifact.scenes || []).map(scene => {
      const existing = (scene.dialogue_lines || []).filter(line => !ops.some(op => op.op === 'delete' && op.line_id === line.line_id))
        .map(line => ({...line, ...ops.find(op => op.op === 'update' && op.line_id === line.line_id)}));
      const lines = [...existing, ...ops.filter(op => op.op === 'insert' && op.scene_id === scene.scene_id)];
      return `<section data-render-key="writer-edit-scene-${esc(scene.scene_id)}"><h4>${esc(scene.title || scene.scene_id)}</h4>
        ${lines.map(line => `<div data-render-key="writer-edit-line-${esc(line.line_id)}">
          <label>说话人<select data-interaction-script="${esc(card.id)}" data-line-id="${esc(line.line_id)}" data-writer-field="slot_id" ${disabled ? 'disabled' : ''}>
            ${cast.map(person => `<option value="${esc(person.slot_id)}" ${line.slot_id === person.slot_id ? 'selected' : ''}>${esc(person.name)}</option>`).join('')}</select></label>
          <label>表达方式<select data-interaction-script="${esc(card.id)}" data-line-id="${esc(line.line_id)}" data-writer-field="delivery" ${disabled ? 'disabled' : ''}>
            ${Object.entries({spoken:'对白',voiceover:'旁白',inner_monologue:'内心独白'}).map(([key, label]) =>
              `<option value="${key}" ${key === (line.delivery || 'spoken') ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
          <label class="field">台词<textarea data-interaction-script="${esc(card.id)}" data-line-id="${esc(line.line_id)}"
            data-writer-field="text" maxlength="65536" ${disabled ? 'disabled' : ''}>${esc(line.text)}</textarea></label>
          ${B('interactionDeleteLine', '删除这句', 'chip', card.id + '|' + line.line_id, '', disabled ? 'disabled' : '')}</div>`).join('')}
        ${cast.length && doc.video_specs?.enable_audio !== false && scene.sound_mode !== 'silent_visual' ?
          B('interactionAddLine', '添加台词', 'chip', card.id + '|' + scene.scene_id, '', disabled ? 'disabled' : '') : ''}</section>`;
    }).join('')}
    ${B('interactionSaveScript', '保存修改，重新确认', 'btn-primary', card.id, '', disabled ? 'disabled' : '')}
    ${B('interactionCancelScript', '取消编辑', 'chip', card.id, '', disabled ? 'disabled' : '')}</section>`;
}

function renderInteractionScriptEditor(card, draft, disabled) {
  const doc = card.script_doc, edits = draft.scriptEdits;
  if (card.script_task_id) {
    return renderWriterEditor(card, draft, disabled);
  }
  const field = (key, label, original, limit, shotId = '') => {
    const value = shotId ? edits.shots_outline?.find(item => item.shot_id === shotId)?.dialogue ?? original : edits[key] ?? original;
    return `<label class="interaction-script-field" data-render-key="edit-${esc(shotId || key)}">${esc(label)}
      <textarea data-interaction-script="${esc(card.id)}" data-script-field="${key}" data-shot-id="${esc(shotId)}"
      maxlength="${limit}" ${disabled ? 'disabled' : ''}>${esc(value || '')}</textarea></label>`;
  };
  return `<section class="interaction-script-editor" data-render-key="script-editor">
    <p>直接修改文字和台词，保存后再确认新版剧本。</p>
    ${field('title', '标题', doc.title, 160)}${field('concept_direction', '创作方向', doc.concept_direction, 1000)}
    ${(doc.highlights?.length ? doc.highlights : ['']).map((text,index) => `<label class="field" data-render-key="plan-highlight-${index}">创作亮点 ${index+1}
      <textarea data-interaction-script="${esc(card.id)}" data-script-field="highlight" data-highlight="${index}" maxlength="300"
        ${disabled ? 'disabled' : ''}>${esc(edits.highlights?.[index] ?? text)}</textarea></label>`).join('')}
    ${field('tone', '语气与氛围', doc.video_specs?.tone, 200)}
    ${(doc.shots_outline || []).map(shot => field('dialogue', shot.title || shot.shot_id, shot.dialogue, 4000, shot.shot_id)).join('')}
    ${B('interactionSaveScript', '保存修改，重新确认', 'btn-primary', card.id, '', disabled ? 'disabled' : '')}
    ${B('interactionCancelScript', '取消编辑', 'chip', card.id, '', disabled ? 'disabled' : '')}</section>`;
}

function singleDesignReview(card) {
  return card.gate_type === 'design_review' && card.media_modality === 'image' &&
    card.selection_mode === 'multi' && card.options.length === 1;
}

function interactionDeclineLabel(card, past = false) {
  if (card.gate_type === 'design_review' || card.gate_type === 'script_confirm') return '暂不确认';
  const target = card.gate_type === 'reference_select' ?
    ({video: '参考视频', image: '参考图'}[card.media_modality] || '参考素材') :
    ({catalog_assets: '角色选择', style_select: '风格选择'}[card.gate_type] || '此项');
  return (past ? '已跳过' : '跳过') + target;
}
function renderInteractionCard(tab, card, readOnly = false) {
  if (!card) return '';
  const draft = interactionDraft(tab, card);
  const pending = card.status === 'pending' && !readOnly;
  const disabled = !pending || draft.sending || draft.uploading || draft.uploadQueue?.length || !!draft.pending;
  const writerView = writerCardView(tab, card);
  const statuses = {pending: '等你选择', refreshing: '正在寻找新候选', answered: '已收到你的选择', declined: interactionDeclineLabel(card, true),
    superseded: '已替换，不能再选择', invalidated: '方案已更新，请查看新的卡片', expired: '这张卡片已过期',
    refresh_failed: '这次换选未完成，请在对话中说明如何继续', cancelled: '已停止换选'};
  const avatar = card.media_modality === 'image' && (card.options.some(option => /^(char|character):/.test(option.ref_token || '')) || /角色|人物/.test(card.title));
  const layout = card.media_modality === 'video' ? 'reference-list' : avatar ? 'avatar-grid' : card.media_modality === 'text' ? 'text-list' : 'image-grid';
  const options = card.options.map((option, index) => {
    const target = card.id + '|' + index;
    const imageAction = !disabled && card.media_modality === 'image' ?
      'data-a="interactionPick" data-v="' + esc(target) + '"' : '';
    const media = (option.media || []).map((item, mediaIndex) => {
      const src = interactionMediaUrl(item.url);
      if (!src) return '';
      const key = card.id + '|' + index + '|' + mediaIndex;
      if (item.kind === 'source') return `<a href="${esc(src)}" target="_blank" rel="noopener noreferrer">查看原视频 ↗</a>`;
      if (draft.failedMedia?.[key]?.src === src) return `<div class="image-load-error" role="status">${esc(draft.failedMedia[key].message)} ${B('interactionRetryMedia', '重新加载', 'chip', key)}</div>`;
      const retry = draft.mediaRetries?.[key];
      const url = new URL(src); if (retry && url.origin === location.origin) url.searchParams.set('preview_retry', retry);
      const data = `data-interaction-media="${esc(key)}" data-media-source="${esc(src)}"`;
      if (item.kind === 'audio') return `<label class="interaction-audition">试听${esc(option.label)}干声
        <audio controls preload="none" aria-label="试听${esc(option.label)}干声" src="${esc(url.href)}" ${data}></audio></label>`;
      return item.kind === 'video' ? `<video controls playsinline preload="metadata" src="${esc(url.href)}" ${data}></video>` :
        `<img loading="lazy" ${imageAction} src="${esc(url.href)}" alt="${esc(option.label)}" referrerpolicy="no-referrer" ${data}>`;
    }).join('');
    const chosen = (card.status === 'answered' ? card.response?.selected_ids || [] : pending ? draft.selected : []).includes(option.id);
    const choice = chosen ? '✓ 已选' : card.media_modality === 'image' ? '选择这张图' : '选择';
    const label = pending ? '<span class="interaction-pick-state">' + choice + '</span> ' + esc(option.label) :
      esc(option.label) + (chosen ? ' ✓' : '');
    return `<section class="interaction-option${chosen ? ' selected' : ''}" data-render-key="option-${esc(option.id)}">${media}
      ${B('interactionPick', label, 'interaction-pick', target, '',
        `aria-pressed="${chosen}" ${disabled ? 'disabled' : ''}`)}
      ${option.subtitle ? '<p>' + esc(option.subtitle) + '</p>' : ''}${option.badge ? '<small>' + esc(option.badge) + '</small>' : ''}
      ${pending && card.allow_refresh ? B('interactionRefreshOne', '换一个', 'chip', card.id + '|' + index, '', disabled ? 'disabled' : '') : ''}</section>`;
  }).join('');
  const custom = pending && card.allow_custom ? `<div class="interaction-custom" data-render-key="custom">
    <label for="interaction-text-${esc(card.id)}">修改要求 / 其他想法</label>
    <textarea id="interaction-text-${esc(card.id)}" data-interaction-text="${esc(card.id)}" maxlength="4000" ${disabled ? 'disabled' : ''}>${esc(draft.text)}</textarea>
    <div class="line">${draft.assets.map((asset, index) => B('interactionRemoveAsset', esc(asset.filename) + ' ×', 'chip', card.id + '|' + index, '', disabled ? 'disabled' : '')).join('')}
    ${card.allow_upload ? `<label class="chip">添加文件<input type="file" class="sr" multiple data-interaction-upload="${esc(card.id)}" ${disabled ? 'disabled' : ''}></label>` : ''}</div>
    ${uploadRows(draft, card.id)}
    ${draft.assets.length && !draft.uploadQueue?.length ? '<div class="upload-ready" role="status">已上传，提交修改要求后生效</div>' : ''}
    ${card.script_task_id ? B('interactionRefreshPrompt','用当前编剧提示词改稿','chip',card.id,'',disabled ? 'disabled' : '') : ''}
    ${B('interactionCustom', draft.uploading ? '正在上传…' : '提交修改要求', 'chip', card.id, '', disabled ? 'disabled' : '')}</div>` : '';
  const position = Array.isArray(card.member_ids) ? card.member_ids.indexOf(card.id) : -1;
  const groupLabel = position >= 0 ? '问题 ' + (position + 1) + ' / ' + card.member_ids.length + ' · ' : '';
  return `<article class="gate-card interaction-card" data-interaction-id="${esc(card.id)}"><div class="card-head"><span class="eyebrow">${groupLabel}${esc(statuses[card.status] || '选择记录')}</span><h2>${esc(card.title)}</h2></div>
    ${card.status === 'superseded' ? '<p class="interaction-closed" role="status">这张卡已被新问题替换，仅供查看。如需重新选择，请在对话中让助手重发问题。</p>' : ''}
    ${card.description ? '<p>' + esc(card.description) + '</p>' : ''}${card.script_pages ? renderWriterPages(tab,card) : renderInteractionScript(card.script_doc)+renderWriterScript(card)}
    ${pending && card.script_doc && (!card.script_pages || writerView.script_artifact) ? draft.editingScript ? renderInteractionScriptEditor(writerView, draft, disabled) :
      B('interactionEditScript', '修改剧本', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}
    ${card.response?.action === 'edit' ? '<p role="status">剧本修改已提交，请查看后续的新版剧本；本次修改没有确认生成费用。</p>' : ''}
    ${card.response?.action === 'skip_review' ? '<p role="status">已按你的选择跳过本批设计图验图；视频生成仍需单独确认。</p>' : ''}
    ${card.response?.action === 'text_confirm' ? '<p role="status">已根据你的回复处理所选设计图；视频生成仍需单独确认。</p>' : ''}
    <div class="interaction-options ${layout}">${options}</div>
    ${pending && card.allow_custom ? B('interactionEditRequirements', '修改要求', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}${custom}
    ${card.status === 'answered' && card.response?.action === 'custom' ? `<div class="interaction-response"><p>${esc(card.response.text || '')}</p>${(card.response.attachments || []).map(item=>'<p>'+esc(item.name)+'</p>').join('')}</div>` : ''}
    ${pending ? `<div class="interaction-actions">${B('interactionConfirm', card.selection_mode === 'confirm' ? '确认这版内容' : singleDesignReview(card) ? '确认这张图' : '就选这些', 'btn-primary', card.id, '', disabled || draft.editingScript ? 'disabled' : '')}
      ${card.allow_refresh ? B('interactionRefresh', '换一批', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}${card.gate_type === 'design_review' ? B('interactionSkipReview', '跳过验图，继续', 'chip', card.id, '', disabled ? 'disabled' : '') : ''}${B('interactionDecline', interactionDeclineLabel(card), 'chip', card.id, '', disabled ? 'disabled' : '')}</div>` : ''}
    ${readOnly ? '<p class="micro">历史选择记录；操作请回到最新消息。</p>' : ''}
    ${pending && draft.pending && !draft.sending ? B('interactionRetry', '核对并继续提交上次选择', 'chip', card.id) : ''}
    ${pending && draft.pending && draft.rejected && !draft.sending ? B('interactionDismissPending', '保留内容，重新选择', 'chip', card.id) : ''}
    ${draft.sending ? '<p role="status">正在提交你的选择，内容已保留…</p>' : ''}
    ${draft.error ? '<p class="interaction-error" role="alert">' + esc(draft.error) + '</p>' : ''}</article>`;
}

async function sendInteraction(tab, card, action, selected = [], refreshPrompt = false) {
  if (tab.historyView || tab.interactions.get(card.id)?.status !== 'pending') return;
  const draft = interactionDraft(tab, card);
  if (draft.sending || draft.uploading || draft.uploadQueue?.length) return;
  if (!draft.pending) {
    if (card.status !== 'pending') return;
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    draft.pending = {request_id: [...bytes].map(value => value.toString(16).padStart(2, '0')).join(''), revision: card.revision,
      action, selected_ids: selected, text: action === 'custom' ? draft.text : '',
      asset_ids: action === 'custom' ? draft.assets.map(asset => asset.upload_id || asset.asset_id) : []};
    if (refreshPrompt) draft.pending.refresh_prompt = true;
    if (action === 'edit') draft.pending.script_edits = structuredClone(draft.scriptEdits);
  }
  try { saveInteractionDraft(tab, draft); }
  catch { draft.error = '暂时无法保存选择，请保留此页面，恢复浏览器存储后重试'; renderStudioEvents(tab); return; }
  draft.sending = true; draft.error = ''; renderStudioEvents(tab);
  try {
    const result = await BackendAdapter.respondInteraction(tab.id, card.id, draft.pending, () =>
      S.tabs.includes(tab) && draft.pending != null && tab.interactions.get(card.id)?.status === 'pending');
    if (!result) return;
    // Mark accepted before touching browser storage. A cleanup failure is not
    // a failed server request and must never create another request identity.
    draft.pending = null; draft.accepted = true;
    applyInteractionSnapshot(tab, {...(tab.interactions?.get(card.id) || card), ...result});
    try {
      for (const key of interactionStorageKeys(tab, card)) {
        const saved = JSON.parse(localStorage.getItem(key) || 'null');
        if (saved?.id === card.id && saved.revision === draft.revision) localStorage.removeItem(key);
      }
    }
    catch { draft.error = '选择已受理，但本地草稿清理失败；无需重复提交'; }
    void syncLiveHistory(tab).catch(() => {});
    // BackendAdapter.json schedules the one shared observer wake after POST.
  } catch (error) {
    draft.error = error.name === 'TimeoutError'
      ? '提交选择超时，受理结果尚未确认。已保留原选择，请先核对当前对话。' : error.message;
    draft.rejected = [400, 404, 409, 422].includes(error.status);
    if (draft.rejected) void syncLiveHistory(tab).catch(() => {});
    // Unknown delivery retains the exact request. Even explicit rejections
    // retain the user's text/files until a new authoritative card is loaded.
  } finally { draft.sending = false; renderStudioEvents(tab); }
}

async function interactionAction(action, value, tab) {
  if (!tab) return;
  const [id, indexText, mediaText] = value.split('|');
  if (action === 'interactionJump') {
    const entry = document.getElementById('entry-interaction-' + id);
    const strip = entry?.closest('.interaction-strip');
    if (!strip) return;
    strip.scrollLeft = entry.offsetLeft;
    strip.parentElement.scrollIntoView({block:'start'});
    strip.focus({preventScroll:true});
    return;
  }
  if (tab.historyView && action !== 'interactionRetryMedia' && action !== 'interactionScriptPage') return;
  let card = ((action === 'interactionRetryMedia' || action === 'interactionScriptPage') && tab.historyView?.interactions || tab.interactions)?.get(id); if (!card) return;
  if (action === 'interactionScriptPage' && card.script_pages) return loadWriterPage(tab,card,Number(indexText));
  card = writerCardView(tab,card);
  const draft = interactionDraft(tab, card), index = Number(indexText);
  if (action === 'interactionUploadRetry') return retryQueuedUpload(tab, draft, indexText);
  if (action === 'interactionUploadRemove') return removeQueuedUpload(tab, draft, indexText);
  if (action === 'interactionRetryMedia') {
    if (!card.options[index]?.media?.[Number(mediaText)]) return;
    delete (draft.failedMedia ||= {})[value]; (draft.mediaRetries ||= {})[value] = Date.now();
  } else if (action === 'interactionRetry') return sendInteraction(tab, card);
  else if (action === 'interactionDismissPending' && draft.rejected) {
    draft.pending = null; draft.rejected = false; draft.error = '';
    try { saveInteractionDraft(tab, draft); } catch { draft.error = '暂时无法保存草稿，请保留此页面'; }
  }
  else {
    if (card.status !== 'pending' || draft.pending || draft.sending || draft.uploading || draft.uploadQueue?.length) return;
    if (action === 'interactionEditRequirements') {
      document.getElementById('interaction-text-' + card.id)?.focus();
      return;
    }
    if (action === 'interactionPick') {
      const option = card.options[index]; if (!option) return;
      draft.error = '';
      draft.selected = card.selection_mode === 'multi' ? draft.selected.includes(option.id) ?
        draft.selected.filter(key => key !== option.id) : [...draft.selected, option.id] : [option.id];
    } else if (action === 'interactionRemoveAsset') draft.assets.splice(index, 1);
    else if (action === 'interactionEditScript' && card.script_doc) draft.editingScript = true;
    else if (action === 'interactionAddLine' && card.script_artifact && draft.editingScript) {
      const artifact = card.script_artifact, scene = artifact.scenes.find(row => row.scene_id === indexText);
      const cast = artifact.characters_bible || [], ops = writerEditOps(draft);
      if (!scene || !cast.length || artifact.script_doc?.video_specs?.enable_audio === false || scene.sound_mode === 'silent_visual') return;
      const count = (card.originalLineCount ?? artifact.scenes.reduce((total, row) => total + row.dialogue_lines.length, 0))
        + ops.filter(row => row.op === 'insert').length - ops.filter(row => row.op === 'delete').length;
      if (count >= 1024) { draft.error = '台词条数已达到上限，请先保存或精简'; }
      else {
        const lineId = 'line_' + [...crypto.getRandomValues(new Uint8Array(16))].map(byte => byte.toString(16).padStart(2, '0')).join('');
        saveWriterOps(draft, [...ops, {op:'insert', scene_id:scene.scene_id, line_id:lineId,
          slot_id:scene.present_slots?.[0] || cast[0].slot_id, delivery:scene.present_slots?.length ? 'spoken' : 'voiceover', text:''}]);
      }
    } else if (action === 'interactionDeleteLine' && card.script_artifact && draft.editingScript) {
      const ops = writerEditOps(draft), added = ops.find(row => row.line_id === indexText && row.op === 'insert');
      const original = card.script_artifact.scenes.some(scene => scene.dialogue_lines.some(line => line.line_id === indexText));
      if (!added && !original) return;
      saveWriterOps(draft, [...ops.filter(row => row.line_id !== indexText), ...(!added ? [{op:'delete', line_id:indexText}] : [])]);
    }
    else if (action === 'interactionCancelScript') { draft.editingScript = false; draft.scriptEdits = {}; }
    else if (action === 'interactionSaveScript') {
      if (!Object.keys(draft.scriptEdits).length) draft.error = '请先修改内容，或取消编辑';
      else return sendInteraction(tab, card, 'edit');
    }
    else if (action === 'interactionConfirm') {
      if (singleDesignReview(card)) return sendInteraction(tab, card, 'select', [card.options[0].id]);
      if (card.selection_mode !== 'confirm' && !draft.selected.length) {
        draft.error = card.media_modality === 'image' ? '请先点击图片或下方的选择按钮' : '请先点击选项上的选择按钮';
      }
      else return sendInteraction(tab, card, card.selection_mode === 'confirm' ? 'confirm' : 'select', draft.selected);
    } else if (action === 'interactionRefreshOne') return sendInteraction(tab, card, 'refresh', [card.options[index].id]);
    else if (action === 'interactionRefresh') return sendInteraction(tab, card, 'refresh');
    else if (action === 'interactionSkipReview' && card.gate_type === 'design_review') return sendInteraction(tab, card, 'skip_review');
    else if (action === 'interactionDecline') return sendInteraction(tab, card, 'decline');
    else if (action === 'interactionCustom' || (action === 'interactionRefreshPrompt' && card.script_task_id)) {
      if (!draft.text.trim() && !draft.assets.length) draft.error = '请填写想法或添加文件';
      else return sendInteraction(tab, card, 'custom', [], action === 'interactionRefreshPrompt');
    }
    try { saveInteractionDraft(tab, draft); } catch { draft.error = '暂时无法保存草稿，请保留此页面'; }
  }
  renderStudioEvents(tab);
}

document.addEventListener('input', event => {
  const scriptId = event.target.dataset?.interactionScript;
  if (scriptId) {
    const tab = activeTab(), original = tab?.interactions?.get(scriptId); if (!original || original.status !== 'pending') return;
    const card = writerCardView(tab,original);
    const draft = interactionDraft(tab, card); if (draft.pending || draft.sending) return;
    const key = event.target.dataset.scriptField, shotId = event.target.dataset.shotId, lineId = event.target.dataset.lineId;
    const writerField = event.target.dataset.writerField;
    if (card.script_task_id && writerField && !lineId) {
      const doc = card.script_artifact?.script_doc || card.script_doc;
      if (['title', 'concept_direction'].includes(writerField)) {
        if (event.target.value !== doc[writerField]) draft.scriptEdits[writerField] = event.target.value;
        else delete draft.scriptEdits[writerField];
      } else if (writerField === 'highlight_patch') {
        const index = Number(event.target.dataset.highlight), original = card.pageHighlights?.find(row => row.path[2] === index);
        if (!original) return;
        const rows = (draft.scriptEdits.highlight_edits || []).filter(row => row.index !== index);
        if (event.target.value !== original.value) rows.push({index,text:event.target.value});
        if (rows.length) draft.scriptEdits.highlight_edits = rows; else delete draft.scriptEdits.highlight_edits;
      } else if (writerField === 'highlights' || writerField === 'new_highlight') {
        const rows = [...(draft.scriptEdits.highlights ?? doc.highlights ?? [])];
        rows[writerField === 'new_highlight' ? 0 : Number(event.target.dataset.highlight)] = event.target.value;
        if (JSON.stringify(rows) !== JSON.stringify(doc.highlights || [])) draft.scriptEdits.highlights = rows;
        else delete draft.scriptEdits.highlights;
      }
    } else if (card.script_task_id && lineId) {
      if (!['text', 'slot_id', 'delivery'].includes(writerField)) return;
      const ops = writerEditOps(draft), added = ops.find(row => row.op === 'insert' && row.line_id === lineId);
      const line = (card.script_artifact?.scenes || []).flatMap(scene => scene.dialogue_lines || []).find(row => row.line_id === lineId);
      if (!line && !added) return;
      const change = {...(added || ops.find(row => row.line_id === lineId) || {op:'update', line_id:lineId})};
      if (added || event.target.value !== (line[writerField] || (writerField === 'delivery' ? 'spoken' : ''))) change[writerField] = event.target.value;
      else delete change[writerField];
      saveWriterOps(draft, [...ops.filter(row => row.line_id !== lineId), ...(Object.keys(change).length > 2 ? [change] : [])]);
    } else if (key === 'highlight') {
      const index = Number(event.target.dataset.highlight);
      if (!Number.isInteger(index) || index < 0 || index >= 5) return;
      const rows = [...(draft.scriptEdits.highlights ?? card.script_doc.highlights ?? [])];
      rows[index] = event.target.value;
      if (JSON.stringify(rows) !== JSON.stringify(card.script_doc.highlights || [])) draft.scriptEdits.highlights = rows;
      else delete draft.scriptEdits.highlights;
    } else if (shotId) {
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
  const draft = interactionDraft(tab, card), files = event.target.files;
  if (!files?.length || !card.allow_upload || draft.pending || draft.sending || draft.uploading ||
      draft.uploadQueue?.length || card.status !== 'pending') return;
  if (draft.assets.length + files.length > 8) { showToast('一条回复最多添加 8 个文件'); event.target.value = ''; return; }
  draft.error = '';
  await queueUploads(tab, draft, files);
  event.target.value = '';
});

document.addEventListener('error', event => {
  const key = event.target.dataset?.interactionMedia;
  if (!key || !event.target.isConnected || typeof activeTab !== 'function') return;
  const tab = activeTab();
  const card = (tab?.historyView?.interactions || tab?.interactions)?.get(key.split('|')[0]); if (!card) return;
  const draft = interactionDraft(tab, card);
  (draft.failedMedia ||= {})[key] = {src:event.target.dataset.mediaSource, message:mediaPreviewFailure(event.target)};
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
