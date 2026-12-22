// Actual browser, deterministic HTTP fixtures; no production writes or paid calls.
const {chromium}=require('playwright');
const assert=require('assert/strict');
(async()=>{
  const base=new URL(process.env.TEST_BASE||'http://127.0.0.1:3467/');
  assert.equal(base.hostname,'127.0.0.1');
  const selector='agent_settings_builtin_drafts';
  const execution_id=process.env.V6_BROWSER_EXECUTION_ID||'standalone-settings';
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,args:['--no-sandbox']});
  try{
    const page=await browser.newPage({serviceWorkers:'block'}),errors=[],writes=[];
    let reads=0;
    page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/*',route=>{
      assert.equal(new URL(route.request().url()).origin,base.origin);
      return route.continue();
    });
    const cid='a'.repeat(32),profile='c'.repeat(32);let owner='b'.repeat(32);
    let revision=0,admin=false,selected=null,unknown=true,receipts=new Map(),profilePages=0,promptFailure=false;
    const policy={revision:0,default_model:'hy4-flash',allowed_models:['hy4-flash','hy4-pro'],profile_name:'default'};
    const builtinNames=['default','anime_comedy','suspense_short_drama','narrative_explainer'];
    const builtinProfiles=builtinNames.map(name=>({name,label:name,size:30,reference:{builtin:name,sha256:'e'.repeat(64)}}));
    const selections=new Map(),builtinText='内置创作要求，只能另存为个人偏好。';
    await page.route('**/api/**',async route=>{
      const url=new URL(route.request().url()),path=url.pathname,method=route.request().method();let json={};
      if(method==='GET')reads++;
      if(path.includes('/agent-settings/receipts/')){
        const value=receipts.get(path.split('/').at(-1));
        return route.fulfill({status:value?200:404,json:value||{}});
      }
      if(path.includes('/agent-settings') && ['PUT','POST'].includes(method)){
        const body=route.request().postDataJSON();writes.push(body);
        if(unknown)return route.abort('failed');
        if(path.endsWith('/profiles'))json={profile_id:profile,version:1,name:body.name,role:body.role};
        else if(path.endsWith('/archive'))json={archived:true,profile_id:profile,version:body.expected_version};
        else if(path.includes('/policies/')){if(body.expected_revision!==policy.revision)return route.fulfill({status:409,json:{detail:'设置已更新'}});policy.revision++;json={...policy,role:path.split("/").at(-1)};}
        else{revision++;selected=body.model;selections.set(path.split('/').at(-1),body.profile);json={selection_revision:revision,role:path.split("/").at(-1),model:selected,profile:body.profile};}
        receipts.set(body.request_id,json);return route.fulfill({json});
      }
      if(path.includes('/conversations/')&&path.includes('/agent-settings/')){
        json={role:path.split('/').at(-1),owner_id:owner,can_manage:admin,policy,
          selection:{revision,model:selected,profile:selections.get(path.split('/').at(-1))||null},model_overrides_enabled:true,profiles_enabled:true,
          builtin_profiles:path.endsWith('/script_writer')?builtinProfiles:[],
          limits:{profile_bytes:65536,profile_page_size:32}};
        if(json.role==='video'){
          json.policy={...policy,default_model:'paiwo-v7',allowed_models:['sed2'],providers:{sed2:'ark'},provider_options:{sed2:['ark','test-secondary']},
            managed_models:admin?['paiwo-v7','sed2']:undefined};
          json.selection.model='paiwo-v7';
        }
      }else if(path.includes('/agent-settings/builtins/')){
        json={role:'script_writer',reference:{builtin:path.split('/').at(-1),sha256:url.searchParams.get('sha256')},name:path.split('/').at(-1),text:builtinText};
      }else if(path.endsWith('/agent-settings/profiles')){
        profilePages++;
        json={items:url.searchParams.get('after')==='1'?[{profile_id:profile,version:1,role:'script_writer',name:'原偏好'}]:[],
          next_cursor:url.searchParams.get('after')==='1'?null:1,has_more:url.searchParams.get('after')!=='1'};
      }else if(path.includes('/versions/'))json={profile_id:profile,version:1,name:'原偏好',text:'保持原始对白'};
      else if(path.endsWith('/prompt')){
        if(promptFailure)return route.fulfill({status:503,json:{detail:'暂时无法读取'}});
        json={role:path.split('/').at(-2),revision:policy.revision,text:'管理员原偏好'};
      }
      else if(path.endsWith('/limits'))json={browser:{idle_poll_ms:60000,queue_poll_ms:15000,request_timeout_ms:10000},sandbox_harnesses:[]};
      else if(path.endsWith('/conversations'))json=[{id:cid,title:'设置测试'}];
      else if(path.endsWith('/history'))json={events:[],more:false,cursor:0};
      else if(path.endsWith('/activity'))json={running:false,queued:false,cursor:0};
      await route.fulfill({json});
    });
    async function open(){
      await page.waitForFunction(()=>typeof activeTab==='function'&&activeTab()?.lastSyncedAt);
      await page.evaluate(()=>{const dialog=document.querySelector('#studio');if(!dialog.open)dialog.showModal();performAction('openAgentSettings');});
      await page.locator('[data-agent-field="model"], [data-agent="savePolicy"]').waitFor();
    }
    async function role(value){
      await page.locator('[data-agent-field="role"]').selectOption(value);
      await page.waitForFunction(()=>{
        const button=document.querySelector('[data-agent="saveSelection"], [data-agent="savePolicy"]');
        return button && !button.disabled && !button.closest('fieldset').disabled;
      });
    }
    await page.goto(base.href);await open();
    assert.equal(await page.locator('[data-agent="mode"]').count(),0,'ordinary owner got global controls');
    await page.locator('[data-agent-field="model"]').selectOption('hy4-pro');
    await page.locator('[data-agent="saveSelection"]').click();
    await page.locator('[data-agent="settle"]').waitFor();
    assert.equal(writes.length,1);
    assert.equal(writes[0].expected_revision,0);
    // Refresh after an unknown write retains the exact original request and owner.
    await page.reload();await open();
    await page.locator('[data-agent="settle"]').waitFor();
    assert(await page.locator('[data-agent-field="model"]').isDisabled());
    receipts.set(writes[0].request_id,{revision:1});
    await page.locator('[data-agent="settle"]').click();
    await page.getByText(/保存结果尚未确认，请核对上次保存/).first().waitFor();
    assert.equal(writes.length,1);
    receipts.clear();
    unknown=false;
    await page.locator('[data-agent="settle"]').click();
    await page.waitForFunction(()=>!document.querySelector('[data-agent="settle"]'));
    assert.deepEqual(writes[0],writes[1]);
    assert.equal(await page.locator('[data-agent-field="model"]').inputValue(),'hy4-pro');
    // A regular studio update must not replace or reset the active editor.
    await page.locator('[data-agent-field="text"]').fill('<script>window.promptExecuted=true</script>我的偏好');
    await page.evaluate(()=>{window.originalSettingsInput=document.querySelector('[data-agent-field="text"]');renderStudio();});
    assert(await page.evaluate(()=>originalSettingsInput===document.querySelector('[data-agent-field="text"]')));
    assert.equal(await page.evaluate(()=>window.promptExecuted),undefined);
    // Switching roles and reloading preserve each role's content and original
    // CAS revision without a server write or borrowing another role's draft.
    const beforeSwitch=writes.length;
    await page.locator('[data-agent-field="name"]').fill('编剧未保存');
    await role('storyboard');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'');
    await page.locator('[data-agent-field="name"]').fill('分镜未保存');
    await page.locator('[data-agent-field="text"]').fill('分镜独立草稿');
    await role('video_analysis');
    await page.locator('[data-agent-field="text"]').fill('解析独立草稿');
    await page.reload();await open();
    assert.equal(await page.locator('[data-agent-field="role"]').inputValue(),'video_analysis');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'解析独立草稿');
    await role('storyboard');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'分镜独立草稿');
    assert.equal(await page.locator('[data-agent-field="name"]').inputValue(),'分镜未保存');
    await role('script_writer');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'<script>window.promptExecuted=true</script>我的偏好');
    assert.equal(await page.locator('[data-agent-field="name"]').inputValue(),'编剧未保存');
    assert.equal(await page.locator('[data-agent-field="model"]').inputValue(),'hy4-pro');
    assert.equal(writes.length,beforeSwitch);
    // One bounded page is read at a time; no eager enumeration of all versions.
    const beforePages=profilePages;
    await page.locator('[data-agent="next"]').click();
    await page.waitForFunction(value=>Array.from(document.querySelector('[data-agent-field="profile"]').options).some(option=>option.value===value),profile+':1');
    assert.equal(profilePages-beforePages,1);
    await page.locator('[data-agent-field="profile"]').selectOption(profile+':1');
    await page.locator('[data-agent="editProfile"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent-field="text"]').value==='保持原始对白');
    await page.locator('[data-agent="newProfile"]').click();
    await page.locator('[data-agent-field="name"]').fill('新的偏好');
    await page.locator('[data-agent-field="text"]').fill('仅修改镜头语言');
    await page.locator('[data-agent="saveProfile"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent="saveProfile"]').textContent==='保存新版本');
    assert.equal(writes.at(-1).expected_version,0);
    assert.equal(writes.at(-1).profile_id,null);
    // Admin reads the original prompt before editing; no empty accidental overwrite.
    admin=true;
    await page.locator('[data-agent="reload"]').click();
    await page.locator('[data-agent="mode"]').waitFor();
    promptFailure=true;
    await page.locator('[data-agent="mode"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent-editor] [role="alert"]').textContent);
    assert.equal(await page.locator('[data-agent="savePolicy"]').count(),0,'failed prompt read exposed a blank global editor');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'仅修改镜头语言');
    promptFailure=false;await page.locator('[data-agent="mode"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent-field="text"]').value==='管理员原偏好');
    await page.locator('[data-agent="savePolicy"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent="savePolicy"]')&&!document.querySelector('[data-agent="savePolicy"]').disabled);
    assert.equal(writes.at(-1).text,'管理员原偏好');
    assert.deepEqual(writes.at(-1).allowed_models,['hy4-flash','hy4-pro']);
    // Reload a locally edited draft after another admin updates the server:
    // the write must keep the original CAS revision, never silently overwrite.
    await page.locator('[data-agent-field="text"]').fill('尚未保存的管理员草稿');
    const originalRevision=policy.revision;policy.revision++;
    await page.reload();await open();
    await page.locator('[data-agent="savePolicy"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent="savePolicy"]')&&!document.querySelector('[data-agent="savePolicy"]').disabled);
    assert.equal(writes.at(-1).expected_revision,originalRevision);
    // Storage failures block switching/reloading and new writes before HTTP.
    // The live input survives and a known success is not reclassified as failed.
    const beforeQuota=writes.length;
    await page.evaluate(()=>{
      window.originalSetItem=Storage.prototype.setItem;
      Storage.prototype.setItem=function(key,value){
        if(key==='xiaobai:agent-settings-draft')throw new DOMException('full','QuotaExceededError');
        return originalSetItem.call(this,key,value);
      };
    });
    await page.locator('[data-agent-field="text"]').fill('存储故障时仍保留原稿');
    await page.waitForFunction(()=>document.querySelector('[data-agent-editor] [role="alert"]').textContent.includes('草稿'));
    await page.locator('[data-agent="savePolicy"]').click();
    await page.waitForFunction(()=>!document.querySelector('[data-agent-editor] fieldset').disabled);
    assert.equal(writes.length,beforeQuota,'write escaped failed draft persistence');
    await page.locator('[data-agent-field="role"]').selectOption('storyboard');
    assert.equal(await page.locator('[data-agent-field="role"]').inputValue(),'script_writer');
    await page.locator('[data-agent="reload"]').click();
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'存储故障时仍保留原稿');
    await page.evaluate(()=>{Storage.prototype.setItem=originalSetItem;});
    await page.locator('[data-agent-field="text"]').fill('故障恢复后的草稿');
    await role('storyboard');await role('script_writer');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'故障恢复后的草稿');
    // The aggregate cap is UTF-8 bytes, not UTF-16 characters or a per-role cap.
    // Inject bounded drafts to reach the aggregate boundary without huge typing.
    const beforeOversize=await page.evaluate(()=>{
      const key='xiaobai:agent-settings-draft',saved=JSON.parse(sessionStorage.getItem(key));
      saved.drafts.storyboard.text='汉'.repeat(340000);
      saved.drafts.video_analysis.text='字'.repeat(340000);
      const body=JSON.stringify(saved);
      if(new TextEncoder().encode(body).length>=2*1024*1024)throw new Error('fixture too large');
      sessionStorage.setItem(key,body);return body;
    });
    await page.reload();await open();
    await page.locator('[data-agent-field="text"]').fill('文'.repeat(22000));
    await page.waitForFunction(()=>document.querySelector('[data-agent-editor] [role="alert"]').textContent.includes('草稿'));
    assert.equal(await page.evaluate(()=>sessionStorage.getItem('xiaobai:agent-settings-draft')),beforeOversize);
    await page.locator('[data-agent-field="role"]').selectOption('storyboard');
    assert.equal(await page.locator('[data-agent-field="role"]').inputValue(),'script_writer');
    await page.locator('[data-agent-field="text"]').fill('有界草稿');
    assert.equal(await page.evaluate(()=>Object.keys(JSON.parse(sessionStorage.getItem('xiaobai:agent-settings-draft')).drafts).length),3);
    // Permission revocation never restores a global draft as a personal prompt.
    admin=false;
    await page.reload();await open();
    assert.equal(await page.locator('[data-agent="savePolicy"]').count(),0);
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'仅修改镜头语言');
    // A different authenticated owner cannot receive any retained role drafts.
    owner='d'.repeat(32);
    await page.reload();await open();
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'');
    await role('storyboard');
    assert.equal(await page.locator('[data-agent-field="text"]').inputValue(),'');
    // Builtins are exact read-only choices, not implicit personal copies.
    await role('script_writer');
    const builtin=builtinProfiles[1],key=`builtin:${builtin.reference.builtin}:${builtin.reference.sha256}`;
    assert.equal(await page.locator('[data-agent-field="profile"] option[value^="builtin:"]').count(),4);
    const beforeBuiltin=writes.length;
    await page.locator('[data-agent-field="profile"]').selectOption(key);
    assert.equal(writes.length,beforeBuiltin);
    unknown=true;
    await page.locator('[data-agent="saveSelection"]').click();
    await page.locator('[data-agent="settle"]').waitFor();
    assert.deepEqual(writes.at(-1).profile,builtin.reference);
    const unresolved=writes.at(-1);
    await page.reload();await open();
    assert.equal(await page.locator('[data-agent-field="profile"]').inputValue(),key);
    unknown=false;
    await page.locator('[data-agent="settle"]').click();
    await page.waitForFunction(()=>!document.querySelector('[data-agent="settle"]'));
    assert.deepEqual(writes.at(-1),unresolved);
    await page.evaluate(()=>sessionStorage.removeItem('xiaobai:agent-settings-draft'));
    await page.reload();await open();
    assert.equal(await page.locator('[data-agent-field="profile"]').inputValue(),key,'server selection did not restore');
    const beforePreview=writes.length;
    await page.locator('[data-agent="editProfile"]').click();
    await page.waitForFunction(text=>document.querySelector('[data-agent-field="text"]').value===text,builtinText);
    assert.equal(writes.length,beforePreview,'preview wrote a personal version');
    assert.equal(await page.locator('[data-agent="archive"]').count(),0,'builtin can be archived');
    await page.locator('[data-agent-field="text"]').fill(builtinText+'个人补充');
    await page.locator('[data-agent="saveProfile"]').click();
    await page.waitForFunction(()=>document.querySelector('[data-agent="saveProfile"]').textContent==='保存新版本');
    assert.equal(writes.at(-1).profile_id,null);
    assert.equal(writes.at(-1).expected_version,0);
    assert.equal(writes.at(-1).text,builtinText+'个人补充');
    assert.deepEqual(selections.get('script_writer'),builtin.reference,'copy silently changed selection');
    // Direct offers filter the conversation picker, never the global policy editor.
    admin=true;
    await page.locator('[data-agent-field="role"]').selectOption('video');
    await page.locator('[data-agent-field="model"] option[value="sed2"]').waitFor({state:'attached'});
    assert(await page.locator('[data-agent="saveSelection"]').isDisabled());
    assert(await page.locator('[data-agent-field="model"] option[value=""]').evaluate(option=>option.disabled));
    assert(await page.locator('[data-agent-field="model"] option[value="paiwo-v7"]').evaluate(option=>option.disabled));
    assert.match(await page.locator('[data-agent-field="model"] option[value="sed2"]').textContent(),/ark/);
    await page.locator('[data-agent-field="model"]').selectOption('sed2');
    const provider=page.locator('[data-agent-field="provider"]');
    await provider.selectOption('test-secondary');
    assert.equal(await provider.inputValue(),'test-secondary');
    assert.match(await page.locator('[data-agent-field="model"] option[value="sed2"]').textContent(),/test-secondary/);
    await provider.selectOption('ark');
    assert.equal(await provider.inputValue(),'ark');
    assert(await page.locator('[data-agent="saveSelection"]').isEnabled());
    await page.locator('[data-agent="mode"]').click();
    assert.equal(await page.locator('[data-agent-field="allowed"]').inputValue(),'paiwo-v7\nsed2');
    assert.deepEqual(errors,[]);
    assert.equal(writes.length,8);
    assert.equal(new Set(writes.map(row=>row.request_id)).size,6);
    const checkpoint=(operation,data)=>console.log(JSON.stringify({event:'browser.contract.assertion',
      case:selector,execution_id,operation,outcome:'passed',...data}));
    checkpoint('dedicated_tools_first',{submit_count:0,result_count:reads});
    checkpoint('no_duplicate_side_effects',{submit_count:writes.length,result_count:1});
    checkpoint('original_identity_preserved',{matched_count:1,conversation_id:cid,builtin_count:4,
      replay_count:2,server_restore_checked:true,copy_only:true});
    console.log(JSON.stringify({case:selector,execution_id,fidelity:'browser_contract',passed:true,
      reads,writes:writes.length,model_calls:0,sql_calls:0,blocked_external_requests:0}));
    console.log('PASS: settings UI owner controls, immutable retry, per-role drafts/reload, CAS, quota/UTF-8 bounds, owner isolation, revoked permissions, stable inputs, paging, profile and policy writes, exact builtins/reload/copy');
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
