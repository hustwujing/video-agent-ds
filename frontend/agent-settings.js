/* One bounded settings editor; writes retain their immutable request until settled. */
const AgentSettingsUI = (() => {
  const roles = {script_writer:'编剧', storyboard:'分镜', video_analysis:'视频解析', image:'图片', video:'视频'};
  const storageKey = 'xiaobai:agent-settings-draft';
  const maxDraftBytes = 2 * 1024 * 1024;
  const draftError = '浏览器暂时无法保存草稿，请保持此页面打开，缩短草稿或释放浏览器存储后再继续。';
  const hasRole = role => Object.hasOwn(roles, role);
  const promptRole = role => ['script_writer','storyboard','video_analysis'].includes(role);
  const button = (action, label, disabled=false) => `<button type="button" class="outline" data-agent="${action}" ${disabled?'disabled':''}>${esc(label)}</button>`;
  const option = (id, label, selected, disabled=false) => `<option value="${esc(id)}" ${id===selected?'selected':''} ${disabled?'disabled':''}>${esc(label)}</option>`;
  const profileKey = ref => !ref ? '' : ref.builtin ? `builtin:${ref.builtin}:${ref.sha256}` : `${ref.profile_id}:${ref.version}`;
  function readDraft() {
    try {
      const raw=sessionStorage.getItem(storageKey);
      if (!raw || raw.length>maxDraftBytes || new TextEncoder().encode(raw).length>maxDraftBytes) return null;
      const saved=JSON.parse(raw);
      if (!saved || saved.version!==1 || !hasRole(saved.role) || !saved.drafts || Array.isArray(saved.drafts)) return null;
      if (Object.keys(saved.drafts).some(role=>!hasRole(role))) return null;
      return saved;
    } catch { return null; }
  }
  function mount(host, cid) {
    if (host.querySelector('[data-agent-editor]')?.dataset.agentEditor===cid) return;
    host.innerHTML=wrapSheet('模型与创作偏好',`<div data-agent-editor="${esc(cid)}"></div>`,true);
    const root=host.querySelector('[data-agent-editor]'), retained=readDraft();
    const state={cid,role:retained?.cid===cid?retained.role:'script_writer',mode:'conversation',
      data:null,profiles:[],after:0,cursors:[],next:null,busy:false,error:'',notice:'',pending:null,
      model:'',provider:'',profile:'',name:'',text:'',editing:null,personalEdit:null,allowed:'',defaultModel:'',profileName:'default',
      policyRevision:null,selectionRevision:null};
    let epoch=0, drafts=retained;
    const alive=()=>root.isConnected && root===host.querySelector('[data-agent-editor]');
    const api=(path,options={},receipt)=>BackendAdapter.json(path,{...options,signal:AbortSignal.timeout(S.browser?.request_timeout_ms || 30000)},receipt);
    function remember() {
      if (!state.data || !alive()) return false;
      const saved={mode:state.mode,
        model:state.model,provider:state.provider,profile:state.profile,name:state.name,text:state.text,editing:state.editing,personalEdit:state.personalEdit,
        allowed:state.allowed,defaultModel:state.defaultModel,profileName:state.profileName,pending:state.pending,
        policyRevision:state.policyRevision,selectionRevision:state.selectionRevision};
      const sameScope=drafts?.cid===cid && drafts.owner===state.data.owner_id;
      const next={version:1,cid,owner:state.data.owner_id,role:state.role,
        drafts:{...(sameScope?drafts.drafts:{}),[state.role]:saved}};
      try {
        const body=JSON.stringify(next);
        if (body.length>maxDraftBytes || new TextEncoder().encode(body).length>maxDraftBytes) throw new Error('draft_limit');
        sessionStorage.setItem(storageKey,body);
        drafts=next;
        if (state.error===draftError) state.error='';
        return true;
      }
      catch { state.error=draftError;return false; }
    }
    const profileRef=()=>state.profile ? (()=>{
      const parts=state.profile.split(':');
      return parts[0]==='builtin'?{builtin:parts[1],sha256:parts[2]}:{profile_id:parts[0],version:Number(parts[1])};
    })() : null;
    function render() {
      if (!alive()) return;
      const data=state.data, locked=state.busy || !!state.pending;
      const heading=`<p class="micro">设置用于后续新任务；正在进行的任务保留原模型和提示词。</p>
        <label>角色 <select data-agent-field="role" ${locked?'disabled':''}>${Object.entries(roles).map(([id,label])=>option(id,label,state.role)).join('')}</select></label>`;
      if (!data) { root.innerHTML=heading+`<p role="status">${esc(state.error || '正在读取设置…')}</p>${button('reload','重新读取',state.busy)}`;return; }
      const current=state.profiles.filter(item=>item.role===state.role);
      const builtins=data.builtin_profiles||[];
      const selected=current.some(item=>profileKey(item)===state.profile)||builtins.some(item=>profileKey(item.reference)===state.profile);
      const profileOptions=option('','使用默认创作偏好',state.profile)+
        (state.profile && !selected?option(state.profile,'当前选择的准确版本',state.profile):'')+
        builtins.map(item=>option(profileKey(item.reference),`${item.label}（内置）`,state.profile)).join('')+
        current.map(item=>option(`${item.profile_id}:${item.version}`,`${item.name} · 版本 ${item.version}`,state.profile)).join('');
      const models=data.policy.allowed_models || [], providers=data.policy.providers;
      const active=(data.model_overrides_enabled&&state.model)||data.policy.default_model;
      const chosen=data.model_overrides_enabled?state.provider:'';
      const choices=data.policy.provider_options?.[active]||[];
      const native=providers?.[active];
      const label=(model, showChoice=true)=>{
        const name=(showChoice&&state.model===model&&chosen)||providers?.[model];
        return name?`${model} · ${name}`:model;
      };
      const blockedDefault=!!providers&&!providers[data.policy.default_model];
      const unavailable=!!providers&&(!models.includes(active)||(chosen?!choices.includes(chosen):!native));
      const picker=data.model_overrides_enabled&&providers&&(choices.length>1||chosen||(!native&&choices.length))?
        `<label>本会话供应商<select data-agent-field="provider">
           ${option('',native?`默认 · ${native}`:'请选择供应商',chosen,!native)}
           ${choices.map(name=>option(name,name,chosen)).join('')}
           ${chosen&&!choices.includes(chosen)?option(chosen,`${chosen}（已不可选）`,chosen,true):''}
         </select></label><p class="micro">选择供应商会固定当前模型。切换后请重新报价并确认，已提交的任务仍由原供应商处理。</p>`:'';

      const modelOptions=option('',`使用默认：${label(data.policy.default_model,false)}${blockedDefault?'（已不可选）':''}`,state.model,blockedDefault)+
        models.map(model=>option(model,label(model),state.model)).join('')+
        (state.model&&!models.includes(state.model)?option(state.model,`${state.model}（已不可选，请重新选择）`,state.model,true):'');
      let body=state.mode==='admin'?`<p class="micro">管理员设置影响后续新任务；移除模型会阻止该模型的新请求，原结果仍可读取。</p>
          <label>默认模型<input data-agent-field="defaultModel" maxlength="120" value="${esc(state.defaultModel)}"></label>
          <label>允许模型（每行一个，须已登记）<textarea data-agent-field="allowed" maxlength="8000">${esc(state.allowed)}</textarea></label>
          ${promptRole(state.role)?`<label>默认偏好名称<input data-agent-field="profileName" maxlength="80" value="${esc(state.profileName)}"></label>
          <label>默认创作偏好（留空恢复内置）<textarea data-agent-field="text" maxlength="262144">${esc(state.text)}</textarea></label>`:''}
          ${button('savePolicy','保存全局设置')}`:
        `<label>本会话模型<select data-agent-field="model" ${data.model_overrides_enabled?'':'disabled'}>${modelOptions}</select></label>${picker}
          ${!data.model_overrides_enabled?'<p class="micro">会话模型选择已关闭，新任务采用默认模型。</p>':''}
          ${unavailable?`<p class="micro">${models.length&&data.model_overrides_enabled?'当前模型或供应商已不可用，请重新选择后再保存。':'当前没有可选的生成模型，请联系管理员。'}</p>`:''}
          ${promptRole(state.role)?`<label>创作偏好<select data-agent-field="profile" ${data.profiles_enabled?'':'disabled'}>${profileOptions}</select></label>
          <p class="micro">每页展示有限的个人版本，可翻页查找；历史版本不会自动改为最新版。</p>
          ${button('previous','上一页',!state.cursors.length)} ${button('next','下一页',!state.next)}`:''}
          <p>${button('saveSelection','保存本会话设置',unavailable||(!data.model_overrides_enabled&&(!promptRole(state.role)||!data.profiles_enabled)))}</p>
          ${promptRole(state.role)?`<hr><p><b>个人创作偏好</b></p>
          ${button('newProfile','新建偏好',!data.profiles_enabled)} ${button('editProfile',state.profile.startsWith('builtin:')?'预览内置并另存':'查看或编辑所选版本',!state.profile)}
          <label>名称<input data-agent-field="name" maxlength="80" value="${esc(state.name)}"></label>
          <label>创作要求<textarea data-agent-field="text" maxlength="262144" rows="6">${esc(state.text)}</textarea></label>
          <p class="micro">${state.editing?'保存会创建新版本，已有任务继续使用原版本。':'保存后可在上方选择此版本。'}仅用于创作偏好，不改变权限和确认要求。</p>
          ${button('saveProfile',state.editing?'保存新版本':'保存个人偏好',!data.profiles_enabled)}
          ${state.editing?button('archive','归档这份个人偏好',!data.profiles_enabled):''}`:''}`;
      root.innerHTML=heading+`<p>${button('reload','重新读取',locked)} ${data.can_manage?button('mode',state.mode==='admin'?'返回会话设置':'管理全局设置',locked):''}</p>
        <p role="status" class="micro">${esc(state.notice)}</p><p role="alert" class="micro">${esc(state.error)}</p>
        ${state.pending?`<p>上次保存结果尚未确认，草稿和原请求已保留。</p>${button('settle','核对并完成上次保存',state.busy)}`:''}
        <fieldset ${locked?'disabled':''} style="border:0;padding:0;display:grid;gap:10px">${body}</fieldset>`;
    }
    async function load({restore=false}={}) {
      const token=++epoch;state.busy=true;state.error='';render();
      try {
        const data=await api(`conversations/${encodeURIComponent(cid)}/agent-settings/${state.role}`);
        const page=await api(`agent-settings/profiles?after=${state.after}&limit=${Math.min(32,data.limits.profile_page_size)}`);
        if (!alive()||token!==epoch)return;
        state.data=data;state.profiles=page.items;state.next=page.next_cursor;
        state.policyRevision=data.policy.revision;state.selectionRevision=data.selection.revision;
        state.model=data.selection.model||'';state.provider=data.selection.provider||'';
        state.profile=profileKey(data.selection.profile);
        state.defaultModel=data.policy.default_model;state.allowed=(data.policy.managed_models||data.policy.allowed_models).join('\n');
        state.profileName=data.policy.profile_name;state.mode='conversation';state.name='';state.text='';state.editing=null;
        state.personalEdit=null;state.pending=null;
        if (drafts?.cid!==cid || drafts.owner!==data.owner_id) drafts=null;
        const draft=restore?drafts?.drafts[state.role]:null;
        if (draft) {
          for(const key of ['model','provider','profile','name','text','editing','personalEdit','allowed','defaultModel','profileName','pending','policyRevision','selectionRevision'])state[key]=draft[key]??state[key];
          if(data.policy.managed_models&&draft.mode!=='admin')state.allowed=data.policy.managed_models.join('\n');
          if(draft.mode==='admin'&&data.can_manage)state.mode='admin';
          else if(draft.mode==='admin') {
            // Losing global permission must not turn a global prompt into a
            // personal prompt. Pending writes still reconcile their old receipt.
            state.name=state.personalEdit?.name||'';state.text=state.personalEdit?.text||'';
            state.editing=state.personalEdit?.editing||null;
          }
        }
        remember();
      } catch(error){if(alive()&&token===epoch)state.error=error.message;}
      finally{if(alive()&&token===epoch){state.busy=false;render();}}
    }
    async function paginate(next) {
      const after=next?state.next:state.cursors.at(-1)||0;
      const page=await api(`agent-settings/profiles?after=${after}&limit=${Math.min(32,state.data.limits.profile_page_size)}`);
      if(next){if(state.cursors.length>=1024)throw new Error('已到浏览边界，请重新读取列表。');state.cursors.push(state.after);}
      else state.cursors.pop();
      state.after=after;state.profiles=page.items;state.next=page.next_cursor;
    }
    function textLimit() {
      if(new TextEncoder().encode(state.text).length>state.data.limits.profile_bytes)
        throw new Error(`创作偏好超过 ${state.data.limits.profile_bytes} 字节，请缩短后保存。`);
    }
    async function write(path,method,body) {
      if(state.pending)throw new Error('请先核对上次保存结果。');
      state.pending={path,method,body:{...body,request_id:uid()}};
      if(!remember()){state.pending=null;throw new Error(draftError);}
      return settle(false);
    }
    async function settle(check=true) {
      const pending=state.pending;if(!pending)return;
      const {path,body}=pending;
      const receipt={
        message:'保存结果尚未确认，请核对上次保存',
        valid:row=>{
          if(!row)return false;
          if(path.endsWith('/archive'))return row.archived===true && row.version===body.expected_version &&
            row.profile_id===path.split('/').at(-2);
          if(path.endsWith('/profiles'))return typeof row.profile_id==='string' && !!row.profile_id.trim() &&
            (!body.profile_id || row.profile_id===body.profile_id) && row.role===body.role &&
            row.version===body.expected_version+1;
          if(body.provider&&(row.provider!==body.provider||row.model!==body.model))return false;
          const revision=path.startsWith('conversations/')?row.selection_revision:row.revision;
          return row.role===path.split('/').at(-1) && revision===body.expected_revision+1;
        },
      };
      let result;
      if(check){
        try{result=await api('agent-settings/receipts/'+encodeURIComponent(pending.body.request_id),{},receipt);}
        catch(error){if(error.status!==404)throw error;}
      }
      try{
        if(!result)result=await api(pending.path,{method:pending.method,body:JSON.stringify(pending.body)},receipt);
      }catch(error){
        if([400,403,404,409,422].includes(error.status)){state.pending=null;remember();}
        throw error;
      }
      state.pending=null;state.notice='已保存。新设置用于后续新任务。';remember();
      if(pending.path.includes('/policies/'))state.policyRevision=result.revision;
      if(pending.path.startsWith('conversations/'))state.selectionRevision=result.selection_revision;
      remember();
      // Refresh revisions only after a known receipt; leave authored draft visible.
      if(pending.path.includes('/profiles')&&!pending.path.endsWith('/archive')){
        state.editing={profile_id:result.profile_id,version:result.version};
        state.profile=`${result.profile_id}:${result.version}`;
      }
      if(pending.path.endsWith('/archive')){state.editing=null;state.profile='';state.name='';state.text='';}
      const current=await api(`conversations/${encodeURIComponent(cid)}/agent-settings/${state.role}`);
      state.data=current;remember();
    }
    root.addEventListener('input',event=>{
      const key=event.target.dataset.agentField;
      if(['model','provider','profile','name','text','allowed','defaultModel','profileName'].includes(key)){
        if(key==='model'&&event.target.value!==state.model)state.provider='';
        if(key==='provider'&&event.target.value&&!state.model)state.model=state.data.policy.default_model;
        state[key]=event.target.value;remember();
        // Keep the active input and focus while making persistence failure visible.
        const alert=root.querySelector('[role="alert"]');if(alert)alert.textContent=state.error;
      }
    });
    root.addEventListener('change',event=>{
      if(event.target.dataset.agentField==='role'&&!state.busy&&!state.pending){
        const role=event.target.value;
        if(!hasRole(role)||!remember()){render();return;}
        state.role=role;state.data=null;state.after=0;state.cursors=[];state.next=null;state.notice='';
        void load({restore:true});
      }
      else if(['profile','model','provider'].includes(event.target.dataset.agentField))render();
    });
    root.addEventListener('click',async event=>{
      const action=event.target.closest('[data-agent]')?.dataset.agent;
      if(!action||state.busy)return;
      if(action==='reload'){
        if(!state.data||remember())void load({restore:true});else render();
        return;
      }
      state.busy=true;state.error='';render();
      try{
        if(action==='settle')await settle();
        else if(action==='next'||action==='previous')await paginate(action==='next');
        else if(action==='mode'){
          if(state.mode==='conversation'){
            let text='';
            if(promptRole(state.role)){
              const response=await api(`agent-settings/policies/${state.role}/prompt`);
              if(response.revision!==state.data.policy.revision)throw new Error('全局设置已更新，请重新读取后再编辑。');
              text=response.text||'';
            }
            state.personalEdit={name:state.name,text:state.text,editing:state.editing};
            state.policyRevision=state.data.policy.revision;
            state.mode='admin';state.text=text;
          }else{
            state.mode='conversation';state.text='';
            if(state.personalEdit)Object.assign(state,state.personalEdit);
          }
        }else if(action==='newProfile'){state.editing=null;state.name='';state.text='';}
        else if(action==='editProfile'){
          const ref=profileRef();if(!ref)throw new Error('请先选择创作偏好。');
          if(ref.builtin){
            const item=await api(`agent-settings/builtins/${state.role}/${encodeURIComponent(ref.builtin)}?sha256=${encodeURIComponent(ref.sha256)}`);
            state.editing=null;state.name=`${item.name}（副本）`;state.text=item.text;
            state.notice='内置偏好保持只读。修改后保存为个人偏好，再保存本会话设置即可使用。';
          }else{
            const item=await api(`agent-settings/profiles/${ref.profile_id}/versions/${ref.version}?role=${state.role}`);
            state.editing=ref;state.name=item.name;state.text=item.text;
          }
        }else if(action==='saveSelection'){
          await write(`conversations/${encodeURIComponent(cid)}/agent-settings/${state.role}`,'PUT',{
            expected_revision:state.selectionRevision,
            model:state.data.model_overrides_enabled?state.model||null:null,
            ...(state.data.model_overrides_enabled&&!promptRole(state.role)&&state.provider?{provider:state.provider}:{}),
            profile:state.data.profiles_enabled?profileRef():null});
        }else if(action==='saveProfile'){
          textLimit();if(!state.name.trim()||!state.text.trim())throw new Error('请填写名称和创作要求。');
          await write('agent-settings/profiles','POST',{role:state.role,name:state.name,text:state.text,
            profile_id:state.editing?.profile_id||null,expected_version:state.editing?.version||0});
        }else if(action==='archive'){
          if(!state.editing)throw new Error('请先读取要归档的版本。');
          await write(`agent-settings/profiles/${state.editing.profile_id}/archive`,'POST',{expected_version:state.editing.version});
        }else if(action==='savePolicy'){
          textLimit();await write(`agent-settings/policies/${state.role}`,'PUT',{
            expected_revision:state.policyRevision,default_model:state.defaultModel,
            allowed_models:state.allowed.split(/[\s,]+/).filter(Boolean),profile_name:state.profileName,
            text:promptRole(state.role)?state.text||null:null});
        }
        remember();
      }catch(error){if(alive())state.error=error.message;}
      finally{if(alive()){state.busy=false;render();}}
    });
    void load({restore:true});
  }
  return {mount};
})();
